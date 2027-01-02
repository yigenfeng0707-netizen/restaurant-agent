-- 应用 DB 账号矩阵（spec 05 §11 审计权限项）：
-- 生产环境由 DBA 在该脚本上按账号矩阵落地，应用账号仅授予必要权限。
--
-- 落地方式（PostgreSQL 16+，psql 变量传密码，勿入仓库）：
--   psql "$RA_DATABASE_URL" \
--     -v app_rw_password="<随机密码>" \
--     -v audit_rw_password="<随机密码>" \
--     -v dba_ddl_password="<随机密码>" \
--     -f deploy/db-accounts.sql
--
-- 角色：
--   1. app_rw    应用读写账号（web/worker 连接用，DML + 审计仅 INSERT/SELECT，无 DDL）
--   2. audit_rw  审计只写 + 业务只读（合规/ops 导出用）
--   3. dba_ddl   迁移/维护专用（表 owner + DDL；部署迁移与审计分区/保留清理使用）
--
-- 核心约束：审计表 audit_logs 对应用账号不可 UPDATE/DELETE（应用无法改/删审计，
-- 链式哈希 prev_hash 的完整性在应用层 + 数据库权限双重保障）；表所有权归 dba_ddl，
-- 运行时账号无 DDL 权限。

-- ===== 1. app_rw：应用读写（最小授权：业务表 DML，审计仅 INSERT/SELECT）=====
SELECT format('CREATE ROLE app_rw LOGIN PASSWORD %L', :'app_rw_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw')\gexec
ALTER ROLE app_rw WITH LOGIN PASSWORD :'app_rw_password';

GRANT CONNECT ON DATABASE restaurant_agent TO app_rw;
GRANT USAGE ON SCHEMA public TO app_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_rw;
-- 审计表应用账号仅 INSERT + SELECT（链式哈希需要读链尾），禁止 UPDATE/DELETE
REVOKE ALL ON audit_logs FROM app_rw;
GRANT INSERT, SELECT ON audit_logs TO app_rw;

-- ===== 2. audit_rw：审计只写 + 业务只读（合规/ops）=====
SELECT format('CREATE ROLE audit_rw LOGIN PASSWORD %L', :'audit_rw_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_rw')\gexec
ALTER ROLE audit_rw WITH LOGIN PASSWORD :'audit_rw_password';

GRANT CONNECT ON DATABASE restaurant_agent TO audit_rw;
GRANT USAGE ON SCHEMA public TO audit_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO audit_rw;
GRANT INSERT ON audit_logs TO audit_rw;
REVOKE UPDATE, DELETE ON audit_logs FROM audit_rw;

-- ===== 3. dba_ddl：迁移/维护专用（表 owner + DDL）=====
SELECT format('CREATE ROLE dba_ddl LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'dba_ddl_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dba_ddl')\gexec
ALTER ROLE dba_ddl WITH LOGIN PASSWORD :'dba_ddl_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;

GRANT CONNECT ON DATABASE restaurant_agent TO dba_ddl;
GRANT ALL PRIVILEGES ON SCHEMA public TO dba_ddl;
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO dba_ddl;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO dba_ddl;

-- 现有表/序列所有权迁移到 dba_ddl（后续 alembic 迁移与分区维护由 dba_ddl 执行）
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE public.%I OWNER TO dba_ddl', r.tablename);
  END LOOP;
  FOR r IN SELECT sequencename FROM pg_sequences WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER SEQUENCE public.%I OWNER TO dba_ddl', r.sequencename);
  END LOOP;
END $$;

-- 未来由 dba_ddl 创建的表/序列默认授权给运行时账号（含审计表 INSERT-only 约束见迁移/运维规范）
ALTER DEFAULT PRIVILEGES FOR ROLE dba_ddl IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE dba_ddl IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE dba_ddl IN SCHEMA public
  GRANT SELECT ON TABLES TO audit_rw;

-- 重新确认审计表约束（防止默认授权覆盖）
REVOKE ALL ON audit_logs FROM app_rw;
GRANT INSERT, SELECT ON audit_logs TO app_rw;
REVOKE UPDATE, DELETE ON audit_logs FROM app_rw;
REVOKE UPDATE, DELETE ON audit_logs FROM audit_rw;
GRANT INSERT ON audit_logs TO audit_rw;

-- ===== 验证（落地后执行；全部返回 t 即通过）=====
-- 1. app_rw 对 audit_logs 可 INSERT/SELECT，不可 UPDATE/DELETE
SELECT has_table_privilege('app_rw', 'audit_logs', 'INSERT')
  AND has_table_privilege('app_rw', 'audit_logs', 'SELECT')
  AND NOT has_table_privilege('app_rw', 'audit_logs', 'UPDATE')
  AND NOT has_table_privilege('app_rw', 'audit_logs', 'DELETE') AS app_rw_audit_insert_only;
-- 2. audit_rw 同样仅 INSERT/SELECT
SELECT has_table_privilege('audit_rw', 'audit_logs', 'INSERT')
  AND NOT has_table_privilege('audit_rw', 'audit_logs', 'UPDATE')
  AND NOT has_table_privilege('audit_rw', 'audit_logs', 'DELETE') AS audit_rw_insert_only;
-- 3. 应用账号无 DDL（建表）权限
SELECT NOT has_schema_privilege('app_rw', 'public', 'CREATE') AS app_rw_no_ddl;
-- 4. 表 owner 为 dba_ddl（迁移账号）
SELECT count(*) FILTER (WHERE tableowner = 'dba_ddl') AS tables_owned_by_dba_ddl,
       count(*) AS total_public_tables
FROM pg_tables WHERE schemaname = 'public';
