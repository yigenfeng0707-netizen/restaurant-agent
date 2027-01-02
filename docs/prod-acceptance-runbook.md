# 生产上线人工验收操作手册

> 配套 `docs/security-checklist.md` 的 🟡 项使用。每项给出**操作命令 / 检查点 / 通过标准**，
> 验收完成后在 checklist 对应条目打勾并在此文末尾「验收记录」表填写日期与执行人。
> 放行条件：🔒 一票否决项（KMS、PII 压测、日志审计权限、HTTPS、越权渗透、导出阻断、隐私授权、DPA）全部通过。

## 0. 前置：生产部署与配置基线

```bash
# 1) 生产环境变量（.env.prod）必备项 —— 缺任一 config._prod_guards 会拒绝启动
RA_ENV=prod
RA_JWT_SECRET=<≥32 字节随机值>
RA_ENABLE_MOCK_LLM=false
RA_DEMO_MODE=false
RA_DEV_DATA_KEY_B64=<KMS/密钥服务注入的 32 字节 base64>   # 生产不要放共享 .env 明文
RA_WECHAT_TOKEN=<公众号回调 token>
RA_MEITUAN_APP_SECRET=<美团回调密钥>
RA_DOUYIN_APP_SECRET=<抖音回调密钥>
# 支付（按需）
RA_ALIPAY_APP_ID / RA_ALIPAY_PRIVATE_KEY / RA_ALIPAY_PUBLIC_KEY / RA_ALIPAY_NOTIFY_URL / RA_ALIPAY_PAY_MODE
RA_WECHAT_PAY_MCHID / RA_WECHAT_PAY_SERIAL_NO / RA_WECHAT_PAY_PRIVATE_KEY / RA_WECHAT_PAY_API_V3_KEY / RA_WECHAT_PAY_PLATFORM_PUBLIC_KEY / RA_WECHAT_PAY_NOTIFY_URL / RA_WECHAT_PAY_MODE

# 2) 启动（prod override 强制校验密钥、WAL 归档、内存上限）
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.override.prod.yml up -d
docker compose ps
curl -fsS https://<域名>/api/v1/ops/health && curl -fsS https://<域名>/api/v1/ops/readiness
```

通过标准：`/ops/health`、`/ops/readiness` 200；启动日志无 `生产配置校验失败`；`RA_ENV=prod`。

---

## 1. KMS 访问走 RAM Role/环境变量，无共享长密钥 🔒

**检查点**
- 云 KMS 控制台：密钥由 KMS 托管；应用运行在 RAM Role（ECS 实例角色 / K8s ServiceAccount）上，代码里只有密钥引用 ID（`RA_CRYPTO_KEY_ID`）与密文，无主密钥明文。
- RAM Role 策略无 `kms:ExportKeyMaterial` / `kms:GetSecretValue` 之外的导出权限；审计日志里没有导出记录。
- 服务器上 `grep -r "RA_DEV_DATA_KEY_B64" /etc /opt` 只应出现在 KMS 注入的临时 env，不应出现在磁盘配置文件。

**通过标准**：控制台截图（RAM Role 绑定 + 策略）+ 服务器上无共享长密钥明文。

## 2. 密钥轮换任务可运行并验证

**步骤**
1. 在 KMS 创建新版本数据密钥，更新注入（`RA_DEV_DATA_KEY_B64` / `RA_CRYPTO_KEY_ID` 指向新版本）。
2. 运行一次轮换/回填（`scripts/` 中按 key_id 随行加密；轮换后新写入使用新 key）。
3. 抽样验证旧密文仍可解密：抽 10 条 `customers.phone_enc` / `users.totp_secret_enc` 解密成功。

```bash
# 抽样脚本参考：scripts/restore_drill.py 的「密文解密」检查段
cd backend && python -m scripts.restore_drill --dsn "$RA_DATABASE_URL" 2>&1 | grep -E "解密|decrypt"
```

**通过标准**：轮换后旧数据可读、新写入使用新 key_id、审计留痕。

## 3. 压测样本无 11 位手机号明文 🔒

