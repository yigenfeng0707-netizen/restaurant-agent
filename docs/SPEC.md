# 餐饮小门店智能体 —— 统一开发 SPEC（汇总版）

> 本文件是六个领域设计 spec 的汇总与权威裁决版本。六个 spec 位于 `docs/spec/`：
> - [01-架构设计.md](spec/01-架构设计.md)：模块划分、API 清单、模块间契约、进程拓扑
> - [02-数据模型设计.md](spec/02-数据模型设计.md)：30 张表字段级定义、pgvector、Redis 键空间、迁移规范
> - [03-AI模块设计.md](spec/03-AI模块设计.md)：LLM 网关、意图识别、技能路由、六条护栏、RAG、备货预测
> - [04-平台接入设计.md](spec/04-平台接入设计.md)：统一消息/订单模型、回调主流程、轮询、凭证生命周期、降级
> - [05-安全合规设计.md](spec/05-安全合规设计.md)：L1-L4 分级、加密、脱敏、审计、RBAC、导出审批
> - [06-测试运维设计.md](spec/06-测试运维设计.md)：测试架构、冒烟 20 项、护栏 100 条、CI/CD、监控告警、灰度
> - [07-前后端分离与前端工程化设计.md](spec/07-前后端分离与前端工程化设计.md)：管理后台 React+Vite+TS 独立工程、同域/跨域双部署模式、CORS/Cookie/CSRF 契约、契约驱动 codegen、分阶段计划
>
> 源需求：《餐饮小门店智能体_生产级开发方案_V2.0.docx》（工作区根目录）。凡本文件与领域 spec 冲突，以本文件为准。
>
> 前端形态（2027-01-01，P14）：管理后台为独立 React+Vite+TS SPA（`admin-web/`，构建产物经 Docker 多阶段 / nginx 托管，
> 默认同域 `/admin/`，旧单页在 `/admin-legacy/` 保留一个发布周期）；门店端 H5 `/miniapp/` 与顾客端 H5 `/customer/` 仍为零构建单页。
> 详见 spec 07、`docs/web-separation-deploy.md`、`docs/web-h5-evaluation.md`。

---

## 1. 总体约束（来自方案 V2.0，不可妥协）

| # | 约束 | 出处 |
|---|---|---|
| C1 | 多租户：全部业务表带 `tenant_id` 且强制行级过滤；向量按租户过滤检索；凭证加密隔离；配额按租户（商户）计数 | 方案 3.3 |
| C2 | 模型成本预算制：所有大模型调用经统一网关；按租户计量、按版本限额（8w/25w/60w token/店/月）、超额先降级后限流；每月 1 日重置 | 方案 5.1/9.2 |
| C3 | 六条护栏上线前必须全部生效且可配置化；不确定即转人工 | 方案 5.2 |
| C4 | 消息全链路异步化：webhook 只做验签+写消息表+投队列，5 秒内 ACK | 方案 3.2 / spec 01 |
| C5 | 单店单日 500 轮上限；同一顾客 10 分钟 30 轮限流；咨询 2 QPS/租户、数据查询 1 QPS；全局并发池 32；单租户错误率 >30% 熔断 10 分钟 | 方案 9.2/9.4 |
| C6 | 数据分级 L1-L4：L4（手机号/凭证）AES-256-GCM 加密、接口默认不明文、日志禁留；操作审计保留 180 天；备份 RPO≤24h（关键表 1h）、RTO≤4h | 方案 6.1/6.2 |
| C7 | 官方接口与合规优先：不爬取、不刷单、不诱导好评；回调优先+轮询兜底（美团订单 5 分钟、评价 30 分钟）；平台故障切仅记录模式+恢复后补同步 | 方案 2.2/5.4 |
| C8 | 发布窗口周二/周四上午；灰度 10% 种子店观察 24h；DB 变更前向兼容；镜像级回滚 | 方案 7.2 |
| C9 | 监控：接口错误率 5min>1% 告警；消息 P95 3s（10min>5s 告警）；任务成功率≥99.5%；同步延迟>30min 告警；token 80% 预警 100% 限流；拨测每分钟连 3 次失败告警 | 方案 7.3 |
| C10 | 单店适配≤10 分钟（知识库模板化导入载体）；护栏测试集≥100 条变更后全量回归；核心域单测覆盖≥60% | 方案 2.1/10.1 |

## 2. 权威技术约定（裁决各 spec 分歧）

