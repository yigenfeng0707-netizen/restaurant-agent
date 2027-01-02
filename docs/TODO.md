# 餐饮小门店智能体 —— 分阶段开发 TODO

> 按 SPEC.md 与 docs/spec/01-06 执行。勾选规则：✅ 已完成并自测；🚧 进行中；⬜ 待办。
> 每阶段结束跑对应冒烟/单测，阶段间保持前向兼容。

## P0 工程骨架 ✅

- ✅ 项目目录结构（backend/app + admin-web + deploy + .github）
- ✅ pyproject 依赖（FastAPI/SQLAlchemy2 异步/pgvector/Redis/APScheduler/cryptography/JWT/TOTP/structlog）
- ✅ 配置管理 `app/config.py`（RA_ 前缀，密钥仅环境注入）
- ✅ 结构化日志 `core/logging.py`（PII 过滤中间件）
- ✅ 租户上下文 `core/tenant.py`（contextvar）
- ✅ 字段加密 `core/crypto.py`（AES-256-GCM + 脱敏函数）
- ✅ 限流熔断 `core/ratelimit.py`、Redis 客户端 `core/redis.py`
- ✅ 监控告警 `monitoring/alerts.py`（阈值 + 企微机器人 + 去重）
- ✅ Docker Compose（app-web + app-worker + pg16/pgvector + redis7）、Dockerfile、entrypoint
- ✅ GitHub Actions CI（lint→unit→guardrail→build）
- ✅ Alembic 骨架（async env.py，前向兼容规范）

## P1 数据模型与迁移 ✅

- ✅ `db/mixins.py`：TenantScopedMixin/TimestampMixin/软删除
- ✅ `db/tenant.py`：do_orm_execute 行级过滤 + before_flush 写入校验 + skip_tenant_filter
  - 注：SQLAlchemy 2.1 移除 `with_loader_criteria` 的 `include_criteria` 后，mixin 基类方式静默失效，已改为对每个已映射子类逐个注入（见 `app/db/tenant.py`）
- ✅ `models/` 全部表（spec 02 §3，共 44 张，含 forecast_accuracy）
- ✅ 首个迁移：CREATE EXTENSION vector + 全部建表
- ✅ 种子数据：套餐 8w/25w/60w、意图规则、护栏 6 条默认规则、路由表默认值
- ✅ `models/__init__.py` 汇总导出（Alembic metadata）
- ✅ Pydantic schemas 骨架
- ✅ 单测：双租户隔离断言（tests/unit/test_tenant_isolation.py）

## P2 LLM 网关与配额计费 ✅

- ✅ providers：OpenAICompat 基类 + 厂商 profile + MockProvider
- ✅ router：场景路由表 + 降级链 + 配额联动
- ✅ cache：知识库版本号缓存键
- ✅ cost：单价表 + 缓存命中 15% 口径
- ✅ client：LLMGateway（并发池/降级/计量钩子）
- ✅ meter 落库：quota_usage_daily 增量写 + llm_usage_log + 日环比 3 倍告警
- ✅ quota_gate：配额水位（ok/warn/degraded/limited）实现（billing 服务）
- ✅ 配额重置任务（每月 1 日 00:05）；单店 500 轮/顾客 30 轮限流接入
- ✅ 单测：路由/降级/计量/缓存（Q1-Q6、B 类计费用例）
  - Q1 滑窗：SlidingWindowLimiter（ZSET 精确滑窗）+ webhook 429+Retry-After +
    Redis 故障 fail-open；编排层 C5：顾客 30 轮/10 分钟、单店 500 轮/日
    （超限转人工话术、不调模型）、租户咨询 2 QPS（瞬时拥塞抛回队列重投）
  - Q3 冻结：配额 100% 时非核心场景（low 优先级）直接拒绝、核心场景继续；
    warn 水位降级链切最低价模型（qwen-flash 首选断言）
  - Q4 重置：超配额告警幂等（重跑不重复）、ra:rl:* 清理、未超配额不误伤
  - B 类计费：订阅周期/试用、加油包 0.05 元/千 tokens（修复两个落库缺陷：
    invoices.subscription_id 改可空（FK 违规）+ issued_at 补默认值（NOT NULL））

## P3 Agent 编排 + 护栏 + RAG ✅

- ✅ `agent/intent.py`：规则层（关键词/正则 + 槽位抽取）+ 模型兜底（0.70/0.40 阈值）
  - 修复：价格咨询规则误标 complain 且权重低于阈值，已改 consult/1.0
- ✅ `agent/router.py` + `agent/skills/`：8 技能
- ✅ `agent/state.py`：Redis 短时记忆（最近 3 轮）
- ✅ `agent/guardrail/`：R1-R6 检测器 + 短路执行 + guardrail_rule 配置化 + guardrail_audit
  - 修复：R2 医疗关键词补「治病」
- ✅ `rag/splitter.py`：四类文档切分
- ✅ `rag/index.py`：嵌入入库（批量/重试）+ 混合检索
- ✅ `rag/version.py`：版本快照 + 回滚
- ✅ 话术库直答兜底（fallback/script_bank）
- ✅ 护栏测试集（tests/guardrail*）
- ✅ 单测：护栏引擎、意图分类

## P4 平台适配层 ✅

- ✅ `platforms/models.py`：统一消息/订单/评价/凭证模型
- ✅ `platforms/creds.py`：CredentialVault（AES-256-GCM + LRU 缓存 + 状态机）
- ✅ `platforms/adapters/wechat.py`：sha1 验签、AES 解密、XML 解析、被动回复、客服/模板消息、access_token 双级缓存 + SETNX 锁
- ✅ `platforms/adapters/meituan.py`：HMAC 验签 + 300s 防重放、订单/评价拉取、消息代发、token 刷新、请求签名
- ✅ `platforms/adapters/douyin.py`：SHA256 验签、评价拉取/回调、差评人工确认 + 好评开关
- ✅ `platforms/adapters/cashier.py`：POS CSV 导入校验（金额/数量/时间窗/表头）
- ✅ 回调主流程：webhook 路由（验签→双层幂等→解析→落库→入队→ACK）
  - 修复：IdempotencyKey.created_at 无默认值导致回调落库 500（Core pg_insert 不触发 ORM default）
  - ✅ webhook 门店路由已按 platform_accounts.app_id 查表（app/platforms/route.py）：
    微信 ToUserName / 美团 X-App-Id / 抖音 payload.app_id；未命中非生产回退 (1,1)、生产 404 fail-closed；
    顺带修复 tenant_admin 缺 review:read/review:write 权限导致店长打不开评价工作台
- ✅ 轮询调度：分片错峰（20 槽）+ 游标 + 退避（tasks/scheduler + order_pull/review_sync）
- ✅ 降级模式：健康状态机 + 仅记录模式 + 恢复补同步（platforms/degrade.py）
- ✅ Mock 适配器 + 适配器工厂（platforms/mock.py）
- ✅ 契约测试：tests/unit/test_platform_contracts.py（三平台合法/篡改验签、金额精度、POS 校验）
- ✅ 验收脚本：scripts/platform_integration_check.py（幂等/仅记录/补同步/分槽均匀，7/7 通过）

## P5 定时任务与预测 ✅

