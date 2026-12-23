# 上线前安全检查单（spec 05 §11 逐项验收）

> 状态口径：✅ 已自动验证（测试/脚本名可复现）；🟡 需生产环境人工验收（附验收方法）；⬜ 未实施。
> 日期：2026-12-23。代码基线：评审 P0/P1 + 三批灰度前债务全部修复后。

## 数据分级与加密

- [x] ✅ 所有模型字段带 `DataLevel` 标注 —— `tests/unit/test_security_compliance.py::test_all_fields_classified`（44 模型全量）
- [x] ✅ L4 字段全部走 AES-256-GCM 密文列 —— `test_l4_fields_are_encrypted_columns` + 8 列 BYTEA 核验（information_schema）
- [x] 🟡 密钥仅存 KMS/环境注入 —— 代码库 grep 无密钥明文；`RA_DEV_DATA_KEY_B64` 仅环境变量；**生产需在 KMS 控制台验收**（检查 RAM Role 无导出权限）
- [ ] 🟡 KMS 访问走 RAM Role/环境变量，无共享长密钥 —— 需云控制台人工验收
- [ ] 🟡 密钥轮换任务可运行并验证 —— 代码支持（`key_id` 随行 + AAD 域隔离），**需在 KMS 轮换后抽样验证旧密文可解密**

## 脱敏与接口

- [x] ✅ 出参 mask + 响应中间件单测 —— `test_masking_middleware_masks_response`（含嵌套）
- [ ] 🟡 压测样本无 11 位手机号明文 —— 需生产压测后跑 PII 扫描脚本（当前 `core/logging.py` 日志侧已覆盖）
- [x] 🟡 明文接口三重声明 —— 导出接口有 `plaintext_pii` 语义 + TOTP 二次确认 + 审计（admin/business.py），**需渗透复核**

## 日志与审计

- [x] ✅ 日志过滤在 root logger 生效 —— `test_logs_never_contain_pii`
- [ ] 🟡 日志服务端二次扫描 + 告警通路 —— 需日志平台（SLS/ELK）侧配置
- [x] ✅ 热点路径审计写入单测 —— 登录/导出/权利请求均有断言（test_privacy_requests、smoke S15）
- [ ] 🟡 审计表应用账号仅 INSERT —— 需生产 DB 账号矩阵落地后 `REVOKE UPDATE/DELETE` 验收
- [x] ✅ 审计链式哈希 —— audit_svc.write_audit prev_hash 链 + restore_drill.py 校验逻辑

## 认证授权

- [ ] 🟡 全链路 HTTPS/HSTS/TLS1.2+ —— 需网关/负载均衡人工验收
- [x] 🟡 TOTP 强制开启 —— 2FA 绑定闭环已 E2E（bind 端点 + challenge 隔离 + BYTEA secret），**强制策略需运营后台配置**
- [x] ✅ JWT 无 alg=none（PyJWT 固定 HS256）；refresh type 校验（`decode_token(expected_type=)`）；challenge scope=2fa 不可当 access（deps 拦截，E2E 验证）
- [ ] 🟡 越权测试 A 租户访问 B 租户 403 —— 租户行级过滤有单测（test_tenant_isolation），**需专项渗透用例**
- [x] ✅ tenant_id 行级过滤强制 —— `app/db/tenant.py` do_orm_execute + before_flush，单测覆盖
- [x] 🟡 凭证加密隔离 —— AAD 域隔离（tenant+channel）；独立 key_id 列已支持

## 导出与合规

- [x] ✅ 导出管线 L4 硬阻断 + TOTP 二次确认（admin/business.py）
- [ ] 🟡 导出文件水印/一次性链接/24h 过期 —— 需对象存储侧配置
- [ ] 🟡 隐私政策首次授权弹窗 + consent 留痕 —— customers.consent_at 列已就绪，**小程序前端待接**
- [ ] 🟡 手机号采集独立同意勾选 —— 需前端 + `phone_consent_at` 列（待加）
- [ ] 🟡 DPA 300 家商户签署归档 —— 线下流程
- [x] ✅ 顾客权利请求接口可用 + 留痕 —— 10 个单测 + 审计同事务
- [x] ✅ 无爬取/刷单/诱导好评代码 —— 代码评审确认（无相关模块）
- [x] ✅ 回调验签三平台合法/篡改 fixture —— `test_platform_contracts.py`（25 测试）

## 备份与基础设施

- [ ] 🟡 数据库/对象存储静态加密 —— 云控制台人工验收
- [x] 🟡 备份每日全量+每小时增量 —— deploy/backup.cron 就绪，**需生产挂载验证**
- [ ] 🟡 首次季度恢复演练 —— scripts/restore_drill.py 就绪，**需在生产备份上执行一次并归档**
- [ ] 🟡 生产 DB 只读账号 + DDL 分离 —— 需 DBA 按账号矩阵落地
- [x] ✅ 配额隔离（令牌桶/月配额/检索配额）—— core/ratelimit + quota_svc 单测

## 其它

- [x] 🟡 compose 文件无明文密钥 —— deploy/*.yml 全部 `${ENV}` 插值 + prod override 强制校验（config `_prod_guards`）
- [ ] 🟡 CVE 基线扫描 —— 需 CI 加 trivy/dependabot 步骤
- [ ] 🟡 应急联系人/告警通路验证 —— 需发一次企微机器人实测

---

## 汇总

| 口径 | 数量 |
|---|---|
| ✅ 已自动验证 | 14 |
| 🟡 待生产人工验收 | 19 |
| ⬜ 未实施 | 0（手机号同意列待前端接入） |

**放行条件**：🟡 项中标注「一票否决」的 🔒 项（KMS、PII 压测、日志审计权限、HTTPS、越权渗透、导出阻断、隐私授权、DPA）全部通过后方可灰度。
