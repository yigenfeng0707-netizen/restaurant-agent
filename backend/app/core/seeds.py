"""种子数据（spec 02 §8 seeds）：路由表、六条护栏、意图规则、兜底话术。

幂等执行：INSERT ... ON CONFLICT DO NOTHING / UPDATE（pg_insert，JSONB 走 ORM 类型绑定）。
执行入口：`python -m app.core.seeds`（部署后 / 沙箱初始化时运行）。
"""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.session import AsyncSessionFactory
from app.db.tenant import without_tenant_filter
from app.llm.gateway.router import DEFAULT_ROUTES
from app.models.ai import GuardrailRule, IntentRule, LlmRoute
from app.models.kb import Script

# 意图规则（spec 03 §2.2 内置规则）
INTENT_RULES = [
    ("urge_order", "催单|还没到|多久能到|出餐了吗|超时|怎么还没", 1.0, 100),
    ("reserve", "预订|预约|订位|订个|留座|几位|今晚有位", 1.0, 90),
    ("complain", "投诉|差评|难吃|不卫生|拉肚子|退款|赔偿|态度差", 1.2, 95),
    ("escalate", "拉肚子|食物中毒|过敏|恶心|头晕|不舒服", 2.0, 200),
    ("consult", "多少钱|价格|价位|人均|优惠|打折|套餐", 1.0, 80),
    ("ops_query", "今日营收|营业额|日报|简报|备货|库存|明天进多少货", 1.0, 70),
    ("chitchat", "你好|在吗|谢谢|再见", 0.5, 60),
]

# 兜底话术（每场景至少一条——话术库直答零模型路径的前提，spec 03 §8.3）
SEED_SCRIPTS = [
    ("greeting", ["你好", "在吗", "有人吗"], "您好，欢迎光临！请问有什么可以帮您？"),
    ("complaint", ["投诉", "难吃", "态度差"], "非常抱歉给您带来不好的体验，已为您记录并转交门店负责人，我们会尽快处理并给您回复。"),
    ("refund", ["退款", "退钱", "赔偿"], "您的问题我们已记录，门店负责人会尽快与您联系处理，请放心。"),
    ("fallback", ["人工", "客服", "老板"], "这个问题我帮您转接门店负责人，请稍等，马上为您处理。"),
]


async def seed_llm_routes(session) -> None:  # type: ignore[no-untyped-def]
    for scene, route in DEFAULT_ROUTES.items():
        await session.execute(
            pg_insert(LlmRoute)
            .values(
                scene=scene,
                primary_model=route.primary_model,
                fallback_chain=list(route.fallback_chain),
                cache_ttl_sec=route.cache_ttl_sec,
                priority=route.priority,
                enabled=True,
            )
            .on_conflict_do_update(
                index_elements=["scene"],
                set_={
                    "primary_model": route.primary_model,
                    "fallback_chain": list(route.fallback_chain),
                    "cache_ttl_sec": route.cache_ttl_sec,
                    "priority": route.priority,
                },
            )
        )


async def seed_intent_rules(session) -> None:  # type: ignore[no-untyped-def]
    for intent, pattern, weight, priority in INTENT_RULES:
        await session.execute(
            pg_insert(IntentRule)
            .values(
                intent=intent, pattern=pattern, is_regex=False,
                weight=weight, priority=priority, enabled=True,
            )
            .on_conflict_do_nothing()
        )


async def seed_guardrail_rules(session) -> None:  # type: ignore[no-untyped-def]
    """六条护栏默认规则（CI 校验全部 enabled；结构对齐 GuardrailRule 表）。"""
    from app.agent.guardrail import default_rules  # 延迟导入（规则引擎）

    for rule in default_rules():
        await session.execute(
            pg_insert(GuardrailRule)
            .values(
                code=rule["code"], name=rule["name"], enabled=True, order_no=rule["order_no"],
                keywords=list(rule["keywords"]), regexes=list(rule["regexes"]),
                conditions=rule.get("conditions") or {}, actions=list(rule["actions"]),
            )
            .on_conflict_do_update(
                index_elements=["code"],
                set_={
                    "order_no": rule["order_no"],
                    "keywords": list(rule["keywords"]),
                    "regexes": list(rule["regexes"]),
                    "conditions": rule.get("conditions") or {},
                    "actions": list(rule["actions"]),
                },
            )
        )