- ✅ `tasks/scheduler.py`：APScheduler 注册接口 + 分片错峰执行器
- ✅ `tasks/worker.py`：消费组主循环 + 退避重投 + 死信告警 + 优雅退出
- ✅ jobs：brief/forecast/reconcile/expiry/review_sync/order_pull/quota_reset/monthly_ledger/token_refresh/metrics_daily
- ✅ `forecast/restock.py`：移动平均 × 节假日 × 天气，区间输出，冷启动，命中率回退
  - 修复：命中率按 spec 03 §6.4 落 forecast_accuracy 表（原先误存不存在的 store.setting 字段）
- ✅ 简报/差评 prompt 模板（agent/prompts.py）
- ✅ 单测：预测算法（含冷启动/回退）

## P6 应用服务层 ✅

- ✅ tenant_svc / billing_svc / quota_svc / session_svc / audit_svc / notify_svc
- ✅ kb_svc / report_svc / forecast_svc / sync_svc（薄封装委托 rag/ 与 tasks/jobs/）
- ✅ 导出审批流（申请/审批 + TOTP 二次确认 + L4 明文硬阻断，admin/business.py）
- ✅ 顾客权利请求工具（查询/更正/删除留痕）→ 已在 P8 完成（privacy_svc + admin/privacy + 10 单测）
- ✅ RBAC + TOTP + JWT 依赖注入（api/deps.py）

## P7 API 层 ✅

- ✅ webhook：wechat/meituan/douyin
- ✅ admin：auth(2fa)/tenant/store/kb/script/billing/quota/report/audit/export/gray
- ✅ miniapp：auth/dashboard/message/brief/forecast/feedback/handoff
- ✅ ops：health/readiness/metrics/gray/circuits（熔断查看 + 复位，网关补 reset_circuit）
- ✅ OpenAPI 导出（scripts/export_openapi.py → docs/openapi.json，40 路径/47 操作）
- ✅ 冒烟 20 项（tests/smoke/test_smoke.py S01-S20）

## P8 安全合规加固 ✅

- ✅ DataLevel 字段标注（44 模型全量 `__data_level_default__` + 例外字段 `__data_level__`）
  + `test_all_fields_classified` / `test_l4_fields_are_encrypted_columns` CI 门禁（tests/unit/test_security_compliance.py）
- ✅ 响应脱敏中间件（MaskingResponseMiddleware 已注册）+ 脱敏单测
- ✅ 审计链式哈希（audit_svc.write_audit）+ detail 白名单 + 180 天清理任务
  （tasks/jobs/audit_retention.py，每日 02:00，分批删除 audit_logs + guardrail_audit）
- ✅ 日志 PII 过滤（structlog processor：敏感键打码 + 手机号正则）+ `test_logs_never_contain_pii`
- ✅ 备份/恢复演练脚本（scripts/backup_check.sh 大小环比/WAL 延迟/校验和/审计事件；
  scripts/restore_drill.py 行数基线/金额核对/审计链/解密抽样）
- ✅ 上线安全检查单逐项验收（spec 05 §11）→ docs/security-checklist.md：
  14 项已自动验证（测试/脚本可复现）、19 项标注生产人工验收方法与放行条件（🔒 一票否决项全列出）
- ✅ 顾客权利请求工具（spec 05 §8：models/privacy.py + service/privacy_svc.py + api/routers/admin/privacy.py
  + 每日 03:30 硬删任务；query 摘要/correct diff 留痕/delete 软删+30 天观察期硬删/reject 法定理由，
  全程写 privacy.* 审计；10 个单测）

## P9 部署与发布 ✅

- ✅ compose dev/staging/prod 三套 override（deploy/docker-compose.override.{staging,prod}.yml，prod 密钥强制注入 + WAL 归档）
- ✅ 灰度脚本（release.sh：发布窗口守卫周二/周四 10-17 点 → 构建/拨测 → gray/on 10% 种子门店 → 24h 后 full 全量；force 紧急通道）
- ✅ 回滚脚本（rollback.sh：关灰度 → 切 TAG → 拨测确认）
- ✅ 拨测脚本（probe.sh：每分钟，连 3 次失败 → 企微机器人告警）
- ✅ 备份 cron/systemd timer（deploy/backup.cron：每日 02:00 全量 + 每小时关键表增量 + 30 天保留）
- ✅ 发布窗口守卫（release.sh 内置，force 跳过需显式）

## P10 专家评审与验收 🚧

- ✅ 架构/数据/AI/平台/安全/测试六路专家代码评审（docs/review/）
- ✅ 修复 P0 全部 12 项：
  - 架构：异步主链路接线（worker 消费队列→编排→客服消息回发）、生产配置启动强校验、miniapp 登录 env 门禁（角色降为 staff + scope 隔离）
  - 平台：webhook 密钥为空 fail-closed（三平台）、轮询分片调度周期改槽宽（19/20 门店不再漏拉）、SyncCursor tenant_id 修复、游标回退 24h
  - AI：R1/R4 护栏标准话术缺失时固定兜底（不再回显原文）、R6 用向量余弦分数（raw_score）判定覆盖、会话历史 JSON 序列化修复
  - 数据：迁移生成脚本补齐全部 32 个二级索引
  - 测试：CI 覆盖率门禁统一 50（阶梯至 60）、guardrails 路径修正、dev 依赖补 fakeredis/pyyaml、迁移空库演练、secrets 插值
- ✅ 修复 P1 高价值 4 项：幂等 Redis 残留时 DB 兜底（防丢消息）、熔断 60s 冷却半开恢复+成功复位、技能 Provider 异常重抛（话术库兜底生效）、日志 event/嵌套结构脱敏
- ✅ 修复 P1 第二批 10 项：
  - 安全：TOTP 失败补 TTL（防永久锁号）、JWT type 校验（refresh 不可当 access/无限续期）、
    权利请求审计与业务同事务、软删顾客重新进线自动恢复（deleted_at 清空）
  - 平台：被动回复 CDATA 分段转义（防 ]]> 注入）、游标「有数据才推进」（spec 04 §4.3）、
    告警阈值评估注册到 worker（每分钟）
  - AI：ops_query 顾客消息线拒绝（经营数据仅店主）、缓存 invalidate 按租户/门店索引清理
    （原清空全平台缓存）、kb_qa Prompt 注入隔离声明（数据非指令）
- ✅ 灰度前债务第一批（评审 P1/P2，docs/review/README.md）：
  - 枚举对齐：platforms/models.py 新增 ORDER_STATUS_TO_DB / MSG_TYPE_TO_DB / CHANNEL_TO_DB /
    DELIVERY_TYPE_TO_DB 映射 + order_status_to_db()，统一模型枚举 → DB CHECK 值单点转换
  - 2FA 绑定闭环：login 未绑定分支 secret 暂存 Redis（10 分钟 TTL）+ challenge（scope=2fa）→
    POST /admin/auth/2fa/bind 校验动态码后加密落库 totp_secret 并置 totp_enabled=True；
    deps 拦截 scope=2fa 令牌访问资源（challenge 不可当 access）；修复 Principal 纯数字 sub 解析（user_id 恒 0）
  - 技能上下文装配：app/agent/context.py assemble() 填充 store_name/order_info（顾客最近在途单
    + 排队数）/order_snapshot/standard_answers（scripts.trigger_keys 命中 price/food_safety），
    全量失败降级不阻断编排
  - 核心链外键（8 条）：orders.customer_id / sessions.customer_id / messages.session_id /
    messages.customer_id / order_items.order_id / agent_replies.message_id / dialog_logs.{session,message}_id
    （SET NULL / CASCADE 按语义），迁移重生成 + 主库重放 + FK 约束核验
