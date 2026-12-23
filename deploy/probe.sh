#!/usr/bin/env bash
# 拨测脚本（P9）：每分钟探活，连续 3 次失败 → 企业微信机器人告警。
# 用 systemd timer 或 crontab 每分钟执行：deploy/probe.sh
# 环境变量：RA_WEB_PORT、WECOM_WEBHOOK_URL、PROBE_STATE_FILE
set -uo pipefail

cd "$(dirname "$0")/.."
PORT="${RA_WEB_PORT:-8000}"
URL="http://127.0.0.1:${PORT}/api/v1/ops/health"
STATE_FILE="${PROBE_STATE_FILE:-deploy/.probe_fail_count}"
WECOM="${WECOM_WEBHOOK_URL:-${RA_WECOM_WEBHOOK_URL:-}}"

count=0
[[ -f "$STATE_FILE" ]] && count=$(cat "$STATE_FILE" 2>/dev/null || echo 0)

if curl -fsS --max-time 5 "$URL" >/dev/null 2>&1; then
  if (( count >= 3 )); then
    echo "[$(date '+%F %T')] 拨测恢复（此前连续失败 $count 次）"
  fi
  echo 0 > "$STATE_FILE"
  exit 0
fi

count=$((count + 1))
echo "$count" > "$STATE_FILE"
echo "[$(date '+%F %T')] 拨测失败（连续 $count 次）"

if (( count == 3 )); then
  MSG="🚨 餐饮智能体拨测连续 3 次失败：$URL（主机 $(hostname)）"
  if [[ -n "$WECOM" ]]; then
    curl -fsS --max-time 5 -X POST "$WECOM" \
      -H 'Content-Type: application/json' \
      -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"$MSG\"}}" >/dev/null 2>&1 \
      && echo "已推送企微告警" || echo "企微告警推送失败"
  else
    echo "（未配置 WECOM_WEBHOOK_URL，仅本地记录）"
  fi
fi
exit 1
