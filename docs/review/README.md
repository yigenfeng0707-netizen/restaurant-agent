# P10 专家评审记录（2026-12-23）

六路并行评审（架构/数据/AI/平台/安全/测试），原始报告见各文件。
修复状态见 TODO.md P10 节。

## P0 问题汇总（去重后 12 项）

| # | 来源 | 问题 | 位置 |
|---|---|---|---|
| A1 | 架构 | 异步主链路断裂：worker 从不消费队列、编排结果无回发 | tasks/worker.py |
| A2 | 架构+安全 | miniapp 登录任意 code 签发 tenant_admin JWT，无 env 守卫 | api/routers/miniapp.py |
| A3 | 架构 | 生产配置无强校验（jwt_secret 默认值/mock_llm 默认 true/平台密钥空） | config.py |
| A4 | 平台 | 三个 webhook 密钥为空时验签 fail-open | webhook/*.py |
| A5 | 平台 | 轮询分片调度周期错误：19/20 门店永不轮询 | worker.py/scheduler.py |
| A6 | 平台+数据 | SyncCursor(tenant_id=None) 违反 NOT NULL，轮询首轮即崩 | order_pull.py/review_sync.py |
| A7 | AI | R1 食安护栏命中后回显顾客原话 | guardrail/__init__.py |
| A8 | AI | R4 价格承诺拦而放行（std 缺失时原文外发） | guardrail/__init__.py |
| A9 | AI | R6 分数口径错误（RRF 分数 vs 0.55 阈值不可比），rag_top_score 恒 0 | rag/index.py + guardrail |
| A10 | AI+架构 | 会话历史 rpush dict 抛 DataError 被吞，多轮对话永远为空 | agent/state.py |
| D1 | 数据 | 迁移生成脚本丢弃全部二级索引（32 个 Index 未入迁移） | scripts/gen_initial_migration.py |
| T1 | 测试 | CI 三处硬伤：覆盖率门禁冲突/guardrails 路径错/dev 依赖缺 fakeredis+pyyaml | ci.yml/pyproject.toml |

## P1 重点（摘要）

- 幂等先 SETNX 后干活：处理失败消息永久丢失（at-most-once）→ DB 先 processing 后 done
- worker 未注入 gateway 计量；限流/轮次配额未接线；加油包购买不生效；导出 TOTP 未校验
- 熔断无自动恢复；技能吞 Provider 异常致话术库兜底失效；R5 夜间护栏前置条件恒不满足
- 回滚后 kb_chunks 不重建 → 检索清零；缓存 invalidate 全局清空；ops_query 无店主校验
- 租户过滤无上下文时静默放行（spec 要求抛错）；全库无外键；代码枚举与 DB CHECK 两套真相源
- JWT type 不校验/refresh 无旋转；TOTP 失败可永久锁号；2FA 绑定流程不闭环
- 审计链并发分叉 + verify_chain 空壳；审计与业务不同事务；软删不生效（无查询过滤）
- 日志 event 文本不脱敏；customer_hash 盐复用 jwt_secret；phone_mac 无写入方
- CI: DEV_DATA_KEY_B64 插值错误；mypy 非阻断；无 alembic 空库演练
