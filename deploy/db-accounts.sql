-- 应用 DB 账号矩阵（spec 05 §11 审计权限项）：
-- 生产环境由 DBA 在该脚本上按账号矩阵落地，应用账号仅授予必要权限。
--
-- 落地顺序（PostgreSQL 16+，先建角色再授权）：
--   1. app_rw        应用读写账号（web/worker 连接用）
--   2. audit_rw      仅 INSERT 审计 + 只读其余表（ops/合规导出用）
--   3. dba_ddl       只允许 DDL（部署迁移用，与运行时账号分离）
--
-- 核心约束：审计表 audit_logs 对应用账号仅 INSERT（应用无法改/删审计，
-- 链式哈希 prev_hash 的完整性在应用层 + 数据库权限双重保障）。

-- ===== 1. app_rw：应用读写（最小授权：业务表 DML，审计仅 INSERT）=====
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw') THEN
    CREATE ROLE app_rw LOGIN PASSWORD :'app_rw_password';  -- 密码由部署注入，勿入仓库
  END IF;
END $$;

GRANT CONNECT ON DATABASE restaurant_agent TO app_rw;
GRANT USAGE ON SCHEMA public TO app_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO app_rw;
-- 审计表应用账号仅 INSERT（跨租户防篡改最关键的一条）
REVOKE UPDATE, DELETE ON audit_logs FROM app_rw;
-- 未来分区表继承父表权限（PostgreSQL 分区子表默认继承，先 REVOKE 再授 INSERT）
REVOKE ALL ON audit_logs FROM app_rw;
GRANT INSERT ON audit_logs TO app_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO app_rw;  -- 次日查询兜底

-- ===== 2. audit_rw：审计只写 + 业务只读（合规/ops）=====
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_rw') THEN
    CREATE ROLE audit_rw LOGIN PASSWORD :'audit_rw_password';
  END IF;
END $$;
GRANT CONNECT ON DATABASE restaurant_agent TO audit_rw;
GRANT USAGE ON SCHEMA public TO audit_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO audit_rw;
GRANT INSERT ON audit_logs TO audit_rw;
REVOKE UPDATE, DELETE ON audit_logs FROM audit_rw;

-- ===== 3. dba_ddl：迁移专用 DDL 权限（部署时短时启用，运行时禁用登录）=====
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dba_ddl') THEN
    CREATE ROLE dba_ddl LOGIN PASSWORD :'dba_ddl_password' NOSUPERUSER;
  END IF;
END $$;
GRANT CONNECT ON DATABASE restaurant_agent TO dba_ddl;
GRANT ALL ON SCHEMA public TO dba_ddl;
GRANT ALL TABLES IN SCHEMA public TO dba_ddl;
GRANT ALL SEQUENCES IN SCHEMA public TO dba_ddl;

-- ===== 验证（落地后执行；全部返回 t 即通过）=====
-- 1. app_rw 对 audit_logs 无 UPDATE/DELETE 权限信息（aclitem 不含 w/d 即只读/只写）
SELECT has_table_privilege('app_rw', 'audit_logs', 'INSERT') AS app_rw_can_insert  -- t
  AND NOT has_table_privilege('app_rw', 'audit_logs', 'UPDATE') AS app_rw_cannot_update,  -- true
  NOT has_table_privilege('app_rw', 'audit_logs', 'DELETE') AS app_rw_cannot_delete;       -- true
-- 2. audit_rw 同样仅 INSERT
SELECT has_table_privilege('audit_rw', 'audit_logs', 'INSERT')
  AND NOT has_table_privilege('audit_rw', 'audit_logs', 'UPDATE')
  AND NOT has_table_privilege('audit_rw', 'audit_logs', 'DELETE') AS audit_rw_insert_only;
-- 3. 应用账号无 DDL（建表）权限
SELECT NOT has_schema_privilege('app_rw', 'public', 'CREATE') AS app_rw_no_ddl;