1. **ID 类型**：业务主键一律 `BIGINT GENERATED ALWAYS AS IDENTITY`；`tenant_id`/`store_id` 为 int（spec 04 提出 UUID，裁决为 int，与 spec 01/02 一致）。平台单号另设自然唯一键。
2. **包结构**：以 spec 01 §2 为准（`core/`、`db/`、`models/`、`schemas/`、`service/`、`api/routers/{webhook,admin,miniapp,ops}`、`agent/{skills,guardrail}`、`llm/gateway/{providers}`、`rag/`、`platforms/{adapters}`、`tasks/{jobs}`、`monitoring/`）。
3. **环境变量前缀**：`RA_`（pydantic-settings，env_file=.env）。密钥一律环境注入，禁止入库入仓。
4. **模块依赖方向**：core → db/models → service → api/agent；agent 可调 service/rag/llm；platforms 只产/消统一模型；tasks 只编排不写业务逻辑；llm/gateway 不依赖 agent。
5. **统一消息/订单模型**：以 `app/platforms/models.py` 实现为准（整合 spec 04 字段 + int ID）。
6. **向量维度**：1024（spec 02 §5.1 裁决），HNSW 全局索引 + 租户过滤，混合检索用 RRF(k=60)。
7. **护栏执行顺序**：R1 食品安全 → R2 医疗功效 → R3 平台规则 → R4 价格承诺 → R5 夜间纠纷 → R6 低置信兜底（命中即短路）。
8. **错误码段**：1xxxx 鉴权、2xxxx 参数、3xxxx 配额、4xxxx 护栏、5xxxx 平台、9xxxx 系统。
9. **API 前缀**：`/api/v1`；分页响应 `{items,total,page,page_size}`；错误体 `{code,message,details}`。
10. **日志**：structlog JSON；L3/L4 字段强制过滤（`core/logging`）；日志不存 L4。

## 3. 数据库与模型（30 张表）

按 spec 02 §3 全部实现：tenants、stores、users、user_store_links、platform_accounts、encryption_keys、customers、sessions、messages、dialog_logs、intents、agent_replies、orders、order_items、reviews、kb_documents、kb_chunks、kb_versions、kb_import_batches、scripts、menu_items、quota_usage、quota_usage_daily、rate_limit_counters、audit_logs（分区）、idempotency_keys、scheduled_job_runs、alerts、daily_metrics、briefings、restock_suggestions、reconciliation_diffs、subscriptions、invoices。

关键点：
- `tenant_id` 双拦截：ORM `do_orm_execute` 事件 + `before_flush` 写入校验（`db/tenant.py`，spec 02 §4.1）；跨租户操作须显式 `skip_tenant_filter` 且写审计。
- 加密字段：`phone_enc`（BYTEA）+ `phone_mac`（HMAC-SHA256）；平台凭证 `*_enc` + `key_id`。
- 幂等：`messages UNIQUE(platform, platform_message_id)`、`idempotency_keys UNIQUE(idem_key)` + Redis 快速层。
- Redis 键空间统一 `ra:{space}:{tenant_id}:{...}`，所有键显式 TTL。

## 4. 大模型网关（成本单一控制点）

- 场景路由表（内置默认值，运营可改）：`customer_chat` glm-4.5-flash→[qwen-flash,doubao-lite]；`review_reply` qwen-flash→[glm-4.5-flash]；`daily_brief` qwen-plus→[deepseek-chat,qwen-flash]；`ops_qa` deepseek-chat→[qwen-plus]；`intent_classify` qwen-flash→[glm-4.5-flash]；`embedding` text-embedding-v3；`marketing_copy` qwen-flash（低优先级）。
- 降级：provider 熔断状态机（CLOSED→OPEN→HALF_OPEN）+ 配额联动（80% 预警、90% 切低价、100% 非核心拒绝）；全链路不可用抛 `AllProvidersDownError` 由编排回退话术库直答。
- 缓存：`sha256(scene:tenant:store:prompt:kbv{version})`，仅 temperature=0 缓存；命中按原价 15% 计成本。
- 计量：`llm_usage_log`（附于 quota_usage_daily 聚合，spec 02 表结构 + spec 03 字段）+ 日粒度成本报表 + 日环比 3 倍告警冻结非核心场景。

## 5. 编排与护栏

- 两级结构：意图识别（规则优先 + 轻量模型 `intent_classify` 兜底，置信度阈值 0.70/0.40）→ 技能路由（kb_qa/order_query/urge_order/reservation/complaint/brief_query/stock_query/escalate_human）。
- 六条护栏按 spec 03 §4.2 实现检测器，配置化（`guardrail_rule` 表，CI 校验 6 条全部 enabled）；命中写 `guardrail_audit`。
- 兜底链路：技能内降级（模板拼装）→ 话术库直答（无模型，`status=fallback_script` 记计量）；投诉/食安类同步推送店主。

