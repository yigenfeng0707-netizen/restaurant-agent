#!/usr/bin/env bash
# restaurant-agent 生产备份脚本（ECS cron 调用，spec 05 §10）。
#
# 用法：
#   deploy/ra-backup.sh daily    # 每日全量：pg_dump -Fc → /var/backups/restaurant-agent/ra_YYYY-MM-DD.dump + 校验
#   deploy/ra-backup.sh hourly   # 每小时关键表逻辑增量（customers/orders/audit_logs，data-only）
#   deploy/ra-backup.sh check    # 仅执行备份检查（大小环比/WAL 延迟/SHA256/审计事件）
#
# 环境变量（默认值即生产配置）：
#   BACKUP_DIR=/var/backups/restaurant-agent  WAL_DIR=/opt/restaurant-agent/wal_archive
#   PG_CONTAINER=ra-postgres  PG_USER=ra  PG_DB=restaurant_agent
set -euo pipefail

MODE="${1:-daily}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/restaurant-agent}"
WAL_DIR="${WAL_DIR:-/opt/restaurant-agent/wal_archive}"
PG_CONTAINER="${PG_CONTAINER:-ra-postgres}"
PG_USER="${PG_USER:-ra}"
PG_DB="${PG_DB:-restaurant_agent}"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CHECK_SH="$APP_DIR/backend/scripts/backup_check.sh"

log() { echo "[$(date '+%F %T')] [ra-backup:$MODE] $*"; }
mkdir -p "$BACKUP_DIR/hourly"

case "$MODE" in
  daily)
    out="$BACKUP_DIR/ra_$(date +%F).dump"
    docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc > "$out.tmp"
    mv "$out.tmp" "$out"
    if command -v sha256sum >/dev/null 2>&1; then
      sha256sum "$out" > "$out.sha256"
    else
      shasum -a 256 "$out" > "$out.sha256"
    fi
    log "全量备份完成：$out（$(du -h "$out" | cut -f1)）"
    BACKUP_DIR="$BACKUP_DIR" WAL_DIR="$WAL_DIR" BACKUP_FILE="$out" bash "$CHECK_SH"
    ;;
  hourly)
    out="$BACKUP_DIR/hourly/hourly_$(date +%F_%H).dump"
    docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" -Fc --data-only \
      --table=customers --table=orders --table=audit_logs > "$out.tmp"
    mv "$out.tmp" "$out"
    log "增量备份完成：$out（$(du -h "$out" | cut -f1)）"
    ;;
  check)
    BACKUP_DIR="$BACKUP_DIR" WAL_DIR="$WAL_DIR" bash "$CHECK_SH"
    ;;
  *)
    echo "用法：$0 [daily|hourly|check]" >&2
    exit 2
    ;;
esac
