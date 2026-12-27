#!/bin/sh
# 魔搭创空间入口：单容器内拉起 PostgreSQL + Redis + worker + web（7860）。
# 演示/体验环境：数据不持久（空间重建即重置），密钥每次启动随机生成。
set -e

export RA_DATABASE_URL="${RA_DATABASE_URL:-postgresql+asyncpg://ra:ra@127.0.0.1:5432/restaurant_agent}"
export RA_REDIS_URL="${RA_REDIS_URL:-redis://127.0.0.1:6379/0}"

# 数据密钥：未注入则每次启动随机生成（演示环境无持久加密数据）
if [ -z "$RA_DEV_DATA_KEY_B64" ]; then
  export RA_DEV_DATA_KEY_B64="$(python -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())')"
fi

echo "[space] 启动 PostgreSQL"
PG_VER="$(ls /etc/postgresql | head -1)"
pg_ctlcluster "$PG_VER" main start 2>/dev/null || service postgresql start || postgres --version
sleep 2
su postgres -c "psql -tc \"SELECT 1 FROM pg_roles WHERE rolname='ra'\" | grep -q 1 || psql -c \"CREATE USER ra WITH PASSWORD 'ra' SUPERUSER;\""
su postgres -c "psql -tc \"SELECT 1 FROM pg_database WHERE datname='restaurant_agent'\" | grep -q 1 || createdb -O ra restaurant_agent"

echo "[space] 启动 Redis"
redis-server --daemonize yes --port 6379 --save "" --appendonly no

echo "[space] 数据库迁移 + 种子数据"
cd /app
alembic upgrade head
# 演示空间管理员：seeds 不再内置账密，改由引导参数创建（首登强制改密 + 绑定 2FA）。
# 口令可用 RA_BOOTSTRAP_ADMIN_PASSWORD 覆盖；默认演示口令仅够首登一次，登录后必须修改。
export RA_BOOTSTRAP_ADMIN="${RA_BOOTSTRAP_ADMIN:-true}"
export RA_BOOTSTRAP_ADMIN_PHONE="${RA_BOOTSTRAP_ADMIN_PHONE:-admin}"
export RA_BOOTSTRAP_ADMIN_PASSWORD="${RA_BOOTSTRAP_ADMIN_PASSWORD:-RestaurantDemo2026!}"
# 演示超管：免改密 / 免 2FA，直接以 platform_founder 登录（生产启动强校验禁止 RA_DEMO_MODE）。
export RA_DEMO_MODE="${RA_DEMO_MODE:-true}"
export RA_DEMO_SUPERADMIN_PHONE="${RA_DEMO_SUPERADMIN_PHONE:-superadmin}"
export RA_DEMO_SUPERADMIN_PASSWORD="${RA_DEMO_SUPERADMIN_PASSWORD:-SuperDemo2026!}"
python -m app.core.seeds --bootstrap-admin || echo "[space] 种子数据已存在，跳过"
echo "[space] 演示管理员：${RA_BOOTSTRAP_ADMIN_PHONE}（初始口令见部署变量，首登强制改密）"
echo "[space] 演示超管：${RA_DEMO_SUPERADMIN_PHONE}（免 2FA，口令见 RA_DEMO_SUPERADMIN_PASSWORD）"

# 演示数据回填：聚合近 14 天指标 + 生成当日简报/次日备货，让门店端看板非空。
if [ "$RA_DEMO_MODE" = "true" ]; then
  python -m app.core.demo_backfill || echo "[space] 演示回填失败（不影响启动）"
fi

echo "[space] 启动 worker（后台）"
python -m app.tasks.worker > /tmp/worker.log 2>&1 &

echo "[space] 启动 web（0.0.0.0:7860）"
exec uvicorn app.main:app --host 0.0.0.0 --port "${RA_PORT:-7860}"