async def seed_scripts(session, tenant_id: int = 1, store_id: int = 1) -> None:  # type: ignore[no-untyped-def]
    for scene, keys, content in SEED_SCRIPTS:
        await session.execute(
            pg_insert(Script)
            .values(
                tenant_id=tenant_id, store_id=store_id, scene=scene,
                trigger_keys=keys, content=content, version_no=1, is_active=True,
            )
            .on_conflict_do_nothing()
        )


async def bootstrap_admin_user(session) -> bool:
    """一次性创建初始管理员（仅显式 CLI 调用，run() 不自动创建）。

    需 RA_BOOTSTRAP_ADMIN=true 且 RA_BOOTSTRAP_ADMIN_PASSWORD(>=12位) 由部署任务注入；
    新账号 must_change_password=True，首次登录必须改密后才能绑定 2FA。
    """
    import os

    from app.core.security import hash_password
    from app.models.tenant import User

    if os.getenv("RA_BOOTSTRAP_ADMIN", "false").lower() != "true":
        return False
    password = os.getenv("RA_BOOTSTRAP_ADMIN_PASSWORD")
    if not password or len(password) < 12:
        print("[bootstrap] 跳过：需设置 RA_BOOTSTRAP_ADMIN_PASSWORD(>=12位)")
        return False

    phone_mac = os.getenv("RA_BOOTSTRAP_ADMIN_PHONE", "admin")
    tenant_id = int(os.getenv("RA_BOOTSTRAP_ADMIN_TENANT_ID", "1"))
    with without_tenant_filter():
        existing = await session.execute(
            pg_insert(User)
            .values(
                tenant_id=tenant_id,
                user_type="admin",
                name="平台管理员",
                phone_mac=phone_mac,
                password_hash=hash_password(password),
                status="active",
                must_change_password=True,
                token_version=1,
            )
            .on_conflict_do_nothing()
        )
    if existing.rowcount:
        print("[bootstrap] 已创建初始管理员（口令来自环境变量；首次登录强制改密）")
        return True
    print("[bootstrap] 管理员已存在，未改动")
    return False


async def bootstrap_demo_superadmin(session) -> bool:
    """演示模式专用超管：免改密 / 免 2FA，登录即 platform_founder（生产强校验禁止 demo_mode）。"""
    from app.config import get_settings
    from app.core.security import hash_password
    from app.models.tenant import User

    settings = get_settings()
    if not settings.demo_mode:
        return False
    with without_tenant_filter():
        created = await session.execute(
            pg_insert(User)
            .values(
                tenant_id=1,
                user_type="admin",
                name="演示超级管理员",
                phone_mac=settings.demo_superadmin_phone,
                password_hash=hash_password(settings.demo_superadmin_password),
                status="active",
                must_change_password=False,
                token_version=1,
            )
            .on_conflict_do_nothing()
        )
    if created.rowcount:
        print(f"[bootstrap] 演示超管 {settings.demo_superadmin_phone} 已创建（免改密 / 免 2FA）")
        return True
    print("[bootstrap] 演示超管已存在，未改动")
    return False


