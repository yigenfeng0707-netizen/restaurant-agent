"""应用配置：pydantic-settings 驱动，支持 .env 与环境变量。

密钥安全规则（方案 6.2/9.6）：
- 禁止任何密钥明文入库入仓；本文件只引用环境变量名，不承载任何密文。
- 数据库/Redis/各模型厂商凭据均通过 env 注入；KMS 与加密主密钥以引用 ID 表达。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="RA_",
        extra="ignore",
    )

    # ---- 运行环境 ----
    env: Literal["dev", "test", "staging", "prod"] = "dev"
    app_name: str = "restaurant-agent"
    api_prefix: str = "/api/v1"

    # ---- HTTP ----
    host: str = "0.0.0.0"
    port: int = 8000

    # ---- 数据库 ----
    database_url: str = "postgresql+asyncpg://ra:ra@localhost:5432/restaurant_agent"
    # 迁移/DDL 专用连接（dba_ddl 账号；未配置时回落 database_url，兼容开发/测试环境）
    migration_database_url: str = ""
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: float = 30.0

    # ---- Redis ----
    redis_url: str = "redis://localhost:6379/0"

    # ---- 会话与认证 ----
    jwt_secret: str = Field(default="dev-only-change-me", description="JWT 签名密钥，生产由环境注入")
    jwt_algorithm: str = "HS256"
    # E1-01：短期 access + 最长 7 天 refresh（rotate/revoke）。
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    login_max_fails_per_account: int = 5
    login_max_fails_per_ip: int = 20
    login_lock_seconds: int = 900
    password_min_length: int = 12

    # ---- 演示模式（仅演示环境；生产强校验拒绝） ----
    # 开启后指定账号免改密/免 2FA，直接按平台超管（platform_founder）签发会话。
    demo_mode: bool = False
    demo_superadmin_phone: str = "superadmin"
    demo_superadmin_password: str = "SuperDemo2026!"

    # ---- 字段级加密（L3/L4、平台凭证） ----
    # 密钥引用 ID：真实主密钥存放在 KMS / 加密配置中心，本配置仅存引用。
    crypto_key_id: str = "dev-key-001"
    # 开发环境兜底数据密钥（base64，32 字节）；生产环境置空并强制走 KMS。
    dev_data_key_b64: str | None = None

    # ---- 大模型厂商（值均为 API Key 引用或 env 注入，禁止硬编码） ----
    llm_timeout_sec: float = 15.0
    llm_embed_timeout_sec: float = 30.0
    zhipu_api_key: str = ""
    dashscope_api_key: str = ""  # 阿里百炼（qwen 系列）
    deepseek_api_key: str = ""
    volc_api_key: str = ""       # 火山引擎（doubao 系列）
    scnet_api_key: str = ""      # 国家超算互联网 SCNet（Anthropic 协议）
    scnet_base_url: str = "https://api.scnet.cn/api/llm/anthropic/v1/messages"
    scnet_model: str = "GLM-5.3-Flash-Event"
    # SCNet 单价（元/千 token）未随网关返回，默认按主力大模型保守估算，可用 RA_ 环境变量按合同单价覆盖
    scnet_input_price_per_1k: float = 0.002
    scnet_output_price_per_1k: float = 0.006
    enable_mock_llm: bool = True  # dev/staging 默认 mock，避免无资质时调用真实厂商

    # ---- 有界工具循环（阶段 1：tool_calls + 提案审批）----
    tool_loop_enabled: bool = True
    tool_loop_max_steps: int = 4
    tool_loop_timeout_sec: float = 25.0
    tool_loop_max_tokens: int = 2500
    tool_timeout_sec: float = 5.0
    proposal_ttl_sec: int = 7200

    # ---- 配额（方案 9.2） ----
    quota_reset_day: int = 1          # 每月 1 日重置
    store_daily_turn_limit: int = 500  # 单店单日交互上限（轮）
    customer_session_burst: int = 30   # 同一顾客 10 分钟内会话轮数上限
    customer_session_window_min: int = 10

    # ---- 限流（方案 9.4） ----
    tenant_qps_consult: int = 2     # 咨询应答每租户 QPS
    tenant_qps_data: int = 1        # 数据查询每租户 QPS
    global_concurrency: int = 32    # 全局并发池（起步期）
    tenant_circuit_breaker_threshold: float = 0.30  # 错误率熔断阈值
    tenant_circuit_breaker_sec: int = 600          # 熔断 10 分钟

    # ---- webhook 消息流控（spec 06 Q1：滑动窗口） ----
    webhook_msg_limit_per_customer: int = 20  # 同一顾客 60 秒内回调条数上限
    webhook_msg_window_sec: int = 60

    # ---- 消息触达配额（方案 9.3） ----
    wechat_template_daily_limit: int = 200
    sms_daily_limit: int = 20

    # ---- 平台同步（方案 5.4） ----
    meituan_order_poll_sec: int = 300   # 美团订单 5 分钟轮询
    review_poll_sec: int = 1800         # 评价 30 分钟轮询
    sync_lag_alert_min: int = 30        # 同步延迟告警阈值
    platform_http_timeout_sec: float = 10.0

    # ---- 微信公众号 ----
    wechat_token: str = ""        # 回调验签 token
    wechat_appid: str = ""
    wechat_secret: str = ""
    wechat_aes_key: str = ""      # 消息加解密密钥（兼容模式）
    # ---- 微信小程序（code2session 正式接入） ----
    wechat_mini_appid: str = ""
    wechat_mini_secret: str = ""
    # ---- 微信支付 API v3（JSAPI） ----
    wechat_pay_mchid: str = ""
    wechat_pay_serial_no: str = ""            # 商户 API 证书序列号
    wechat_pay_private_key: str = ""          # 商户 API 私钥 PEM（支持 \n 转义）
    wechat_pay_api_v3_key: str = ""           # 32 位 APIv3 密钥（回调资源 AES-GCM 解密）
    wechat_pay_platform_public_key: str = ""  # 微信支付平台公钥/证书（回调解密验签）
    wechat_pay_notify_url: str = ""           # 支付结果回调地址（公网 HTTPS）
    # jsapi=微信内/小程序内拉起支付（需 openid）；native=微信扫码收款（H5 展示二维码）
    wechat_pay_mode: str = "jsapi"
    # ---- 支付宝（小程序 / 当面付 / 电脑网站支付） ----
    alipay_app_id: str = ""                   # 支付宝小程序/应用的 APPID
    alipay_private_key: str = ""              # 应用私钥 PEM
    alipay_public_key: str = ""               # 支付宝公钥 PEM（回调验签）
    alipay_gateway: str = "https://openapi.alipay.com/gateway.do"
    alipay_notify_url: str = ""
    # precreate=当面付（接口出码）；page=电脑网站支付（跳收银台）；mini=支付宝小程序支付（需 buyer_id）
    alipay_pay_mode: str = "precreate"
    alipay_return_url: str = ""               # 电脑网站支付支付完成回跳地址
    # 电脑网站支付收银台模式：留空=标准收银台（支持扫码 + 电脑登录账户付款）；4=仅二维码扫码
    alipay_qr_pay_mode: str = ""

    # ---- 美团 / 抖音（服务商模式） ----
    meituan_app_id: str = ""
    meituan_app_secret: str = ""
    douyin_app_id: str = ""
    douyin_app_secret: str = ""

    # ---- 监控告警 ----
    wecom_webhook_url: str = ""   # 企业微信机器人
    # 通用 Webhook 通知渠道（POST JSON：{level,title,detail,time}；与企微/飞书可同时启用）
    alert_webhook_url: str = ""
    # 飞书自定义机器人 Webhook（可选加签密钥：启用后 payload 带 timestamp + sign）
    feishu_webhook_url: str = ""
    feishu_webhook_secret: str = ""
    # 企业微信 @负责人：逗号分隔手机号（配置后改用 text 消息携带 mentioned_mobile_list）
    wecom_mention_mobiles: str = ""
    metrics_retention_days: int = 90
    # 业务/质量告警阈值（P15 告警闭环）
    alert_satisfaction_min_samples: int = 5     # 满意度告警最小样本数（近 7 天）
    alert_satisfaction_min_rate: float = 0.7    # 满意度低于该比例触发告警
    alert_guardrail_block_min_samples: int = 20  # 护栏拦截率告警最小样本数（近 24 小时）
    alert_guardrail_block_rate: float = 0.2     # 拦截率高于该比例触发告警
    alert_queue_backlog_threshold: int = 100    # 会话队列积压阈值（条）

    # ---- 前后端分离（spec 07） ----
    # 跨域白名单（逗号分隔）；空 = 不允许跨域（生产默认）。
    # 禁止 "*"（浏览器禁止 * + credentials 组合，生产 _prod_guards 直接拒绝启动）。
    cors_origins: str = ""
    # true → 会话/CSRF Cookie 使用 SameSite=None; Secure（模式 B 跨域部署）
    cookie_cross_site: bool = False
    # 新管理后台 SPA dist 目录（相对 backend/ 或绝对路径）；缺省/不存在时回落 admin-legacy 旧单页
    admin_static_dir: str = "static/admin"

    # ---- 备份 ----
    backup_full_hour: int = 3     # 每日全量备份时刻（凌晨低峰）
    backup_incr_minutes: int = 60  # 每小时增量

    # ---- 灰度发布（方案 7.2） ----
    grayscale_enabled: bool = False

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def cors_origin_list(self) -> list[str]:
        """解析 RA_CORS_ORIGINS（逗号分隔，去空白、去空项）。"""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _prod_guards(self) -> Settings:
        """生产环境启动强校验（评审 A3）：默认密钥/Mock/验签密钥为空直接拒绝启动。"""
        if self.env != "prod":
            return self
        errors: list[str] = []
        if not self.jwt_secret or self.jwt_secret == "dev-only-change-me" or len(self.jwt_secret) < 32:
            errors.append("RA_JWT_SECRET 必须为 ≥32 字节随机值（禁默认值）")
        if self.enable_mock_llm:
            errors.append("RA_ENABLE_MOCK_LLM 生产必须为 false")
        if self.demo_mode:
            errors.append("RA_DEMO_MODE 生产必须为 false（演示超管免 2FA 只在演示环境允许）")
        if not self.wechat_token:
            errors.append("RA_WECHAT_TOKEN 必须配置（否则微信回调验签 fail-open）")
        if not self.meituan_app_secret:
            errors.append("RA_MEITUAN_APP_SECRET 必须配置（否则美团回调验签 fail-open）")
        if not self.douyin_app_secret:
            errors.append("RA_DOUYIN_APP_SECRET 必须配置（否则抖音回调验签 fail-open）")
        if not self.dev_data_key_b64:
            errors.append("RA_DEV_DATA_KEY_B64 必须配置（字段级加密数据密钥；生产应由 KMS 注入）")
        if "*" in self.cors_origin_list:
            errors.append("RA_CORS_ORIGINS 不允许包含 *（必须显式白名单；* 与 credentials 不兼容）")
        if errors:
            raise ValueError("生产配置校验失败：\n  - " + "\n  - ".join(errors))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