- ✅ 灰度前债务第三批（结构级改造）：
  - 非核心表外键扩展（安全子集，共 24 条 FK）：kb_versions/kb_chunks→kb_documents（CASCADE）、
    kb_import_batches.operator_id→users、menu_items.kb_document_id→kb_documents、
    user_store_links.user_id→users（CASCADE）、privacy_requests.customer_id→customers（SET NULL）/
    operator_id→users、order_items.menu_item_id→menu_items、reconciliation_diffs/restock_suggestions/
    briefings.job_run_id→scheduled_job_runs、invoices.subscription_id→subscriptions、
    platform_accounts.key_id→encryption_keys、dialog_logs.intent_id→intents；
    reviews.order_id / reconciliation_diffs.order_id 有意不加（评价/差异可先于本地订单到达，
    悬挂引用是业务语义）
  - audit_logs 月分区：模型主键改 (id, created_at)（分区键必须入主键），
    迁移生成 PARTITION BY RANGE (created_at) + 预建当月+未来 3 个月分区；
    ensure_audit_partitions 任务每月 1 日 00:10 幂等预建（上月兜底+未来 2 月）
  - 密文列 TEXT→BYTEA（8 列）：users.totp_secret_enc/phone_enc、customers.phone_enc、
    stores.phone_enc、tenants.contact_phone_enc、platform_accounts.{app_secret,access_token,refresh_token}_enc；
    crypto 改二进制格式 b"\x01"+nonce+ct，decrypt 兼容历史 "v1:base64" TEXT 密文（旧备份可读）
- ✅ 债务第三批验证：主库/test 库重放迁移（24 FK / 4 分区 / 8 BYTEA 列核验）、
  206 passed、BYTEA 往返 + 旧密文兼容 + 审计落分区 + 订单链 + 分区维护幂等 E2E 全通过
- ✅ 最终 schema 全链路 E2E 复验（web+worker，test 库）：
  消息链（签名回调→幂等→队列→编排→落库，0 孤儿行）、2FA（BYTEA totp_secret 动态码登录 +
  challenge 隔离）、订单链（mock 拉取→orders/items/customers+phone_mac 幂等落库）。
  发现并修复：scheduler.register_job 把 job_kwargs 同时传 wrapper 与 add_job kwargs 的双应用 bug
  （首个带参任务 order_pull 注册即崩溃，worker 起不来）
- ✅ 上线安全检查单落地（docs/security-checklist.md）：14 项自动验证 / 19 项生产人工验收（含放行条件）
- ✅ 灰度前债务第二批（评审 P1/P2）：
  - 规则 DB 热加载（60s TTL，失败/空表沿用内置，DB 故障冷却防打库）：
    护栏 guardrail_rule（check_in/check_out 前置 ensure）、意图 intent_rule（classify 前置
    refresh_rules，_active_rules 切换）、路由 llm_route（gateway.chat 前置 refresh_if_stale）——
    运营后台改规则/路由 60s 内生效，代码与表两套真相源对齐
  - 降级状态机接线（spec 04 §6）：worker 微信回发前检查 degraded → 转 pending_actions 暂存；
    成功/失败计入渠道健康（连续失败触发降级）；新增 channel_health job（探针每分钟驱动
    降级/恢复 + 恢复时游标回推 degraded_since；回放每 5 分钟 FIFO 补发，72h 时效）；
    order_pull/review_sync 轮询结果计入渠道健康统计
  - token_refresh job 补齐（P5 误标已建）：每 6 小时扫描 active 授权，距过期 ≤7 天或已过期
    经适配器 refresh（微信 refresh_access_token / 美团抖音 refresh_token）回写 vault
  - 顾客手机号 HMAC 写入链路：crypto.phone_mac()（HMAC-SHA256 指纹）→ UnifiedOrder.customer_phone_mac
    （明文不出适配器）→ 美团适配器解析时计算 → order_svc.upsert_order 落 customers.phone_mac
    （customer_hash → phone_mac → 新建档三级归一）+ orders/order_items 幂等落库；
    order_pull 注入真实适配器钩子 meituan_order_hook（此前订单从未落库）
- ✅ 全量冒烟 + 护栏回归通过（206 passed）
- ✅ 真实服务端到端冒烟（web+worker 双进程，test 库）：
  - 链路验证：微信合法签名回调 200 → 幂等（重复 MsgId 只入库一次）→ Redis Stream 入队 →
    worker 消费组消费 → 意图识别（mock JSON）→ 编排 84ms → messages/agent_replies/sessions 落库
    （FK 启用状态下 messages→sessions/customer、agent_replies→messages 引用完整，0 孤儿行）
  - 2FA E2E：首次登录返回 bind_totp_required+challenge → 错误动态码 401 → 正确动态码 bound →
    再登录 2fa_required → 动态码登录发放令牌 → challenge 访问 /me 被 401 拦截、access 正常
  - E2E 发现并修复 6 个问题：worker setup_logging 参数名错（进程起不来）、队列消费侧未反序列化
    JSON 字段（content 变 str，消费无限重投）、Redis socket_timeout 小于 BLOCK_MS（长轮询空转）、
    mock 意图场景输出非 JSON（意图识别永远降级）、RAG 版本过滤 SQL 缺 AND（向量检索不可用）、
    AgentReply 落库用平台 msg_id 契约断裂（改用队列 message_id=messages.id）
- ✅ 交付清单与文档同步：openapi.json 重导出（45 路径 / 52 操作，含 /admin/auth/2fa/bind）
- ✅ 订单链路 E2E（mock 适配器，test 库）：meituan_order_hook 拉取种子订单 →
  orders/order_items 幂等落库（重跑不增）→ customers 建档并写入 phone_mac HMAC 指纹
  （与独立计算一致，customer_hash/phone_mac 三级归一）

## P11 提交与自动部署 ✅

- ✅ GitHub 仓库：yigenfeng0707-netizen/restaurant-agent（公开，Actions 免费额度）
- ✅ CI 全绿（lint / unit-test+覆盖率 52% / 护栏 101 用例 / 镜像构建）：
  - 修复 ci.yml YAML 语法（run 未引号标量含冒号）
  - 修复 setuptools flat-layout 歧义（显式 packages=["app"]）+ Dockerfile builder 补拷 app/
  - 修复 pytest-asyncio 版本（0.24 不支持 session 级测试 loop → >=1.0）
  - 修复护栏子集误套全局覆盖率门禁（--no-cov）
  - ruff 全量清零 3421→0（禁用中文标点歧义规则 RUF001/002/003 + 自动/手工修复）
- ✅ 魔搭创空间自动部署（.github/workflows/deploy-modelscope.yml）：
  push main → 复制根 Dockerfile → 增量提交推空间默认分支 master → 魔搭自动构建
  （deploy/Dockerfile.modelscope：单容器自包含 PG17+pgvector+Redis7+web:7860+worker，mock LLM）
- ✅ 空间已创建并部署成功：gsym236998/restaurant-agent（公开、docker 框架、免费 CPU 2v/8G、
  监听 7860），应用「运行中」，根路径返回 `{"app":"restaurant-agent","version":"0.1.0"}`
- ✅ 部署链路三个非显然陷阱（已固化到 workflow/文档）：
  1. git HTTP 认证用户名固定为 `oauth2`（用魔搭用户名会 401）；
  2. 构建源是默认分支 **master**（推 main 不触发构建）；
  3. WAF 拦截大 pack（403 YUNWAF_CLIENT_UNCLASSIFIED）→ CI 用增量提交
     （fetch 远端 master + commit-tree 叠加树），首次部署分批推（每批一个目录）