async def seed_demo_tenant_store(session) -> bool:  # type: ignore[no-untyped-def]
    """演示模式：创建租户 1 / 门店 1，让看板、简报、备货与门店端有归属主体。"""
    from sqlalchemy import text

    from app.config import get_settings

    if not get_settings().demo_mode:
        return False
    with without_tenant_filter():
        await session.execute(
            text(
                "INSERT INTO tenants (id, name, plan_type, status, quota_tokens_month, max_stores, "
                "max_turns_per_day) OVERRIDING SYSTEM VALUE "
                "VALUES (1, '老王餐饮（演示）', 'pro', 'active', 300000, 3, 800) "
                "ON CONFLICT (id) DO NOTHING"
            )
        )
        await session.execute(
            text(
                "INSERT INTO stores (id, tenant_id, name, status, city, address, timezone, "
                "business_hours, booking_rules, delivery_radius) OVERRIDING SYSTEM VALUE "
                "VALUES (1, 1, '中山路店', 'open', '杭州', '中山路 88 号', 'Asia/Shanghai', "
                "'{}'::jsonb, '{}'::jsonb, 3) "
                "ON CONFLICT (id) DO NOTHING"
            )
        )
        for table in ("tenants", "stores"):
            await session.execute(
                text(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"GREATEST((SELECT COALESCE(MAX(id), 0) FROM {table}), 1))"
                )
            )
    print("[bootstrap] 演示租户/门店已就绪（tenant 1 / store 1）")
    return True


