# 门店端 / 顾客端 H5 工程化评估（P14-W4）

> 评估对象：`backend/static/miniapp/index.html`（661 行）、`backend/static/customer/index.html`（365 行）
> 结论：**暂不工程化**，保持零构建单页；先共享约定与样式变量，待下一发布周期再评估。

## 评估结论

| 维度 | 门店端 H5（/miniapp/） | 顾客端 H5（/customer/） |
|---|---|---|
| 规模 | 661 行单文件，10+ 页面区块 | 365 行单文件，点餐/购物车/支付/订单 |
| 依赖 | 无外部依赖，纯 fetch | 同左 |
| 鉴权方式 | `X-Access-Token`（sessionStorage） | `X-Access-Token`（storage） |
| 变更频率 | 低（业务稳定，主要在 bugfix） | 低 |
| 工程化收益 | 中（代码复用、类型校验） | 中（同上） |
| 工程化成本 | 重新搭建构建链 + 迁移 + 双端回归测试约 2–3 天 | 同左 |
| 风险 | 页面处于真实顾客/店员路径，回归风险大于收益 | 同上（支付链路敏感） |

**决策**：P14 阶段只把「管理后台」工程化（内部工具、迭代快、权限复杂，收益最大）。
门店端 / 顾客端 H5 保留零构建单页，避免一次大范围改造带来支付与点餐链路回归风险。

## 已做的低成本改善（不引入构建链）

1. **CSRF 兼容**：两端 H5 走 `X-Access-Token` 请求头（免 CSRF），不受 `ra_csrf` 双提交影响；
   Cookie 会话（管理后台）才需 `X-CSRF-Token`。
2. **统一安全头**：FastAPI 已对全部响应下发 `X-Content-Type-Options` / `Referrer-Policy` /
   `X-Frame-Options`；`/admin/` 新 SPA 另加严格 CSP，H5 页面暂不加（含内联脚本/样式）。
3. **共享约定**：`/api/v1` JSON 契约以 `docs/openapi.json` 为准；H5 期望字段变更走同一契约导出。

## 后续触发条件（满足任一再工程化）

- 门店端 / 顾客端需要新增 ≥3 个页面或复杂表单状态；
- 需要复用管理后台的组件/类型/校验逻辑；
- 小程序端（微信/支付宝）已统一到同一套 API 契约，且需要 Web 端对齐；
- 性能或缓存策略需要构建期资源指纹（content hash）。

届时按 spec 07 同一范式：Vite + TS + 同域挂载（`/miniapp/`、`/customer/`），
先抽 `api client`（credentials/CSRF/错误处理）与样式变量，分批迁移。