## 6. RAG（单店适配 10 分钟的载体）

- 四类文档（menu_price/script/faq/policy）差异处理；模板化导入（Excel/JSON 三 sheet 模板）；切分入库（script 按条≤300 字、faq 问答合一、policy 256 token 重叠 64）。
- 检索：HNSW 向量 + GIN 全文 + RRF 融合 + 结构化菜名精确匹配；强制租户过滤；分数 <0.55 触发 R6。
- 版本化：`kb_versions` 不可变快照；回滚=复制旧版本生成新版本（数据不可变）；向量按版本区分，缓存 key 含版本号。

## 7. 平台接入

- 统一消息/订单模型（`platforms/models.py`）；适配器四件套：验签/解析/下发/健康探针。
- 回调主流程：验签→双层幂等（Redis SETNX + DB 唯一索引）→解析→落库→入会话队列→5 秒 ACK（策略 A/B/C，见 spec 04 §3）。
- 轮询：门店哈希分片错峰（5 分钟周期/20 槽）；游标存 `sync_cursors` 等价（并入 scheduled_job_runs/平台账号 last_sync_at 语义，裁决：新增 `sync_cursors` 行为并入 spec 02 表清单的运维域，复用 idempotency 同样的幂等约定）；失败指数退避 15s/60s/180s。
- 凭证：加密存取（`CredentialVault`）+ 每日 03:00 刷新任务 + 失效前 7 天预警（写 alerts）+ 授权状态机（pending/active/expiring_soon/invalid/revoked）。
- 降级：健康探针/错误率（连续 2 次失败或错误率>50% 触发，连续 3 次成功且<10% 恢复）+ 仅记录模式 `pending_actions` + 恢复后补同步回放。
- dev 环境 Mock 适配器全链路联调。

## 8. 定时任务（Asia/Shanghai）

| 任务 | 时间 | 写入 |
|---|---|---|
| daily_brief 每日经营简报 | 06:30 | briefings ← daily_metrics |
| next_day_forecast 次日备货建议 | 15:00 | restock_suggestions |
| reconcile 多平台对账 | 09:00 | reconciliation_diffs |
| expiry_reminder 效期与证照提醒 | 08:00 | alerts |
| review_sync 差评增量同步 | 每 30 分钟 | reviews + alerts |
| order_pull 美团订单轮询 | 每 5 分钟（分片） | orders |
| quota_reset 配额重置 | 每月 1 日 00:05 | quota_usage 新月度行 |
| monthly_ledger 月度台账 | 每月 1 日 | daily_metrics 月汇总 |
| token_refresh 凭证巡检 | 03:00 | platform_accounts + alerts |
| metrics_daily 指标聚合 | 01:00 | daily_metrics |

备货预测：移动平均（近 4 个同星期）× 节假日系数 × 天气修正，输出 [p10,p90] 区间；开业不足 4 周品类级低置信；连续 2 周命中率<60% 自动回退人工模式。

## 9. 安全合规（CI 强制门禁）

- 所有模型字段带 `DataLevel` 标注（`test_all_fields_classified`）；L4 字段强制加密（`crypto_key_id` 随行）。
- 响应序列化层默认脱敏；明文接口须 `plaintext_pii` + 权限 + 审计三重。
- 日志过滤中间件挂 root logger（`test_logs_never_contain_pii`）；审计表只增不改、链式哈希、180 天分区。
- RBAC：platform_founder/ops/cs、tenant_admin/staff；敏感操作 TOTP；JWT（access 2h + refresh 30d，jti 校验）。
- 导出审批流：申请→审批→脱敏+水印+一次性链接 24h；L4 明文导出硬阻断。
- 备份：每日全量 00:30 + 每小时增量/WAL；季度恢复演练（RTO≤4h、RPO 验证、链式哈希校验）。

## 10. 测试与发布

- 核心（计费/配额/护栏/租户隔离）单测覆盖 ≥60%；`pytest --cov-fail-under=60`。
- 冒烟 20 项（S01-S20，spec 06 §2）；护栏 100 条 YAML（`tests/guardrail_cases/`），变更后全量回归，准确率<98% 阻断。
- CI：lint(ruff) → unit(60% 门禁) → guardrail 全量 → build → staging 冒烟 → 人工确认 → 灰度 10%→24h→全量 → 回滚脚本。
- 告警：企业微信机器人 + 去重/恢复通知（`monitoring/alerts.py`）；拨测每分钟。