```bash
cd backend
python -m scripts.pii_scan /var/log/restaurant-agent /tmp/loadtest_samples
# 退出码 0 = 无命中；1 = 发现（输出已脱敏 文件:行号 [phone] 138****8000）
```

**通过标准**：退出码 0（压测样本、网关访问日志、应用日志均无明文手机号/身份证号）。

## 4. 日志服务端二次扫描 + 告警通路 🔒

**检查点（日志平台 SLS/ELK 侧）**
- 对 `message` 字段配置二次脱敏规则（11 位手机号、18 位身份证、银行卡号）并开启「命中告警」；
- 配置告警：`guardrail` 命中率突增、`llm_usage_log` 日环比 3 倍、`auth.login_locked`、`pay` 回调失败率；
- 抽一条含手机号的测试日志确认平台侧已打码且告警能触发。

**通过标准**：日志平台截图（脱敏规则 + 告警规则）+ 一次告警实测记录。

## 5. 全链路 HTTPS/HSTS/TLS1.2+ 🔒

```bash
# 证书链与 TLS 版本
openssl s_client -connect <域名>:443 -servername <域名> </dev/null 2>/dev/null | grep -E "Protocol|Verify return code"
# 响应头检查（HSTS、安全头）
curl -sI https://<域名>/api/v1/ops/health | grep -iE "strict-transport-security|x-content-type|x-frame|content-security"
# HTTP 跳转 HTTPS
curl -sI http://<域名>/api/v1/ops/health | head -1
```

**通过标准**：TLS ≥ 1.2、证书链完整、`Strict-Transport-Security: max-age=31536000; includeSubDomains`、HTTP 301 到 HTTPS、`Verify return code: 0 (ok)`。

## 6. TOTP 强制开启（运营后台配置）

- 管理后台 → 平台运营配置：确认平台角色强制 2FA 策略开启（未绑定 2FA 不允许访问管理接口）；
- 新平台账号首登必须：改密 → 绑定 TOTP（扫码）→ 10 个恢复码一次性展示。

**通过标准**：新账号首次登录被引导改密 + 绑定 TOTP；未绑定访问 `/api/v1/admin/*` 返回 403/401。

## 7. 导出文件水印 / 一次性链接 / 24h 过期 🔒

**检查点（对象存储侧）**
- 导出文件写入私有 bucket（禁公开读），生成 24h 过期的签名 URL；
- 文件内容带水印（导出人、时间、用途）；
- 导出接口已具备 L4 硬阻断 + TOTP 二次确认 + 审计（代码侧已单测）。

**通过标准**：拿一次导出产物检查：私有访问、24h 后链接失效、文件内含水印、审计有 `export.*` 记录。

## 8. 隐私政策首次授权弹窗 + consent 留痕

- 前端（H5/小程序）首次进入弹出隐私政策授权；同意后调用 `POST /api/v1/privacy/consent`；
- 手机号采集需独立勾选（`phone_consent_at` 单独时间戳）。
- 查库确认：`SELECT id, consent_at, phone_consent_at FROM customers ORDER BY id DESC LIMIT 5;`

**通过标准**：新顾客首次授权后 `consent_at`/`phone_consent_at` 有值，审计表有 `consent.record`。

## 9. DPA 300 家商户签署归档 🔒

- 线下/法务流程：与 300 家商户签署数据处理协议（DPA），归档到合同系统；
- 系统侧在商户入驻流程中记录签署状态（可在 tenants 扩展字段/外部合同系统索引）。

**通过标准**：300 份签署归档清单（合同编号 + 商户 + 签署日期）。

## 10. 数据库 / 对象存储静态加密

**检查点（云控制台）**
- RDS/PostgreSQL 开启存储加密（KMS 托管密钥）；
- 对象存储 bucket 开启服务端加密（SSE-KMS）；
- 快照/备份同样加密。

**通过标准**：控制台截图（实例加密状态 + bucket 加密状态）。

## 11. 备份每日全量 + 每小时增量（生产挂载验证）