async def seed_demo_activity(
    session, tenant_id: int = 1, store_id: int = 1, customers: int = 60, days: int = 60
) -> bool:  # type: ignore[no-untyped-def]
    """演示模式：生成顾客与订单样本，供「顾客画像 / 登录行为」演示（已有顾客则跳过）。"""
    import datetime as dt
    import random

    from sqlalchemy import func, select

    from app.config import get_settings
    from app.models.tenant import Customer
    from app.models.trade import Order

    if not get_settings().demo_mode:
        return False
    with without_tenant_filter():
        existing = await session.execute(select(func.count()).select_from(Customer))
    if existing.scalar_one():
        print("[seed] 已有顾客数据，跳过演示样本")
        return False

    rnd = random.Random(20261227)
    tag_pool = [
        "附近上班", "价格敏感", "高频复购", "午市客", "晚市客",
        "外卖为主", "堂食为主", "偏好辣", "关注优惠", "新客",
    ]
    platforms = ["微信小程序", "美团", "抖音"]
    now = dt.datetime.now(dt.UTC)

    people: list[Customer] = []
    for i in range(customers):
        created = now - dt.timedelta(days=rnd.randint(0, days), hours=rnd.randint(0, 20))
        consented = rnd.random() < 0.86
        people.append(
            Customer(
                tenant_id=tenant_id,
                store_id=store_id,
                customer_hash=f"demo-{i:03d}",
                nickname=f"顾客{i + 1:02d}",
                tags=rnd.sample(tag_pool, rnd.randint(1, 3)),
                consent_at=created if consented else None,
                phone_consent_at=(
                    created if consented and rnd.random() < 0.55 else None
                ),
            )
        )
    session.add_all(people)
    await session.flush()

    orders: list[Order] = []
    seq = 0
    for idx, person in enumerate(people):
        # 复购分布：约 25% 高频，40% 中频，其余低频；10% 订单为无顾客归属
        volume = rnd.choices([4, 8, 12, 16, 20, 28], weights=[15, 20, 20, 20, 15, 10])[0]
        for _ in range(volume):
            seq += 1
            placed = now - dt.timedelta(days=rnd.randint(0, days), hours=rnd.randint(0, 22))
            orders.append(
                Order(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    platform=rnd.choice(platforms),
                    platform_order_id=f"demo-{idx:03d}-{seq:04d}",
                    customer_id=person.id,
                    status="completed",
                    pay_amount=rnd.choice([18, 22, 28, 35, 42, 58, 68, 88, 128, 168, 228]),
                    pickup_type=rnd.choices(
                        ["dine_in", "takeout", "delivery"], weights=[45, 35, 20]
                    )[0],
                    placed_at=placed,
                    paid_at=placed,
                    completed_at=placed,
                )
            )
    session.add_all(orders)
    await session.flush()

    # 菜单与订单明细：看板 TOP 销量、备货预测都依赖这两张表
    from app.models.kb import MenuItem
    from app.models.trade import OrderItem

    menu_seed = [
        ("招牌牛肉面", "主食", 28, 9),
        ("酸菜鱼", "热菜", 68, 24),
        ("小炒黄牛肉", "热菜", 58, 21),
        ("凉拌黄瓜", "凉菜", 16, 4),
        ("冰豆花", "甜品", 12, 3),
        ("柠檬茶", "饮品", 15, 4),
    ]
    menu: list[MenuItem] = [
        MenuItem(
            tenant_id=tenant_id,
            store_id=store_id,
            name=name,
            category=category,
            price=price,
            cost=cost,
            is_available=True,
        )
        for name, category, price, cost in menu_seed
    ]
    session.add_all(menu)
    await session.flush()

    lines: list[OrderItem] = []
    for order in orders:
        if rnd.random() > 0.85:
            continue
        for item in rnd.sample(menu, rnd.randint(1, 3)):
            qty = rnd.randint(1, 2)
            lines.append(
                OrderItem(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    menu_item_id=item.id,
                    name=item.name,
                    quantity=qty,
                    unit_price=item.price,
                    subtotal=float(item.price) * qty,
                )
            )
    session.add_all(lines)
    await session.flush()

    # 工作台演示单：当日各状态各留 1 单，便于演示接单/出餐/完成
    live: list[Order] = []
    for status, minutes_ago in (("placed", 4), ("paid", 9), ("cooking", 16), ("delivered", 25)):
        placed = now - dt.timedelta(minutes=minutes_ago)
        live.append(
            Order(
                tenant_id=tenant_id,
                store_id=store_id,
                platform="微信小程序",
                platform_order_id=f"LIVE-{status.upper()}",
                customer_id=people[0].id if people else None,
                status=status,
                pay_amount=68,
                pickup_type="dine_in",
                placed_at=placed,
                paid_at=placed if status != "placed" else None,
            )
        )
    session.add_all(live)
    await session.flush()

    live_lines: list[OrderItem] = []
    for order in live:
        for item in menu[:2]:
            live_lines.append(
                OrderItem(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    menu_item_id=item.id,
                    name=item.name,
                    quantity=1,
                    unit_price=item.price,
                    subtotal=item.price,
                )
            )
    session.add_all(live_lines)
    await session.flush()

    # 评价样本：差评优先展示与回复流程演示
    from app.models.trade import Review

    review_seed = [
        ("美团", 2, "等了四十分钟才上菜，面条也坨了", 3),
        ("抖音", 3, "味道还行，就是排队太久", 6),
        ("美团", 1, "汤里有头发，非常失望", 9),
        ("微信小程序", 5, "牛肉面很香，老板服务也热情", 12),
        ("美团", 2, "份量比以前少了不少", 20),
        ("抖音", 4, "环境干净，出餐挺快", 26),
    ]
    session.add_all(
        [
            Review(
                tenant_id=tenant_id,
                store_id=store_id,
                platform=platform,
                platform_review_id=f"RV-DEMO-{idx}",
                rating=rating,
                content=content,
                reply_status="pending",
                synced_at=now - dt.timedelta(hours=hours_ago),
            )
            for idx, (platform, rating, content, hours_ago) in enumerate(review_seed, 1)
        ]
    )
    await session.flush()
    print(
        f"[seed] 演示样本：{len(people)} 位顾客 / {len(orders)} 笔订单 / "
        f"{len(menu)} 个菜品 / {len(lines)} 条明细"
    )
    return True


async def run(*, bootstrap_admin: bool = False) -> None:
    async with AsyncSessionFactory() as session:
        await seed_llm_routes(session)
        await seed_intent_rules(session)
        await seed_guardrail_rules(session)
        await seed_scripts(session)
        if bootstrap_admin:
            await bootstrap_admin_user(session)
        await bootstrap_demo_superadmin(session)
        await seed_demo_tenant_store(session)
        await seed_demo_activity(session)
        await session.commit()
        print("[seed] 种子数据完成（路由 7 / 护栏 6 / 意图 7 / 话术 4；管理员不自动创建）")


if __name__ == "__main__":
    import asyncio
    import sys

    asyncio.run(run(bootstrap_admin="--bootstrap-admin" in sys.argv))