- ✅ 容器内 PG 为 17（非 15）：entrypoint 动态检测版本；apt 安装 postgresql-<ver>-pgvector
- ✅ 真实 LLM 接入（SCNet 国家超算互联网，Anthropic Messages 协议）：
  - AnthropicCompatProvider（/v1/messages、x-api-key、system 独立、thinking 块过滤、
    SSE text_delta 流式——data 行由空行结束事件）
  - 路由各场景主模型 scnet-max，原厂商（glm/qwen/deepseek/doubao）降 fallback；
    key 未配置自动回退 mock；embedding 仍走 dashscope/mock
  - 本地真实验证 chat+stream 通过；206 单测全绿
  - 魔搭空间：密文变量 RA_SCNET_API_KEY + 明文变量 RA_ENABLE_MOCK_LLM=false，
    重新部署后运行中（启动日志正常）
- ⬜ 生产上线前：按 docs/security-checklist.md 完成剩余 15 项人工验收；
  魔搭空间为演示环境（数据不持久、密钥每次随机）

## P12 上线安全检查单代码侧补齐 ✅

- ✅ Customer 增加 `phone_consent_at` 独立同意列（迁移 202612220100 重生成 + 双库重放）；
  `privacy_svc.record_consent` 分项勾选（隐私政策 / 手机号采集独立时间戳 + consent.record 审计同事务）；
  `POST /privacy/consent` 接口（privacy:handle）；query 摘要含 phone_consent_at；4 例单测
- ✅ 审计账号矩阵：`deploy/db-accounts.sql`（app_rw DML+审计仅 INSERT / audit_rw 只写只读 /
  dba_ddl DDL 分离，含落地后验证 SQL）+ `tests/unit/test_db_accounts.py` 探针角色验证权限语义
- ✅ CVE 基线：CI build job 加 Trivy 镜像扫描（HIGH/CRITICAL 阻断）+ `.github/dependabot.yml`
  （pip + github-actions 每周 PR）
- ✅ 恢复演练实跑：修复 `restore_drill.py` 的 select_from 传字符串 bug（此前从未实跑过）；
  新增 `scripts/seed_drill_data.py` 种子脚本；test 库四项核验全绿
  （行数基线/50 单金额一致/审计链连续/10 条密文解密）
- ✅ 顺带修复 `audit_svc` detail 白名单缺 consent/privacy/request_type/customer_id 键
  （privacy.request 审计此前静默丢键）
- ✅ Trivy CVE 基线落地：修复升级 PyJWT 2.14.0（CVE-2026-102267/102268）与
  cryptography 46.0.7（CVE-2026-26007）；starlette/cryptography 已知 HIGH 依
  `.trivyignore` 基线接受（修复版与 fastapi 0.116 生态不兼容，待上游兼容后升级移除），CI 最终全绿
- ⬜ 生产侧：DBA 落地账号矩阵、首次季度演练在生产备份执行、Registry 镜像 CVE 覆盖

## P13 认证/权限/审计硬化（E1 批次）🚧

- ✅ E1-01 认证会话硬化（迁移 202612270100）：
  - users 新增 `must_change_password` / `token_version`；新表 `auth_refresh_tokens`（jti 主键 +
    轮换/重放/登出撤销）、`user_recovery_codes`（仅存 SHA-256 哈希）
  - access 有效期 120min → 15min、refresh 30d → 7d；access 携带 `tv`，每次请求比对 DB
    `token_version`，登出/改密后旧 access 立即失效（deps.get_current_principal）
  - refresh 轮换：旧 jti 标记 revoked + replaced_by；旧 refresh 重放 → 撤销该账号全部活跃
    refresh 并写 `auth.refresh_replay` 审计
  - 首登强制改密：`must_change_password` → `password_change_required` + scope=pwd_change
    challenge（10 分钟），改密校验长度（默认 ≥12）与原密码不同，成功后递增 token_version
  - 2FA：绑定成功一次性返回 10 个恢复码（服务端只存哈希，用后置 used_at），登录支持
    `totp` 或 `recovery_code`；未绑定账号先改密再绑定
  - 登录限流双维度：账号 5 次 / IP 20 次（900s 窗口，配置项 login_max_fails_per_account /
    login_max_fails_per_ip / login_lock_seconds），超限 429 并写 `auth.login_locked`
  - 种子管理员改为显式 CLI：`python -m app.core.seeds --bootstrap-admin`
    （需 RA_BOOTSTRAP_ADMIN=true + RA_BOOTSTRAP_ADMIN_PASSWORD≥12 位），不再内置 admin123
  - 管理后台登录页适配：首登改密面板、恢复码展示与恢复码登录、退出调用 /auth/logout
- ✅ E1-02 权限域隔离：平台角色权限统一 `platform:*`；tenant_admin 权限收敛为租户域；
  /ops/metrics、/ops/circuits、灰度与熔断复位仅平台角色（写审计）；租户列表按角色裁剪
  （平台看全部、租户仅看自己）；新增 require_platform_perm / require_any_perm /
  ensure_tenant_scope；平台令牌不注入租户上下文
- ✅ E1-04 审计链修复：独立会话写入改为真正提交；`pg_advisory_xact_lock` 串行化链尾；
  created_at 纳入哈希；`verify_chain` 全链重算（断链定位 audit_id）；detail 白名单补 9 键
- ✅ 租户门禁收紧：无上下文的 dirty/delete 直接 TenantScopeError；显式
  `without_tenant_filter()` 供调度/迁移/平台全局查询；调度枚举按租户过滤门店并快照后迭代
- ✅ 用例：新增 tests/unit/test_auth_hardening.py（7 例：首登改密、恢复码单次、refresh 轮换/
  重放、登出即时失效、账号锁定、平台/租户权限域、challenge 不可访问资源）+
  tests/unit/test_audit_chain.py（2 例：独立提交与白名单、篡改检出）；全量 247 passed（覆盖 56%）
- ✅ 顺带修复：privacy 路由前缀重复（`/privacy/privacy/*` → spec 05 §9 的 `/privacy/*`）；
  管理后台 index.html 门店注册行 JS 语法错误（整页脚本此前无法解析）；登录失败补齐等时
  PBKDF2（未知账号也校验 dummy hash，消除账号枚举时序侧信道）
- ✅ 魔搭演示可用性修复：演示空间容器入口改 `--bootstrap-admin` 引导管理员（seeds 不再内置账密）；
  管理后台会话改 httpOnly Cookie（`ra_access`）——魔搭 ms.show WAF 会拦截所有 Bearer 头，
  故前端不再发送 Authorization，鉴权端点同时接受 Cookie / Bearer
- ✅ 线上 E2E（ms.show，浏览器头 + httpOnly Cookie）：首登改密 → 旧口令 401 → 绑定 2FA
  （10 恢复码）→ 2FA 登录 → /me → refresh 轮换 → 旧 refresh 重放撤销 → 登出后 access 立即
  401 → 旧重复前缀 404 / `/privacy/consent` 401 / `/ops/metrics` 401，**15/15 通过**
  - 关键发现：ms.show 网关会拦截客户端 Bearer，并给转发请求注入自己的 Authorization，
    故鉴权改为多候选（Authorization → X-Access-Token → Cookie）逐个验签，只接受合法令牌
  - 注：api-inference 域由网关独占 Authorization，应用 Bearer 被网关截获，仅适合健康检查
