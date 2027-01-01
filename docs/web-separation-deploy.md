# 前后端分离部署与回滚手册（P14 / spec 07）

> 覆盖模式 A（同域路径，默认）与模式 B（跨域分离），以及回滚演练记录。

## 0. 变量速查

| 变量 | 默认 | 说明 |
|---|---|---|
| `RA_CORS_ORIGINS` | 空 | 逗号分隔跨域白名单；空 = 不跨域（生产默认）；生产含 `*` 拒绝启动 |
| `RA_COOKIE_CROSS_SITE` | `false` | true → 会话/CSRF Cookie 用 `SameSite=None; Secure`（模式 B） |
| `RA_ADMIN_STATIC_DIR` | `static/admin` | 管理后台 SPA dist 目录；缺省/不存在自动回落 `static/admin-legacy` 旧页 |
| `VITE_API_BASE`（构建期） | 空 | 空 = 同源（浏览器用 `window.location.origin`）；模式 B 填 `https://api.<domain>`（不带 `/api/v1`） |
| `VITE_BASE`（构建期） | `/admin/` | 模式 A `/admin/`；模式 B 独立域名填 `/` |

Cookie 行为：登录/刷新成功下发 `ra_access`（httpOnly）与 `ra_csrf`（非 httpOnly，CSRF 双提交）；
非安全方法 + Cookie 会话的请求必须带 `X-CSRF-Token: <ra_csrf>`，缺失/不匹配返回 403 `CSRF_FAILED`；
`Authorization` / `X-Access-Token` 令牌请求免 CSRF；`/api/v1/pay/*`、`/api/v1/webhook/*` 豁免。

## 1. 模式 A：同域路径（默认，推荐）

```bash
# 1) 构建 SPA（也可由 deploy/Dockerfile 的多阶段构建自动完成）
cd admin-web && npm ci && npm run build     # 产物 admin-web/dist（base=/admin/）

# 2) 起后端（镜像已内置 dist → /app/static/admin；旧页 /admin-legacy/）
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.override.prod.yml up -d

# 3) 验证
curl -s https://<域名>/admin/ | grep -o "<title>[^<]*</title>"      # 餐饮小门店智能体 — 管理后台
curl -s https://<域名>/admin-legacy/ | grep -o "<title>[^<]*</title>" # 旧页仍可用（回滚路径）
curl -s https://<域名>/api/v1/ops/health                              # {"status":"ok"}
```

浏览器验证：登录 → 2FA → 租户列表 → 登出；DevTools 检查响应头含
`Content-Security-Policy`（仅新 SPA `/admin/`）、`X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`。

## 2. 模式 B：跨域分离（生产规模化）

```bash
# 前端：独立域名 admin.<domain>（admin-web/Dockerfile + nginx.conf，SPA fallback、assets immutable）
docker build -f admin-web/Dockerfile \
  --build-arg VITE_API_BASE=https://api.<domain> \
  --build-arg VITE_BASE=/ -t ra-admin-web .
# nginx.conf 里的 CSP connect-src 需含 https://api.<domain>

# 后端：api.<domain> 反代到 app-web:8000，并配置：
RA_CORS_ORIGINS=https://admin.<domain>
RA_COOKIE_CROSS_SITE=true
```

验证清单：

- `curl -sI -H "Origin: https://admin.<domain>" https://api.<domain>/api/v1/ops/health` → 有 `access-control-allow-origin: https://admin.<domain>` 且 `access-control-allow-credentials: true`；
- 非白名单 Origin 响应无 `access-control-allow-origin`；
- 跨域登录 → 2FA → 租户列表 → 登出 全通（Cookie 带 `SameSite=None; Secure`）；
- Cookie 会话的写请求不带 `X-CSRF-Token` → 403 `CSRF_FAILED`；正确 token → 200；
- 预检 `OPTIONS` 返回 200 且 `access-control-allow-headers` 含 `x-csrf-token`。

自动化覆盖：`backend/tests/unit/test_web_security.py`（CORS 白名单 / 预检 / `*` 拒绝 / Cookie 属性 /
CSRF 矩阵 / 安全头 + CSP）。

## 3. 回滚

新旧前端并存一个发布周期，回滚为 O(1)，后端 API 无破坏性变更、无需回滚：

- **模式 A 回滚**：设置环境变量 `RA_ADMIN_STATIC_DIR=static/admin-legacy` 重启 app-web
  （或删除镜像内的 `/app/static/admin`，服务自动回落到旧页）。
- **模式 B 回滚**：Nginx 把 `admin.<domain>` 的 `root`/`location` 切回旧构建（或直接停用该站点，
  恢复旧域名 `https://<domain>/admin/` 走模式 A）。重新加载 Nginx 即可。

## 4. 回滚演练记录

| 项 | 结果 |
|---|---|
| 演练日期 | 2027-01-01 |
| 演练方式 | `backend/tests/unit/test_web_security.py::test_admin_static_fallback_mount` + 本地 `RA_ADMIN_STATIC_DIR` 切换验证 |
| 步骤 1：新 SPA dist 存在 | `RA_ADMIN_STATIC_DIR` 指向 dist → `GET /admin/` 200 且返回 SPA html；`admin_strict_csp=true`（带严格 CSP 头） |
| 步骤 2：切换回旧页（模拟回滚） | `RA_ADMIN_STATIC_DIR=static/admin-legacy`（或 dist 不存在自动回落）→ `GET /admin/` 200 返回旧单页；不再施加严格 CSP（旧页内联脚本可执行） |
| 步骤 3：旧页兼容 CSRF | 旧单页 `api()` / 登出请求已带 `X-CSRF-Token`（读 `ra_csrf` Cookie），Cookie 会话写请求不被 403 |
| 结论 | 回滚不影响 API 与数据，无破坏性变更；旧页保留一个发布周期后可删除 `backend/static/admin-legacy/` 与回落分支 |
