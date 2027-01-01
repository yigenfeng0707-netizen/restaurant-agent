"""平台适配器契约测试（spec 04 §2/§8，对应上线检查单 14.3）。

覆盖三平台合法/篡改 fixture 验签、报文归一、金额精度与 POS 导入校验规则。
不依赖真实平台资质：美团/抖音 mock 模式出站走种子数据；验签为纯本地计算。
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from app.core.security import hmac_sha256_base64, sha256_hex, verify_wechat_signature
from app.platforms.adapters.base import TenantContext, customer_hash
from app.platforms.adapters.cashier import PosImportAdapter
from app.platforms.adapters.douyin import DouyinAdapter
from app.platforms.adapters.meituan import MeituanAdapter
from app.platforms.adapters.wechat import WechatOfficialAdapter
from app.platforms.models import Channel


def _ctx(channel: Channel, app_secret: str = "") -> TenantContext:
    from app.platforms.models import CredentialData

    return TenantContext(
        tenant_id=1,
        store_id=1,
        channel=channel,
        platform_shop_id="shop_001",
        credential=CredentialData(app_id="app_001", app_secret=app_secret),
    )


# ---- 微信（spec 04 §2.1） ----


class TestWechatContract:
    TOKEN = "wx_token_123"

    def test_signature_valid_and_tampered(self):
        ts, nonce = "1700000000", "nonce_abc"
        sig = hashlib.sha1("".join(sorted([self.TOKEN, ts, nonce])).encode()).hexdigest()
        assert verify_wechat_signature(self.TOKEN, ts, nonce, sig)
        # 篡改任一字符即失败（固定取一个必然不同的签名值）
        assert not verify_wechat_signature(self.TOKEN, ts, nonce, "0" * 40)
        assert not verify_wechat_signature("other_token", ts, nonce, sig)

    def test_parse_message_text(self):
        adapter = WechatOfficialAdapter()
        xml = (
            "<xml><ToUserName><![CDATA[gh_test]]></ToUserName>"
            "<From><![CDATA[x]]></From>"
            "<FromUserName><![CDATA[oOpenid123]]></FromUserName>"
            "<CreateTime>1700000000</CreateTime>"
            "<MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[招牌菜多少钱]]></Content>"
            "<MsgId>1234567890123456</MsgId></xml>"
        )
        msg = adapter.parse_message(xml, tenant_id=7, platform_shop_id="gh_test")
        assert msg.event_type == "msg"
        assert msg.content.msg_type == "text"
        assert msg.content.text == "招牌菜多少钱"
        assert msg.platform_msg_id == "1234567890123456"
        assert msg.msg_id == "wechat_official:1234567890123456"
        assert msg.tenant_id == 7
        # openid 仅内存字段，落库是哈希
        assert msg.customer.platform_customer_id == "oOpenid123"
        assert msg.customer.customer_hash == customer_hash(7, Channel.WECHAT_OFFICIAL, "oOpenid123")
        assert len(msg.customer.customer_hash) == 64
        assert msg.occurred_at == datetime.fromtimestamp(1700000000, tz=UTC)

    def test_parse_message_subscribe_event(self):
        adapter = WechatOfficialAdapter()
        xml = (
            "<xml><ToUserName><![CDATA[gh_test]]></ToUserName>"
            "<FromUserName><![CDATA[oOpenid123]]></FromUserName>"
            "<CreateTime>1700000000</CreateTime>"
            "<MsgType><![CDATA[event]]></MsgType>"
            "<Event><![CDATA[subscribe]]></Event>"
            "<EventKey><![CDATA[qrscene_table_3]]></EventKey></xml>"
        )
        msg = adapter.parse_message(xml, tenant_id=7)
        assert msg.event_type == "follow"
        assert msg.content.ext["event_detail"]["scene"] == "qrscene_table_3"

    def test_passive_reply_swaps_users(self):
        adapter = WechatOfficialAdapter()
        xml = (
            "<xml><ToUserName><![CDATA[gh_test]]></ToUserName>"
            "<FromUserName><![CDATA[oOpenid123]]></FromUserName>"
            "<CreateTime>1700000000</CreateTime>"
            "<MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[hi]]></Content><MsgId>1</MsgId></xml>"
        )
        msg = adapter.parse_message(xml, tenant_id=7)
        reply = adapter.build_passive_reply(msg, "您好")
        assert "<ToUserName><![CDATA[oOpenid123]]>" in reply
        assert "<FromUserName><![CDATA[gh_test]]>" in reply
        assert "<MsgType><![CDATA[text]]>" in reply
        assert "<Content><![CDATA[您好]]>" in reply

    async def test_verify_callback_rejects_bad_signature(self):
        adapter = WechatOfficialAdapter()
        ctx = _ctx(Channel.WECHAT_OFFICIAL)
        headers = {"timestamp": "1700000000", "nonce": "n1", "signature": "deadbeef"}
        assert not await adapter.verify_callback(ctx, b"<xml/>", headers)


# ---- 美团（spec 04 §2.2） ----


class TestMeituanContract:
    SECRET = "mt_secret_456"

    def _payload(self, **overrides):
        body = {"timestamp": int(time.time()), "msg_id": "mt_msg_1", "event_type": "order_new",
                "order": {"order_id": "MT001", "status": 1, "total": 36.5, "ctime": "2026-12-22 12:00:00"}}
        body.update(overrides)
        return json.dumps(body, ensure_ascii=False).encode()

    def test_hmac_signature_valid_and_tampered(self):
        adapter = MeituanAdapter(mock=True)
        body = self._payload()
        sign = hmac_sha256_base64(self.SECRET, body)
        assert adapter.verify_signature(self.SECRET, body, sign, str(int(time.time())))
        # 篡改报文
        tampered = self._payload(msg_id="mt_msg_2")
        assert not adapter.verify_signature(self.SECRET, tampered, sign, str(int(time.time())))
        # 错误密钥
        assert not adapter.verify_signature("wrong", body, sign, str(int(time.time())))
        # 时间戳重放（>300s）
        assert not adapter.verify_signature(self.SECRET, body, sign, str(int(time.time()) - 400))
        # 非法时间戳
        assert not adapter.verify_signature(self.SECRET, body, sign, "abc")

    async def test_verify_callback_missing_sign(self):
        adapter = MeituanAdapter(mock=True)
        assert not await adapter.verify_callback(_ctx(Channel.MEITUAN, self.SECRET), b"{}", {})

    async def test_parse_order_callback_amounts_in_cents(self):
        adapter = MeituanAdapter(mock=True)
        ctx = _ctx(Channel.MEITUAN, self.SECRET)
        out = await adapter.parse(ctx, self._payload(), {"x-sign": "x"})
        assert len(out) == 1
        order = out[0]
        assert order.order_id == "meituan:MT001"
        assert order.amount.total_cent == 3650  # 36.5 元 -> 3650 分，无浮点误差
        assert order.sync_source == "callback"

    async def test_parse_review_callback(self):
        adapter = MeituanAdapter(mock=True)
        ctx = _ctx(Channel.MEITUAN, self.SECRET)
        body = json.dumps({
            "timestamp": int(time.time()), "msg_id": "mt_rev_1", "event_type": "new_review",
            "review": {"review_id": "r1", "rating": 2, "content": "慢", "order_id": "MT001",
                       "ctime": "2026-12-22 12:00:00"},
        }, ensure_ascii=False).encode()
        out = await adapter.parse(ctx, body, {})
        assert len(out) == 1
        msg = out[0]
        assert msg.event_type == "review"
        assert msg.content.ext["rating"] == 2
        assert msg.content.ext["reply_state"] == "pending"

    async def test_mock_fetch_reviews_filters_by_since(self):
        adapter = MeituanAdapter(mock=True)
        ctx = _ctx(Channel.MEITUAN, self.SECRET)
        recent = await adapter.fetch_reviews(ctx, datetime.now(UTC) - timedelta(minutes=30))
        assert len(recent) >= 1
        old = await adapter.fetch_reviews(ctx, datetime.now(UTC) + timedelta(minutes=1))
        assert old == []

    def test_sign_request_uppercase_sha256(self):
        adapter = MeituanAdapter(mock=True)
        sign = adapter.sign_request("app", "sec", 1700000000, {"b": "2", "a": "1"}, "")
        import hashlib
        expected = hashlib.sha256(b"a=1&b=2sec").hexdigest().upper()
        assert sign == expected

    async def test_reply_missing_credentials_raises(self):
        from app.config import get_settings

        settings = get_settings()
        old_id, old_secret = settings.meituan_app_id, settings.meituan_app_secret
        settings.meituan_app_id, settings.meituan_app_secret = "", ""
        try:
            adapter = MeituanAdapter(mock=False)
            ctx = TenantContext(tenant_id=1, store_id=1, channel=Channel.MEITUAN)
            with pytest.raises(ValueError, match="美团凭证缺失"):
                await adapter.reply_review(ctx, "rv_1", "抱歉")
        finally:
            settings.meituan_app_id, settings.meituan_app_secret = old_id, old_secret


# ---- 抖音（spec 04 §2.3） ----


class TestDouyinContract:
    TOKEN = "dy_token_789"

    def _sign(self, ts: str, nonce: str, body: bytes) -> str:
        return sha256_hex(f"{ts}{nonce}{body.decode()}{self.TOKEN}")

    def test_signature_valid_and_tampered(self):
        adapter = DouyinAdapter(mock=True)
        ts, nonce = "1700000000", "n9"
        body = json.dumps({"event": "review", "data": {"review_id": "dy1", "rating": 5}}).encode()
        sign = self._sign(ts, nonce, body)
        assert adapter.verify_signature(self.TOKEN, ts, nonce, body, sign)
        assert not adapter.verify_signature(self.TOKEN, ts, nonce, body + b"x", sign)
        assert not adapter.verify_signature("other", ts, nonce, body, sign)

    async def test_verify_callback_missing_fields(self):
        adapter = DouyinAdapter(mock=True)
        assert not await adapter.verify_callback(_ctx(Channel.DOUYIN, self.TOKEN), b"{}", {})
        body = b"{}"
        headers = {"timestamp": "1", "nonce": "n"}  # 缺 signature
        assert not await adapter.verify_callback(_ctx(Channel.DOUYIN, self.TOKEN), body, headers)

    async def test_parse_review_callback(self):
        adapter = DouyinAdapter(mock=True)
        ctx = _ctx(Channel.DOUYIN, self.TOKEN)
        body = json.dumps({
            "event": "review_create",
            "data": {"review_id": "dy_r1", "rating": 1, "content": "差",
                     "create_time": int(time.time() * 1000), "uid": "sec_u1"},
        }).encode()
        out = await adapter.parse(ctx, body, {"x-signature": "x"})
        assert len(out) == 1
        msg = out[0]
        assert msg.event_type == "review"
        assert msg.content.ext["rating"] == 1

    async def test_bad_review_goes_manual(self):
        adapter = DouyinAdapter(mock=True)
        ctx = _ctx(Channel.DOUYIN, self.TOKEN)
        result = await adapter.reply_review(ctx, "dy_seed_001", "抱歉", rating=2)
        assert result.startswith("manual:")  # 差评不自动下发

    async def test_good_review_requires_store_switch(self):
        adapter = DouyinAdapter(mock=True)
        ctx = _ctx(Channel.DOUYIN, self.TOKEN)  # review_auto_reply 默认 False
        result = await adapter.reply_review(ctx, "dy_seed_002", "谢谢", rating=4)
        assert result.startswith("skipped:")
        ctx_on = _ctx(Channel.DOUYIN, self.TOKEN)
        ctx_on.review_auto_reply = True
        result = await adapter.reply_review(ctx_on, "dy_seed_002", "谢谢", rating=4)
        assert result.startswith("mock:")

    async def test_publish_review_reply_bypasses_manual_gate(self):
        from app.platforms.mock import MockDouyinAdapter

        adapter = MockDouyinAdapter()
        ctx = _ctx(Channel.DOUYIN, self.TOKEN)
        # 店长已人工确认：即使是差评且未开自动回复，也直接发布
        result = await adapter.publish_review_reply(ctx, "dy_seed_001", "已人工确认的回复")
        assert result == "mock:reply:dy_seed_001"


# ---- POS 导入（spec 04 §2.4） ----


class TestPosImportContract:
    HEADER = "order_no,occurred_at,shop_no,total_amount,item_name,item_qty,pay_type,order_type,operator\n"

    @staticmethod
    def _recent() -> str:
        """导入窗口是「7 天内」，用例时间必须动态生成，避免跨天失效。"""
        from zoneinfo import ZoneInfo

        return (datetime.now(UTC).astimezone(ZoneInfo("Asia/Shanghai")) - timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    def _write(self, tmp_path, rows: str) -> str:
        p = tmp_path / "pos.csv"
        p.write_text(self.HEADER + rows, encoding="utf-8")
        return str(p)

    def test_valid_row(self, tmp_path):
        path = self._write(tmp_path, f"P001,{self._recent()},S1,36.50,酸菜鱼;米饭,1;2,cash,dinein,张三\n")
        out = PosImportAdapter().parse_import_file(path, tenant_id=1, shop_id=1)
        assert out.total == 1 and out.success == 1 and out.failed == 0
        order = out.orders[0]
        assert order.amount.total_cent == 3650
        assert order.status.value == "finished"
        assert order.delivery.type == "dinein"

    def test_amount_rules(self, tmp_path):
        t = self._recent()
        rows = (
            f"P1,{t},S1,0,酸菜鱼,1\n"  # 金额 0
            f"P2,{t},S1,100001,酸菜鱼,1\n"  # 超上限
            f"P3,{t},S1,abc,酸菜鱼,1\n"  # 非金额
        )
        out = PosImportAdapter().parse_import_file(self._write(tmp_path, rows), 1, 1)
        assert out.failed == 3 and out.success == 0
        assert "大于 0" in out.errors[0]["reason"]
        assert "上限" in out.errors[1]["reason"]

    def test_qty_must_match_item_count(self, tmp_path):
        rows = f"P1,{self._recent()},S1,10,酸菜鱼;米饭,1;2;3\n"
        out = PosImportAdapter().parse_import_file(self._write(tmp_path, rows), 1, 1)
        assert out.failed == 1
        assert "不一致" in out.errors[0]["reason"]

    def test_time_window(self, tmp_path):
        # 格式约定为门店时区（Asia/Shanghai）字符串
        from zoneinfo import ZoneInfo

        sh = ZoneInfo("Asia/Shanghai")
        now_sh = datetime.now(UTC).astimezone(sh)
        old = (now_sh - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
        future = (now_sh + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        rows = f"P1,{old},S1,10,酸菜鱼,1\nP2,{future},S1,10,酸菜鱼,1\n"
        out = PosImportAdapter().parse_import_file(self._write(tmp_path, rows), 1, 1)
        assert out.failed == 2
        assert "7 天前" in out.errors[0]["reason"]
        assert "5 分钟" in out.errors[1]["reason"]

    def test_missing_required_column(self, tmp_path):
        p = tmp_path / "bad.csv"
        p.write_text("order_no,total_amount\nP1,10\n", encoding="utf-8")
        with pytest.raises(ValueError, match="表头"):
            PosImportAdapter().parse_import_file(str(p), 1, 1)

    def test_missing_required_field_skips_row(self, tmp_path):
        rows = f"P1,{self._recent()},,10,酸菜鱼,1\n"  # shop_no 为空
        out = PosImportAdapter().parse_import_file(self._write(tmp_path, rows), 1, 1)
        assert out.failed == 1
        assert "必填项" in out.errors[0]["reason"]

    def test_shop_no_registration(self, tmp_path):
        rows = f"P1,{self._recent()},UNKNOWN,10,酸菜鱼,1\n"
        out = PosImportAdapter().parse_import_file(
            self._write(tmp_path, rows), 1, 1, shop_no_map={"S1": 1}
        )
        assert out.failed == 1
        assert "未注册" in out.errors[0]["reason"]

    def test_enum_validation(self, tmp_path):
        rows = f"P1,{self._recent()},S1,10,酸菜鱼,1,btc,dinein\n"
        out = PosImportAdapter().parse_import_file(self._write(tmp_path, rows), 1, 1)
        assert out.failed == 1
        assert "pay_type" in out.errors[0]["reason"]


# ---- 顾客哈希（spec 04 §1.4） ----


def test_customer_hash_stable_and_tenant_scoped():
    h1 = customer_hash(1, Channel.MEITUAN, "uid_1", salt="salt")
    h2 = customer_hash(1, Channel.MEITUAN, "uid_1", salt="salt")
    h3 = customer_hash(2, Channel.MEITUAN, "uid_1", salt="salt")
    assert h1 == h2
    assert h1 != h3  # 租户隔离
    assert len(h1) == 64