- ✅ 迁移双库重放：main + test 均升至 202612270100；openapi 重导出（49 路径 / 56 操作）
- ✅ 2FA 绑定二维码：`POST /admin/auth/2fa/qr`（校验绑定 challenge → 返回 PNG data URI +
  otpauth URI，segno 生成），管理后台绑定面板直接显示二维码供验证器扫码（密钥仍可手动输入）
- ✅ 演示超管：`RA_DEMO_MODE=true` 时 `superadmin` 免改密/免 2FA，登录直接签 `platform_founder`；
  seeds 自动创建（口令 `RA_DEMO_SUPERADMIN_PASSWORD`）；生产启动强校验拒绝 `RA_DEMO_MODE`
- ✅ 平台运营分析：`/admin/analytics/login-behavior`（成功/失败/锁定/改密/2FA、日趋势、24h 分布、
  TOP 账号、失败来源 IP、最近认证事件）与 `/admin/analytics/customer-profile`（规模/同意率/标签/
  频次分桶/渠道构成/高价值 TOP10，手机号 L4 不展示）；管理后台新增「登录行为」「顾客画像」页签
- ✅ 审计跨租户：平台角色查询审计不再按 tenant 过滤（租户角色仍隔离）
- ✅ 门店端原生小程序工程 `miniapp/`（可导入微信开发者工具）：登录/看板/简报/备货/消息 5 页，
  复用 `/api/v1/miniapp/*`，令牌走 `X-Access-Token`（网关占用 Authorization），`urlCheck=false`
- ✅ 门店端订单工作台：`/miniapp/orders`（新单优先 + 待处理角标 + 状态筛选）、
  `/miniapp/orders/{id}/transition`（接单/出餐/完成/退单，状态机校验 + 审计留痕）、
  `/miniapp/menu` + `/menu/{id}/availability`（售罄/恢复）、`/store/status` 查改（营业/打烊）；
  H5 与原生小程序均新增「订单」页，H5 增「菜品」页；租户 staff 与 miniapp scope 追加
  order:read/write、menu:write、store:write 权限
- ✅ 顾客端 C 端 H5 + 服务端 code2session 接入（见「顾客端扫码点餐 / 云打印 / 微信登录」节）
- ⬜ 生产侧：平台角色账号初始化（platform_ops/platform_founder）与首登改密演练

### 门店端 P1：经营下钻 / 评价 / 员工分权 ✅

- ✅ 经营下钻 `/miniapp/insights`（时段/热销 TOP10/渠道/退单/近 N 天趋势，H5「经营」页）
- ✅ 评价工作台 `/miniapp/reviews` + `/reviews/{id}/reply`（差评优先、回复/忽略、待处理角标）
- ✅ 员工分权（店长建号 → 首登强制改密 → 重置/停用）：
  - `/miniapp/staff`（列表，手机号打码）、`POST /miniapp/staff`（一次性初始口令 +
    `must_change_password`）、`/staff/{id}/reset-password`（旧令牌立即失效）、
    `/staff/{id}/status`（停用即踢下线、禁止停用自己）；全部写审计（不含口令明文）
  - 新增权限 `staff:read` / `staff:write` 仅授予 `tenant_admin`；设备码令牌（tenant_miniapp）
    与店员账号均 403，形成「设备演示 / 店员 / 店长」三级权限演示
  - `/miniapp/auth/password-login`（手机号 + 口令，首登须同时提交 `new_password`，否则只返回
    `password_change_required` 不下发令牌）、`/miniapp/auth/change-password`（校验旧口令并换签）；
    令牌按账号实际角色签发（tenant_admin / tenant_staff），响应键用 `phone_masked`
    规避全局脱敏中间件二次打码
- ✅ 敏感操作二次确认：`order.cancel` 必须 `confirm=true`（否则 400）；H5 `window.confirm`、
  原生小程序 `wx.showModal` 双端确认

### 顾客端扫码点餐 / 云打印 / 微信登录 ✅

- ✅ 顾客端 C 端 H5 `static/customer/index.html`（`/customer/?store_id=1&table_no=A08`）：
  公开菜单（仅在售）→ 扫码会话 → 购物车下单（堂食/打包 + 备注）→ 订单状态轮询 → 模拟支付
- ✅ `/api/v1/customer/*`：`/store`、`/menu`（公开）、`/session`（scope=customer 的 2h 会话令牌）、
  `/orders`（服务端按菜单价重算金额，售罄/下架/门店休息拦截）、`/orders/{id}`、`/orders/{id}/pay`
  （演示态，生产 501 待接微信/支付宝预支付与回调）；订单按会话 cid 归属校验，跨桌 404
- ✅ 云打印骨架：`printers`（mock / custom + SN + 回传地址 + L4 密钥密文）与 `print_jobs`
  （小票文本快照、状态、重试次数、最后错误）；`app/service/print_svc.py` 渲染 32 列小票并派发，
  mock 直接置 printed，custom 按厂商回传地址 POST（失败落 last_error 可重打）
- ✅ 门店端接口：`/miniapp/printers`（列表/建号/启停，仅 `printer:write`=店长）、
  `/miniapp/orders/{id}/print`、`/miniapp/print-jobs`（店员 `print:write` 可用）；H5 新增「打印」页签、
  订单卡「打印」按钮；审计 `printer.create/printer.status/print.receipt`
- ✅ 微信小程序登录正式接入：`app/service/wechat_svc.py` 调 code2session（配置
  `RA_WECHAT_MINI_APPID/SECRET`）；按 openid 绑定员工账号签令牌；生产未绑定 403、非生产自动建
  演示店员；未配置凭据时非生产回落设备级令牌（保持演示体验）；`users.wechat_openid` 唯一约束
- ✅ 真实支付对接：`payments`（out_trade_no 全局唯一，回调幂等）；
  `/customer/orders/{id}/payment` 支持 wechat（API v3 JSAPI 下单 + 二次签名）/ alipay（当面付
  precreate 返回 qr_code），未配置凭据时非生产降级 mock、生产报错；
  公开回调 `/pay/wechat/notify`（平台公钥验签 + APIv3 AES-256-GCM 解密）、`/pay/alipay/notify`
  （RSA2 验签，返回纯文本 success）、`/pay/mock/notify`（非生产）；
  支付成功：订单置 paid + 审计 `order.pay` + **自动补打小票**；配置项 `RA_WECHAT_PAY_*` / `RA_ALIPAY_*`
- ⬜ 生产待补：填商户号/证书/APIv3 密钥/公网 notify_url 做真实联调（需商户资质）；
  C 端小程序内 JSAPI 需 openid（接口已支持传入，待小程序登录态串通）；真实云打印厂商 AppKey/SN

### 支付宝小程序顾客端 + 微信收款补齐 ✅

### 支付宝开放平台实操进度（2026-12-30）