```bash
# 按 deploy/backup.cron 配置 systemd timer 或 crontab 后：
systemctl list-timers | grep ra-backup
ls -lh /var/backups/restaurant-agent/ | tail -5
# 检查最近一次全量备份校验
bash backend/scripts/backup_check.sh
# 验证 WAL 归档目录在持续增长
ls /wal_archive | tail -3
```

**通过标准**：每日 02:00 全量 dump 存在、每小时增量存在、`backup_check.sh` 通过、WAL 归档目录非空。

## 12. 首次季度恢复演练（生产备份上执行一次并归档）

```bash
# 在生产备份（或同规格恢复实例）上执行：
cd backend
python -m scripts.restore_drill --dsn "postgresql://<恢复库>" \
  --backup-file /var/backups/restaurant-agent/ra_<日期>.dump
# 输出四项核验：行数基线 / 50 单金额一致 / 审计链连续 / 10 条密文解密
```

**通过标准**：四项全绿，报告存档（`recovery_drill_report.json` + 演练记录）。

## 13. 生产 DB 只读账号 + DDL 分离

```bash
# 由 DBA 在生产库执行 deploy/db-accounts.sql 创建 app_rw / audit_rw / dba_ddl 三角色
psql "$RA_DATABASE_URL" -f deploy/db-accounts.sql
# 执行文件末尾的验证 SQL：确认 app_rw 对 audit_logs 仅 INSERT（UPDATE/DELETE 报错）、DDL 权限仅 dba_ddl
```

**通过标准**：验证 SQL 全部通过；应用连接串使用 `app_rw`，迁移使用 `dba_ddl`。

## 14. 应急联系人 / 告警通路验证

```bash
# 实测一次企微机器人（应收到消息）
curl -s -X POST "$RA_WECOM_WEBHOOK_URL" -H 'Content-Type: application/json' \
  -d '{"msgtype":"text","text":{"content":"[验收测试] 餐饮智能体告警通路验证"}}'
# 实测拨测：停掉 web 或改端口后连续 3 次失败应触发告警
PROBE_STATE_FILE=/tmp/probe_state RA_WEB_PORT=65530 bash deploy/probe.sh
```

**通过标准**：企微收到测试消息 + 拨测连续 3 次失败触发告警（随后恢复）。

## 15. CVE 基线 / Registry 镜像覆盖

- CI 已内置 Trivy（CRITICAL 阻断 + `.trivyignore` 基线）+ Dependabot；
- 生产 Registry 推送镜像后，用同一 Trivy 配置扫描生产镜像并归档报告。

**通过标准**：生产镜像扫描报告无未接受 CRITICAL。

---

## 验收记录