## 11. 验收标准（对齐方案 14.1）

- M2 MVP：消息响应 P95≤5s；简报/备货任务连续 14 天零失败；护栏敏感用例零漏放。
- M4 生产化：可用率≥99%；计费配额生效（超额降级可见）；单店适配≤10 分钟。
- M6 平台接入：平台消息 P95≤3s；同步延迟≤10 分钟；护栏抽查 200 条拦截率 100%。
- M9 规模化：300 店水位压测通过；月度成本不超预算。

## 12. AI 原生演进（2027-01，P15，详见 docs/TODO.md）

在既有「意图 → 技能 → 护栏」主链路之上叠加四层能力：

- **有界自治工具循环**：`agent/tool_loop.py` 以 tool_calls 调用角色白名单工具（步数/超时/token 三闸）；
  写操作只落 `action_proposals`（pending），店长二次确认后由 `proposal_svc` 确定性执行并写审计。
- **店主经营助手**：`agent/owner_assistant.py`（`POST /api/v1/miniapp/assistant/chat`）覆盖简报/备货/采购单提案，
  顾客侧投诉技能 `complaint_handle` 同走工具循环。
- **长期记忆**：`agent_memories` 跨会话保留顾客忌口/偏好与店主备注（规则抽取、隐私过滤、同主体上限 20 条、
  90 天过期、可按 id 删除），经 Prompt 的【长期记忆】块注入工具循环。
- **评测与反馈飞轮**：`backend/evals/cases.yaml` + `scripts/run_eval.py` 离线评测基线（CI 门禁 0.95）；
  `backend/evals/live_cases.yaml` + `scripts/run_live_eval.py` 真实模型抽样评测（生产 Prompt/工具 schema/网关，
  确定性 rubric 打回复质量、工具选择与安全策略，周度/手动工作流 `live-eval.yml`，无 Key 自动跳过）；
  工具循环带**幻觉守卫**：模型口头声称已提交退款/预订/采购单但未生成提案（`proposal_ids` 为空）时回落确定性技能，
  网关在推理模型 `max_tokens` 截断为空/残文时加倍预算重试一次；
  `agent_feedbacks` 收集赞踩，`/miniapp/assistant/feedback/summary` 输出满意度与点踩难例回流评测集；
  **监控告警闭环**：`alert_svc` 将平台运维/质量告警落 `alerts` 表（重复触发计数、确认、恢复），
  周期评估在指标恢复时自动关闭并推送恢复通知；业务指标含助手满意度、护栏拦截率、队列积压；
  admin-web「监控告警」页支持列表/确认/立即评估（`/api/v1/admin/alerts/*`）。
  管理后台 admin-web 提供「助手反馈」与「长期记忆」页面（`/api/v1/admin/assistant/*`，租户隔离 + 写操作审计）：
  难例可导出为待归因 YAML 草稿（人工补齐 `expected_*` 后回流评测集），记忆支持手动新增/编辑/删除。
- **告警配置化与运营增强（阶段 5）**：`alert_settings` 持久化阈值覆盖与通知渠道开关；飞书机器人
  （`RA_FEISHU_WEBHOOK_URL`，可选加签 `RA_FEISHU_WEBHOOK_SECRET`）、通用 Webhook
  （`RA_ALERT_WEBHOOK_URL`）与企业微信 @负责人（`RA_WECOM_MENTION_MOBILES`）渠道；静默/维护窗口
  （期内落库计数不推送，`/api/v1/admin/alerts/mute`）；告警趋势统计（`/api/v1/admin/alerts/stats`）、
  列表类型筛选/分页、admin-web 配置表单/静默/趋势/CSV 导出；`/api/v1/admin/stores` 门店下拉选择。
- **业务延伸（阶段 5）**：提案类型扩展 `discount`（优惠/补偿申请 → 店长确认 → 确定性优惠券码，金额不超订单实付）；
  差评回复效果统计 `/api/v1/admin/reviews/insights`（回复率/平台拆分/每日趋势/平均回复时长/最近差评）+
  admin-web「评价回复」页；Prompt 增加“未实际调用工具/未生成提案前不得声称已执行动作”规则并纳入评测契约。
- **发布流程健壮性（阶段 5）**：Docker 构建 pip/npm 超时与重试参数；ECS 发布单次构建超时并支持主/备镜像源
  自动切换（阿里云/清华 PyPI、npmmirror/npmjs），构建失败保留线上旧容器。