- ✅ 小程序「餐饮门店智能体」已创建：AppID `2021007140619094`（个人主体，先跑通，正式餐饮类目需企业/个体户）
- ✅ 接口加签（RSA2 密钥模式）已完成并真实网关联调通过（应用私钥/支付宝公钥存 `.alipay-keys/`，已 gitignore）
- ✅ 服务器域名白名单已加 `gsym236998-restaurant-agent.ms.show`；JSAPI 支付产品已开通
- ✅ 小程序信息已提交审核：名称/简介/描述/类目（工具-效率）/服务区域/LOGO/客服电话，审核约 1 个工作日
- ✅ 配套工程 `alipay-miniapp/`（支付宝 IDE 直接导入）+ `scripts/apply_alipay_env.py` 写入 `.env`
- ⬜ 待办：蚂蚁智能客服工作台需商家资质（个人主体已改为「暂不提供在线客服」，客服电话生效）；
- 🚧 小程序备案（2026-12-31）：已提交并完成工信部短信核验；当前「监管审核中」= 省管局审核中（约 1~20 个工作日）
  完善过程：主体信息复用已备案主体，ID 照片增强后上传（1830×1149），首提被驳回（个人主体不能含经营信息）后整改：改名「云上效率助手」+ 纯工具描述，二提进入审核；
- ✅ 首次备案被驳回（官方电话告知：个人主体备案内容不能含经营性信息）；
  已整改：小程序改名「云上效率助手」+ 服务内容改为纯工具描述 + 前置审批「以上均不提供」，
  重新提交（2026-12-30）；
- ✅ 小程序信息审核通过；隐私政策已创建并提交（基础设置显示「已完善」）；
- ✅ 代码上传：minidev CLI 上传 v1.0.0（工具壳）→ 平台自动质检通过；
- ⚠️ 提交审核被拦：平台备案状态为「监管审核中」（工信部短信核验已过、省管局审核中），
  提示「当前小程序未备案，无法提交审核」；待管局审核通过（平台显示已备案）后再提交审核；
- ⬜ 待办：安全评估（涉及用户信息输出时）；等平台备案状态同步为「已备案」后再提交审核；
  点餐/收款功能需企业主体：升级个体工商户 → 改回餐饮类目重新备案 + 签约商户号

- ✅ 支付宝小程序登录：`POST /api/v1/customer/alipay/session`（`my.getAuthCode` authCode →
  `alipay.system.oauth.token` 换 user_id → 顾客会话带 `alipay_user_id` claim；未配置非生产 mock）
- ✅ 支付宝小程序支付：`RA_ALIPAY_PAY_MODE=mini` 时 `alipay.trade.create`（buyer_id 取自会话）
  返回 `trade_no`，小程序端 `my.tradePay` 拉起；回调仍走 `/pay/alipay/notify`
- ✅ 微信收款补全：`RA_WECHAT_PAY_MODE=native` 接入微信支付 V3 Native 下单，返回 `code_url` +
  `qr_data_uri`（H5 直接展示二维码扫码收款）；JSAPI 保持默认
- ✅ 微信小程序顾客登录：`POST /api/v1/customer/wechat/session`（`wx.login` code → code2session
  → 顾客会话带 `wx_openid` claim），支付时 openid 自动带入，无需前端传
- ✅ 主动查单兜底：`POST /api/v1/customer/orders/{id}/payment/confirm`（alipay.trade.query /
  微信 out-trade-no 查单，SUCCESS 即幂等置 paid；回调不可达时使用）
- ✅ H5 顾客端：支付二维码展示（微信 Native / 支付宝当面付）+「我已支付，刷新状态」按钮
- ✅ 支付宝小程序工程 `alipay-miniapp/`（菜单/购物车/下单/订单状态/支付宝支付，含配置说明）
- ✅ 测试：`tests/unit/test_payment_channels.py` 8 例（登录、trade.create、Native、JSAPI openid、
  查单幂等、签名头、二维码、未配置降级）
- ⬜ 生产待补：支付宝开放平台创建小程序并填 `RA_ALIPAY_APP_ID/RA_ALIPAY_PRIVATE_KEY/`
  `RA_ALIPAY_PUBLIC_KEY/RA_ALIPAY_PAY_MODE=mini/RA_ALIPAY_NOTIFY_URL`，添加服务器域名白名单；
  微信商户号开通 Native 后设 `RA_WECHAT_PAY_MODE=native`


## P14 前后端分离与前端工程化（Web Separation）✅

> SPEC：`docs/spec/07-前后端分离与前端工程化设计.md`。现状：逻辑 API 化已完成（/api/v1 + OpenAPI），
> 但 `admin-web/` 为空目录，三个网页端是零构建单文件 HTML 由 FastAPI 同进程托管（同仓同域同镜像）。
> 目标：管理后台独立 React+Vite+TS 工程 + 独立部署 + 契约驱动 codegen + 跨域鉴权闭环；旧静态页保留一周期可回滚。

### W1 清理与配置化 ✅

- ✅ `admin-web/` 空目录处置：建立正式工程占位（含 README/目录约定），或在 README 标注「待 P14-W2 落地」
- ✅ 小程序后端地址配置化：`miniapp/utils/api.js` 的 `BASE`、`alipay-miniapp/app.js` 的 `baseUrl` 抽为
  环境配置文件（如 `env.js`：dev/staging/prod 三套，默认指向演示空间），改环境不改业务代码
- ✅ 后端 CORS 配置项：`app/main.py` 的 `allow_origins` 改为读 `RA_CORS_ORIGINS`（逗号分隔白名单；
  空=不允许跨域）；`RA_COOKIE_CROSS_SITE`（默认 false → SameSite=Lax；true → None+Secure）；
  `_prod_guards` 增加：生产 `RA_CORS_ORIGINS` 含 `*` 拒绝启动
- ✅ 新增单测：CORS 白名单解析、`*` 拒绝、Cookie 属性随开关变化
- ✅ README/docs 补「当前为同源零构建单页，前后端分离计划见 spec 07」

### W2 管理后台 SPA（模式 A：同域）✅

- ✅ 初始化 `admin-web/`：React 18 + Vite + TypeScript（vite base `/admin/`；dev proxy `/api/v1` →
  `http://localhost:8000`）；eslint + prettier + tsc --noEmit
- ✅ 契约驱动：`openapi-typescript docs/openapi.json -o admin-web/src/api/schema.d.ts`；
  `openapi-fetch` 封装 `client.ts`（`credentials: 'include'`、`X-CSRF-Token`、401 → 登录页、错误 toast）
- ✅ 登录状态机：账号口令 → 首登改密（challenge）→ 2FA 绑定（二维码/密钥，10 个恢复码展示）→
  2FA 登录（TOTP/恢复码）→ 登出；`GET /auth/me`
- ✅ 页面迁移（与旧 `backend/static/admin/index.html` 1:1）：
  - ✅ 租户与门店（列表/创建）
  - ✅ 知识库（导入/文档列表/回滚）
  - ✅ 话术库
  - ✅ 配额面板
  - ✅ 成本报表（日粒度）
  - ✅ 审计日志
  - ✅ 灰度种子门店
  - ✅ 登录行为分析
  - ✅ 顾客画像分析
- ✅ 公共组件：Layout / Table / Pagination / Modal / Message / 加载态 / 空状态
- ✅ 前端测试（vitest + testing-library）：Login 状态机（pwd/2fa/pwd_change）、client 401 跳转、
  表格渲染与分页；至少覆盖核心路径
- ✅ CI 门禁：admin-web lint + typecheck + test + build；openapi 导出与提交契约一致
  （`export_openapi && git diff --exit-code docs/openapi.json`）；首屏 JS gzip ≤ 300KB
- ✅ 部署（模式 A）：FastAPI 挂载 `admin-web/dist` 到 `/admin/`（`RA_ADMIN_STATIC_DIR`）；
  旧静态页移到 `/admin-legacy/` 保留一个发布周期
- ✅ 并行验证：新旧页面功能对照清单逐项打勾；线上冒烟（登录→2FA→租户列表→登出）

