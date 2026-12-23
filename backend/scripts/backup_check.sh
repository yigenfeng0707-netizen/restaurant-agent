#!/usr/bin/env bash
# 备份检查清单（spec 05 §10.2）。每日备份后由 cron/systemd timer 调用。
#
# 环境变量：
#   BACKUP_DIR        备份产物目录（默认 /var/backups/restaurant-agent）
#   BACKUP_FILE       今日全量备份文件名（默认取目录内最新 *.dump）
#   WAL_DIR           WAL 归档目录（默认 $BACKUP_DIR/wal）
#   DATABASE_URL      用于写 audit 事件（ra 用户需有写权限）
#
# 检查项：大小日环比 ±20%、WAL 归档延迟 <10min、SHA256 校验和、审计事件落库。
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/restaurant-agent}"
WAL_DIR="${WAL_DIR:-$BACKUP_DIR/wal}"
TOLERANCE=0.20
FAIL=0

log() { echo "[$(date '+%F %T')] $*"; }
fail() { log "FAIL: $*"; FAIL=1; }

# 0. 定位今日备份文件
if [[ -z "${BACKUP_FILE:-}" ]]; then
  BACKUP_FILE=$(ls -t "$BACKUP_DIR"/*.dump 2>/dev/null | head -1 || true)
fi
if [[ -z "$BACKUP_FILE" || ! -f "$BACKUP_FILE" ]]; then
  fail "未找到全量备份文件（$BACKUP_DIR/*.dump）"
else
  log "备份文件: $BACKUP_FILE"

  # 1. 大小日环比 ±20%
  SIZE=$(stat -f%z "$BACKUP_FILE" 2>/dev/null || stat -c%s "$BACKUP_FILE")
  YESTERDAY=$(ls -t "$BACKUP_DIR"/*.dump 2>/dev/null | sed -n '2p')
  if [[ -n "$YESTERDAY" ]]; then
    YSIZE=$(stat -f%z "$YESTERDAY" 2>/dev/null || stat -c%s "$YESTERDAY")
    if (( YSIZE > 0 )); then
      DEV=$(python3 -c "print(abs($SIZE-$YSIZE)/$YSIZE)")
      if python3 -c "exit(0 if $DEV <= $TOLERANCE else 1)"; then
        log "大小日环比 OK（偏差 $DEV）"
      else
        fail "备份大小日环比超 ±20%（偏差 $DEV）"
      fi
    fi
  else
    log "（无昨日备份可比，跳过大小环比）"
  fi

  # 2. SHA256 校验和（与同名 .sha256 比对；无则生成）
  if [[ -f "$BACKUP_FILE.sha256" ]]; then
    if shasum -a 256 -c "$BACKUP_FILE.sha256" >/dev/null 2>&1; then
      log "SHA256 校验 OK"
    else
      fail "SHA256 校验失败"
    fi
  else
    shasum -a 256 "$BACKUP_FILE" > "$BACKUP_FILE.sha256"
    log "生成校验和 $BACKUP_FILE.sha256"
  fi
fi

# 3. WAL 归档延迟 < 10 分钟
if [[ -d "$WAL_DIR" ]]; then
  LATEST=$(ls -t "$WAL_DIR" 2>/dev/null | head -1)
  if [[ -n "$LATEST" ]]; then
    AGE=$(( $(date +%s) - $(stat -f%m "$WAL_DIR/$LATEST" 2>/dev/null || stat -c%Y "$WAL_DIR/$LATEST") ))
    if (( AGE < 600 )); then
      log "WAL 归档延迟 OK（${AGE}s）"
    else
      fail "WAL 归档延迟 ${AGE}s ≥ 10min"
    fi
  else
    fail "WAL 目录为空"
  fi
else
  log "（无 WAL 目录，跳过；纯逻辑备份模式）"
fi

# 4. 备份完成事件写 audit（system 账户）
if [[ -n "${DATABASE_URL:-}" && "$FAIL" -eq 0 && -n "${BACKUP_FILE:-}" ]]; then
  python3 - <<PYEOF || fail "审计事件写入失败"
import asyncio, os, sys
sys.path.insert(0, os.environ.get("APP_ROOT", "."))
from app.service.audit import write_audit

async def main():
    await write_audit(
        action="backup.completed",
        resource="database",
        actor_type="system",
        detail={"file": "$BACKUP_FILE", "size": $SIZE},
    )

asyncio.run(main())
PYEOF
  log "审计事件已写入"
fi

if (( FAIL )); then
  log "备份检查未通过"
  exit 1
fi
log "备份检查全部通过"
