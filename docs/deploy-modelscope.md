# 部署到魔搭创空间（GitHub Actions 自动化）

> 链路：`git push main` → GitHub Actions（CI 通过后）→ 强推到魔搭空间 git 仓库 → 魔搭自动构建 Docker 镜像并运行。

## 一次性配置（约 5 分钟）

### 1. 创建魔搭空间

1. 登录 [modelscope.cn](https://modelscope.cn) → 顶部「创建」→ **创建空间**；
2. 空间名称填 `restaurant-agent`（可自定义，与下文 secret 一致即可）；
3. **SDK 类型选「Docker」**（空白模板即可）；
4. 创建后记下空间归属（个人空间即你的用户名）与空间名。

### 2. 获取魔搭访问令牌

魔搭网页 → 头像 → **访问令牌（Access Token）** → 新建令牌并复制（只显示一次）。

### 3. 配置 GitHub 仓库 Secrets

仓库页 → Settings → Secrets and variables → Actions → New repository secret，逐条添加：

| Secret 名 | 值 |
|---|---|
| `MS_TOKEN` | 上一步创建的访问令牌（git 认证用户名固定为 `oauth2`） |
| `MS_OWNER` | 空间归属（个人空间 = 用户名） |
| `MS_SPACE` | 空间名（如 `restaurant-agent`） |

## 自动部署

配置完成后，每次 `git push main` 自动触发：

1. **CI**（`.github/workflows/ci.yml`）：ruff → 单测（覆盖率 ≥50%）→ 护栏回归 → 镜像构建；
2. **Deploy to ModelScope**（`.github/workflows/deploy-modelscope.yml`）：
   - 把 `deploy/Dockerfile.modelscope` 复制为空间仓库根目录的 `Dockerfile`（魔搭约定）；
   - 以增量提交（commit-tree 叠加在远端 master 之上）推到魔搭空间默认分支 **master**，
     魔搭自动构建镜像并启动。增量推送可避开魔搭 WAF 对大 pack 的拦截。

也可以在 Actions 页手动触发（`workflow_dispatch`）。

## 空间镜像说明

`deploy/Dockerfile.modelscope` 是**单容器自包含**镜像（创空间无 sidecar）：

- 内置 PostgreSQL 17 + Redis 7，容器启动时自动建库/跑迁移/灌种子；
- web（uvicorn，**监听 7860**，魔搭平台转发端口）+ worker（后台进程）同容器；
- LLM 默认 mock 模式（`RA_ENABLE_MOCK_LLM=true`），无厂商资质也能完整体验对话链路；
- 数据密钥每次启动随机生成（演示环境无持久加密数据）；
- **数据不持久**：空间重建/重启后数据库重置。
- 演示管理员由 `entrypoint.modelscope.sh` 以 `--bootstrap-admin` 引导创建：
  账号 `admin`、初始口令 `RestaurantDemo2026!`（可用 `RA_BOOTSTRAP_ADMIN_PHONE` /
  `RA_BOOTSTRAP_ADMIN_PASSWORD` 覆盖），**首次登录强制改密并绑定 2FA**（改密需 ≥12 位，
  绑定后一次性展示 10 个恢复码）。seeds 本身不再内置任何账密。
- 远程验证：ms.show 直连需带浏览器头；API 侧请用专用地址
  `https://studio-<owner>-<space>.api-inference.modelscope.net` + `Authorization: Bearer <MS_TOKEN>`
  （例：`GET /api/v1/health` 返回 `{"status":"ok"}`）。

## 前端访问入口（重要）

- 空间页面 `https://www.modelscope.cn/studios/<owner>/<space>` 是魔搭的 SPA 落地页，**不是应用本身**；
- 真实应用走直连域名：`https://<owner>-<space>.ms.show/`
  （本空间：https://gsym236998-restaurant-agent.ms.show/ ），浏览器打开即自动跳管理后台 `/admin/`；
- 管理后台：`/admin/`（餐饮小门店智能体管理后台）；门店端 H5：`/miniapp/`；
- 根路径 `/` 按 Accept 分流：浏览器（Accept 含 text/html）302 → `/admin/`；API 调用返回 JSON
  `{"app":..., "admin":"/admin/", "miniapp":"/miniapp/"}`；
- 排障提示：curl 直连 ms.show 需带浏览器头（UA/Accept），否则 WAF 返回
  「当前接口不支持通过SDK Token直接访问」。

## 手动触发部署（本地直推）

```bash
cp deploy/Dockerfile.modelscope Dockerfile
git push --force "https://oauth2:<MS_TOKEN>@www.modelscope.cn/studios/<MS_OWNER>/<MS_SPACE>.git" HEAD:refs/heads/master
```

> 注意：魔搭 git 认证的用户名固定为 `oauth2`，密码为访问令牌；空间构建源为默认分支
> **master**。大 pack 会被魔搭 WAF 拦截，首次部署建议分批提交（每次一个目录），之后用
> 增量提交（`git fetch` 远端后 `git commit-tree HEAD^{tree} -p <远端HEAD>`）推送。

## 已知限制：推送 master 不自动触发重建（2026-12-26 验证）

部署 workflow 推送 master **只同步代码，不触发容器重建**——空间继续跑旧镜像，
根路径仍返回老版本 JSON（`{"app":...}`）。要让新镜像生效，需在空间页面点一次
**「重新部署」**。

**但重建可以走 API 触发**（2026-12-26 实测成功，不必人工点页面）：

```bash
curl -X PUT -H "Authorization: Bearer $MS_TOKEN" \
  "https://www.modelscope.cn/api/v1/studio/<owner>/<space>/reset_restart"
# → {"Code":200,"Data":{},"Message":"success"}
```

要点：方法必须是 **PUT**、路径前缀 **/api/v1**（试 POST/PUT 于 /api/v2、/v1 裸路径
均回 405「Unexpected Server Error」）；魔搭访问令牌（git 认证那个）直接可用，
不需要页面登录态 cookie。Space 详情页「重新部署」按钮调的就是这个端点。

推论：**master 内容无变化时重复推送也不会重建**；每次发布 = 推送内容变更 +
API 触发重建（或页面点击），二者缺一不可。

另：ms.show 直连域名的 WAF 会拦截**所有携带 `Authorization` 头的请求**
（Code 10010101007「当前接口不支持通过SDK Token直接访问」）；同时该域名网关会给
转发请求**注入自己的 Authorization 头**。因此：
- 管理后台**不使用 Bearer**：登录/刷新下发 httpOnly 会话 Cookie `ra_access`
  （SameSite=Lax，Path=/），前端 `fetch` 同源自带 Cookie；
- 鉴权依赖按 `Authorization` → `X-Access-Token` → Cookie **逐个尝试**，只接受签名校验
  通过的令牌（脚本/API 客户端仍可用 `Authorization: Bearer <access>`）。

## 故障排查

| 现象 | 处理 |
|---|---|
| Actions 报「payments have failed」 | 私有仓库 Actions 受额度限制；仓库已转公开（免费），或到 Billing 修复 |
| 魔搭构建失败 | 空间页「构建日志」tab 查看；常见为 Dockerfile 路径/端口不对 |
| 空间访问 502 | 应用须监听 **7860**；检查空间日志中 uvicorn 是否启动 |
| push 到魔搭 401 | git 认证用户名必须为 `oauth2`（不是魔搭用户名），密码为访问令牌 |
| push 报 403 `YUNWAF_CLIENT_UNCLASSIFIED` | 魔搭 WAF 拦截大 pack；用增量提交（fetch 远端 + commit-tree 叠加），首次部署分批推 |
| 推送后空间仍跑旧镜像 | 推送不触发重建；API `PUT /api/v1/studio/<owner>/<space>/reset_restart`（Bearer 访问令牌）或页面点「重新部署」，见「已知限制」一节 |
| curl 带 Authorization 被拦（Code 10010101007） | ms.show WAF 行为，浏览器不受影响；自动化验收走浏览器页面 |