### W3 生产分离部署（模式 B：跨域）✅

- ✅ 前端静态托管：独立 Nginx（或对象存储/CDN）`admin.<domain>`，SPA history fallback；
  `dist/assets` 长缓存（immutable），`index.html` no-cache
- ✅ API 域名 `api.<domain>` 反代到 app-web:8000；配置 `RA_CORS_ORIGINS=https://admin.<domain>`、
  `RA_COOKIE_CROSS_SITE=true`、前端 `VITE_API_BASE=https://api.<domain>/api/v1`
- ✅ CSRF 双提交：登录下发 `ra_csrf`（非 httpOnly）；非 GET 且凭 Cookie 鉴权的请求校验
  `X-CSRF-Token`（常量时间比较，失败 403 `CSRF_FAILED`）；`/pay/*`、`/webhook/*` 豁免；
  新增单测（缺 token / 错 token / 正确 token）
- ✅ 安全头：HSTS、X-Content-Type-Options、Referrer-Policy、X-Frame-Options（或 CSP frame-ancestors）、
  CSP（新 SPA 无内联脚本可开严格：`script-src 'self'`；connect-src 含 api 域名）
- ✅ 跨域 E2E：登录→2FA→租户列表→登出；未授权 401；CSRF 缺失 403；CORS 拒绝非白名单 origin
- ✅ 回滚演练：Nginx 切回 `/admin-legacy/`；记录操作步骤
- ✅ 旧静态页下线（一个发布周期后）并清理 `backend/static/admin/index.html` 兼容挂载

### W4 其余网页端评估（可选）✅

- ✅ 门店端 H5（`backend/static/miniapp/index.html`）/ 顾客端 H5（`backend/static/customer/index.html`）
  是否工程化的收益/成本评估结论入档（可先只抽取公共 api client 与样式变量）
- ✅ 若工程化：沿用同一范式（Vite + TS + 同域挂载）分批迁移

### 验收标准（P14 整体）✅

- ✅ 管理后台功能与旧页 1:1（对照 §5 页面↔接口清单逐项通过）
- ✅ 前端 lint/typecheck/test/build 全绿，首屏 gzip ≤ 300KB
- ✅ 模式 A（同域）与模式 B（跨域）均可登录并完成 2FA 流程；CSRF/CORS 负向用例通过
- ✅ 旧前端可一键回滚；回滚演练记录归档
- ✅ 后端 API 无破坏性变更（`/api/v1` 路径与响应不变；openapi diff 仅新增字段/可忽略）

### P14 实施记录（2027-01-01）

- W1：`admin-web/` 建工程；小程序 baseUrl 抽到 `miniapp/utils/env.js`（微信）/`alipay-miniapp/utils/env.js`；后端 `RA_CORS_ORIGINS`/`RA_COOKIE_CROSS_SITE`/`RA_ADMIN_STATIC_DIR` + 生产 `*` 拒绝；新增 `backend/app/core/web_security.py`。
- W2：`admin-web/`（React 18 + Vite + TS + openapi-typescript/openapi-fetch）9 页面 + 登录/改密/2FA/恢复码状态机 + vitest 12 例（Login 状态机 / client 401+CSRF / Table+Pagination）；构建 JS gzip 65.5KB（预算 300KB）；CI 新增 `web-admin` 与 `openapi-contract` 作业；Dockerfile 多阶段构建 dist → `/app/static/admin`；旧页迁至 `/admin-legacy/`。
- W3：CSRF 双提交（`ra_csrf` + `X-CSRF-Token`，Cookie 会话强制，Header 令牌与 pay/webhook 豁免）；安全头 + 新 SPA 严格 CSP；模式 B nginx 样例（`admin-web/nginx.conf` + `admin-web/Dockerfile`）；部署与回滚手册：`docs/web-separation-deploy.md`。
- W4：评估结论入档 `docs/web-h5-evaluation.md`（门店端/顾客端 H5 暂不工程化）。

## P15 AI 原生演进（阶段 1-4）✅

> 目标：从「固定技能路由」升级为「有界自治 Agent」——模型可调工具但不直接写库，
> 长期记忆跨会话保留偏好，评测集与反馈飞轮驱动持续迭代。

### 阶段 1：tool_calls 与提案审批账本 ✅

- ✅ 双协议 tool_calls（OpenAI 兼容 + Anthropic Messages）与有界 ReAct 工具循环 `agent/tool_loop.py`
  （步数/超时/token 预算三闸，超限回退既有技能）
- ✅ 工具注册表 `agent/tools.py`：只读工具 search_knowledge/get_order_status/get_store_info；
  提案型写工具 propose_reservation/propose_refund（角色白名单 + 服务端注入租户/门店）
- ✅ 动作提案账本 `action_proposals`（迁移 202701010100）+ `service/proposal_svc.py`：
  pending → 店长二次确认 → 确定性执行（退款走支付宝）→ 审计；小程序「待确认提案」页

### 阶段 2：经营闭环（备货/简报/差评）✅

- ✅ 备货转采购单：提案类型 purchase_order + forecast_svc 聚合 + `/miniapp/forecast/purchase-order`
- ✅ 简报行动卡：brief 任务生成 action_cards + `/miniapp/brief` 返回（H5/原生小程序展示）
- ✅ 差评回复确认后真实发布到平台（review_svc）

### 阶段 3：工具循环覆盖店主经营问答与投诉 ✅

- ✅ `agent/owner_assistant.py` + `POST /api/v1/miniapp/assistant/chat`：店主侧角色（prompt tool_agent_owner、
  场景 ops_qa），工具 get_daily_brief/get_forecast_suggestions/propose_purchase_order
- ✅ 顾客侧 complaint_handle 纳入 TOOL_LOOP_SKILLS；TOOL_AGENT prompt 补投诉规则
- ✅ H5 门店端「助手」页签 + 原生小程序 `pages/assistant`（简报页入口）
- ✅ 测试 tests/unit/test_owner_assistant.py

### 阶段 4：长期记忆 + 评测集与反馈飞轮 ✅

- ✅ 长期记忆 `agent_memories`（迁移 202701020100）+ `service/memory_svc.py`：
  规则抽取忌口/偏好/过敏/「记住：…」备注（零模型成本）；隐私红线（长数字串/敏感词整条丢弃）；
  同主体去重 + 上限 20 条 + 90 天过期 + 按 id 删除
- ✅ 记忆注入：顾客侧 context.assemble 按 customer_hash 装配；店主侧 owner_assistant 按 owner:{user_id}；
  TOOL_AGENT / TOOL_AGENT_OWNER prompt 增加【长期记忆】块（与工具数据冲突时以工具数据为准）
- ✅ 记忆管理接口：`GET /miniapp/assistant/memories`、`DELETE /miniapp/assistant/memories/{id}`
- ✅ 反馈飞轮 `agent_feedbacks` + `service/feedback_svc.py`：
  `POST /miniapp/assistant/feedback`（赞/踩 + 原因 + 意图/技能快照）、
  `GET /miniapp/assistant/feedback/summary`（整体/技能/意图满意度 + 点踩难例回流评测集）；
  H5 与原生小程序助手回复增加 👍/👎
- ✅ 评测集 `backend/evals/cases.yaml`（26 条：意图 13 / 路由 9 / 工具白名单 2 / Prompt 契约 2）+
  离线跑分 `scripts/run_eval.py`（不调真实模型、CI 可跑，分数线 0.95），已接入 CI unit-test 作业