| 项 | 验收人 | 日期 | 结果 | 证据/备注 |
|---|---|---|---|---|
| 1 KMS RAM Role | 自动化核查 | 2027-01-02 | 未通过 | ECS 实例无 RAM 角色（metadata `ram/security-credentials` 404）；KMS 0 密钥/无专属实例；`RA_DEV_DATA_KEY_B64` 仍明文存于 `/opt/restaurant-agent/vars-prod` 及备份，待开通 KMS + 绑定 RAM 角色并迁移密钥 |
| 2 密钥轮换 | 自动化核查 | 2027-01-02 | 未通过 | 依赖第 1 项 KMS 密钥版本；当前为单一静态数据密钥 |
| 3 PII 扫描 | 自动化核查 | 2027-01-02 | 通过 | ECS 导出 `ra-web`/`ra-worker`/`nginx-app` 各近 8000 行日志，执行 `scripts.pii_scan` 退出码 0（无 11 位手机号明文）；压测后需复扫压测样本 |
| 4 日志二次脱敏+告警 | 自动化核查 | 2027-01-02 | 未通过 | 阿里云 SLS 未开通；应用层日志扫描无明文（第 3 项），平台侧脱敏规则与告警待开通 SLS 后配置 |
| 5 HTTPS/HSTS/TLS | 自动化核查 | 2027-01-02 | 通过 | `openssl s_client`：TLS1.3、Verify return code 0；响应头 `Strict-Transport-Security: max-age=31536000; includeSubDomains; preload`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`；HTTP 301 跳转 HTTPS |
| 6 TOTP 强制 | 自动化核查 | 2027-01-02 | 待办 | 代码未见强制 2FA 策略开关/拦截中间件，需代码补齐并验证未绑定 TOTP 访问 `/api/v1/admin/*` 返回 401/403 |
| 7 导出水印/链接过期 | 自动化核查 | 2027-01-02 | 未通过 | OSS 仅有两个其他项目 bucket（meetgrow-ai-frontend / oge-p0023-bridge），无 restaurant-agent 专用私有 bucket；当前导出为前端 CSV，无服务端水印与 24h 签名链接 |
| 8 隐私授权留痕 | 自动化核查 | 2027-01-02 | 待办 | miniapp/admin-web 未见首次隐私授权弹窗与 `POST /api/v1/privacy/consent` 调用，需代码补齐后查库验证 `consent_at`/`phone_consent_at` 与审计 `consent.record` |
| 9 DPA 归档 | — | — | 待办 | 法务/线下签署 300 家商户 DPA 并归档（非技术项） |
| 10 静态加密 | 自动化核查 | 2027-01-02 | 未通过 | 无 RDS 实例（生产为 ECS 本机 `ra-postgres` 容器，数据在系统盘）；系统盘加密未确认；现有 OSS bucket 未开启加密；待确认云盘加密/迁移方案 |
| 11 备份挂载 | 自动化核查 | 2027-01-02 | 通过 | ECS root cron 已配置：每日 02:00 全量 `deploy/ra-backup.sh daily`、每小时增量 `hourly`、02:30 `check`；`/var/backups/restaurant-agent/` 已生成 `ra_2027-01-02.dump` + `.sha256` 与 `hourly/hourly_2027-01-02_18.dump`；修复 WAL 归档目录权限（`chown 999:999 /opt/restaurant-agent/wal_archive`）并设 `archive_timeout=300s`，`pg_stat_archiver` 134 成功/0 失败；`backup_check.sh` 全绿并写入审计 `backup.completed` |
| 12 季度恢复演练 | 自动化核查 | 2027-01-02 | 通过 | 采集生产计数基线 → 生成 `backups/drill_source.dump` → 隔离库 `ra_restore_drill` 恢复 → `scripts.restore_drill` 四项核验（row_counts/order_amounts/audit_chain/decrypt）全通过，报告归档 `backups/recovery_drill_report_2027-01-02.json`；生产库零改动（当前业务表数据量为 0，金额/解密抽样为空通过，待有真实数据后复演） |
| 13 DB 账号矩阵 | 自动化核查 | 2027-01-02 | 通过 | 已执行 `deploy/db-accounts.sql` 创建 `app_rw`/`audit_rw`/`dba_ddl`；验证 `app_rw` 对 `audit_logs` 仅 INSERT/SELECT（UPDATE/DELETE/CREATE TABLE 均被拒）、无 public schema CREATE；全部表 owner 迁移 `dba_ddl`；应用 `RA_DATABASE_URL=app_rw`，迁移/分区维护 `RA_MIGRATION_DATABASE_URL=dba_ddl`（alembic 与 `ensure_audit_partitions` 实测成功）；部署脚本已适配迁移专用连接 |
| 14 告警通路 | 自动化核查 | 2027-01-02 | 待办 | 已支持飞书机器人渠道（`RA_FEISHU_WEBHOOK_URL` + 可选 `RA_FEISHU_WEBHOOK_SECRET` 加签，`alert_settings.channels.feishu_enabled` 可开关）；生产 `vars-prod` 尚未配置 Webhook，提供飞书机器人地址后实测消息与拨测失败告警 |
| 15 Registry CVE | 自动化核查 | 2027-01-02 | 通过 | 在 ECS 用 Trivy 0.58.1（漏洞库镜像 `ghcr.nju.edu.cn/aquasecurity/trivy-db`）扫描生产镜像 `restaurant-agent:prod-20270102-8232f6c`，按 `.trivyignore` 基线 `HIGH/CRITICAL = 0/0`，报告归档 `/opt/restaurant-agent/backups/trivy_report_2027-01-02.txt` |