- ✅ 测试 tests/unit/test_memory_eval_feedback.py（9 例）；全量 pytest + 护栏回归 + ruff + 评测 26/26 全绿
- ✅ admin-web 管理后台接入：新增「助手反馈」页（满意度 KPI + 技能/意图拆分 + 点踩难例 +
  **难例导出 YAML 草稿**）与「长期记忆」页（按门店/作用域/主体筛选 + **手动新增/编辑** + 确认删除并写审计）；
  后端 `/api/v1/admin/assistant/*`（tenant:read 查询 / tenant:write 写操作，租户隔离）；前端 6 例测试
- ✅ 反馈飞轮：难例导出为待归因 YAML（人工补齐 expected_* 后并入 evals/cases.yaml）；记忆读取按置信度优先排序
- ✅ 真实模型抽样评测（2027-01-02）：
  - `backend/evals/live_cases.yaml` 16 条（reply 5 / tool_choice 8 / policy 3），覆盖知识库有据/无据不编、
    食品安全、注入隔离、顾客与店主工具选择、不越权承诺与不泄漏提示词；
  - `backend/scripts/run_live_eval.py`：走生产 Prompt + 生产工具 schema + LLM 网关（no_cache），
    支持 `--sample/--seed` 确定性抽样、`--dry-run`、JSON 报告；无真实 Key 或 Mock 模式自动跳过（退出码 0）；
  - `.github/workflows/live-eval.yml`：每周一 + 手动触发，Secrets `RA_SCNET_API_KEY/BASE_URL/MODEL`，
    报告上传 artifact 并写入 Step Summary，低于 0.85 标红；
  - 单测 `tests/unit/test_live_eval.py`（7 例：数据集校验/三类 rubric/抽样确定性/多步桩工具循环/异常隔离/跳过与 dry-run）
- ✅ 真实模型评测驱动修复（2027-01-02，GLM-5.3-Flash-Event）：
  - 推理模型 thinking 耗尽 max_tokens → 空回复/半截 `<tool_call>` 残文：`tool_loop` 单步预算 300→1000，
    LLM 网关在 `finish_reason=max_tokens` 且空回复或 `<tool_call>` 残文时加倍预算重试一次（上限 1200，usage 合并计量），
    单测 `test_llm_gateway.py` 新增 2 例；工具类用例改为多步 ReAct 桩工具循环（贴近生产 tool_loop）
  - LIVE-TOOL-003 幻觉守卫（2027-01-02）：`tool_loop` 在模型无工具调用且 `proposal_ids` 为空时，
    检测“已提交/已生成/已退款/已记录”等写操作声明（退款/预订/预约/采购单）→ 视为口头幻觉回落确定性技能
    （不把无提案支撑的承诺发给顾客）；已调用提案工具生成 proposal_ids 后同款话术正常放行；
    单测 4 例（顾客退款/店主采购单回落、有提案放行、正常咨询不误伤）
  - 同步提高技能单步预算（kb_qa/complaint/reservation/brief 256~400 → 600），降低推理模型思考耗尽导致空回复概率
- ✅ 监控告警闭环（2027-01-02）：
  - `app/service/alert_svc.py`：复用 `alerts` 表（tenant_id=0 为平台级运维/质量告警），
    告警落库/重复触发计数/确认（open→ack）/恢复（→resolved）/列表计数；跨租户确认保护；
  - `app/monitoring/alerts.py`：`emit_alert` 统一先落库再去重推企微（队列死信/调度失败/配额成本/监控评估均接入）；
    `evaluate_and_alert` 增加**恢复闭环**（指标不再命中 → 自动 resolved + 恢复通知），
    新增业务/质量指标检查：助手满意度（近 7 天 <70% 且 ≥5 条）、护栏拦截率（近 24h >20% 且 ≥20 条）、
    会话队列积压（>100 条），阈值可在 config 调整；
  - 管理后台 `/api/v1/admin/alerts`：列表（状态筛选+计数）、确认（写审计 alert.ack）、
    立即评估（写审计 alert.evaluate）；admin-web 新增「监控告警」页；前端 3 例测试、后端 4 例测试
- ✅ OpenAPI 重导出（96 路径 / 108 操作）+ admin-web/src/api/schema.d.ts 契约类型同步

### 阶段 5：告警配置化与运营增强（2027-01-02）✅

- ✅ 告警配置持久化 `alert_settings`（迁移 202701020200）：阈值覆盖（满意度样本/阈值、护栏拦截样本/阈值、队列积压阈值）、
  通知渠道开关（企业微信机器人 / 通用 Webhook）；`GET/PUT /api/v1/admin/alerts/settings`（写审计 `alert.settings_update`）
- ✅ 通知渠道扩展：`RA_ALERT_WEBHOOK_URL` 通用 Webhook（POST JSON）、`RA_WECOM_MENTION_MOBILES` 企业微信 @负责人
  （text 消息 `mentioned_mobile_list`）；告警评估业务检查读取 DB 阈值覆盖，未配置时回落环境变量默认值
- ✅ 静默/维护窗口：`POST/DELETE /api/v1/admin/alerts/mute`（按分钟或截止时间，写审计 `alert.mute`/`alert.unmute`）；
  静默期内告警仍落库计数但不推送渠道通知，恢复通知同样静默
- ✅ 告警趋势与分页：`GET /api/v1/admin/alerts/stats?days=14`（每日新增/恢复 + 按类型汇总），
  列表支持 `alert_type` 筛选与 `offset` 分页；admin-web「监控告警」页新增配置表单、静默窗口、趋势柱图、分页与 CSV 导出
- ✅ 管理后台体验：`GET /api/v1/admin/stores` 当前租户门店列表 + `StoreSelect` 门店下拉（无数据回落手动输入）；
  助手反馈点踩难例 / 告警列表 / 差评列表前端 CSV 导出（Blob + BOM）
- ✅ 发布流程健壮性：`deploy/Dockerfile` 增加 pip 超时/重试（`PIP_DEFAULT_TIMEOUT=60`、`PIP_RETRIES=5`）与 npm
  超时/重试参数；`deploy-ecs.sh` 单次构建超时（`BUILD_TIMEOUT_SEC=900`）且主镜像源失败/超时自动切换备用源
  （清华 PyPI + npmjs）重试，构建失败不切换线上容器；`release.sh` 标注为本地/预发灰度演练并支持 `RELEASE_SKIP_WINDOW=1`
- ✅ Prompt 层加固：`TOOL_AGENT` / `TOOL_AGENT_OWNER` 明确「未实际调用工具并拿到成功结果（或未生成提案）前，
  不得声称已提交/已完成/已退款/已预订/已改价/已发券等」；评测集 PROMPT 契约同步校验
- ✅ 业务延伸：提案类型扩展 `discount`（顾客投诉申请优惠/补偿 → 店长确认 → 确定性生成优惠券码 `DISC-{store}-{id}`，
  金额不得超过订单实付；小程序提案页支持展示与结果文案；幻觉守卫补充优惠/补偿声明模式）；
  差评回复效果统计 `GET /api/v1/admin/reviews/insights`（回复率/差评回复率/平台拆分/每日趋势/平均回复时长/最近差评）+
  admin-web 新增「评价回复」页（门店筛选、趋势、CSV 导出）
- ✅ 测试与契约：后端 378 例通过、前端 27 例通过、评测 26/26；OpenAPI 重导出（101 路径 / 115 操作）
