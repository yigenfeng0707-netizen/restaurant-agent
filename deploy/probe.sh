#!/usr/bin/env bash
# 拨测脚本（P9）：每分钟探活，连续 3 次失败 → 飞书/企业微信/通用 Webhook 告警。
# 用 systemd timer 或 crontab 每分钟执行：deploy/probe.sh
# 环境变量：RA_WEB_PORT、RA_WECOM_WEBHOOK_URL、RA_FEISHU_WEBHOOK_URL、
#           RA_FEISHU_WEBHOOK_SECRET（可选加签）、RA_ALERT_WEBHOOK_URL、PROBE_STATE_FILE
set -uo pipefail

cd "$(dirname "$0")/.."
PORT="${RA_WEB_PORT:-8000}"
URL="http://127.0.0.1:${PORT}/api/v1/ops/health"
STATE_FILE="${PROBE_STATE_FILE:-deploy/.probe_fail_count}"
WECOM="${WECOM_WEBHOOK_URL:-${RA_WECOM_WEBHOOK_URL:-}}"
FEISHU="${FEISHU_WEBHOOK_URL:-${RA_FEISHU_WEBHOOK_URL:-}}"
FEISHU_SECRET="${FEISHU_WEBHOOK_SECRET:-${RA_FEISHU_WEBHOOK_SECRET:-}}"
WEBHOOK="${ALERT_WEBHOOK_URL:-${RA_ALERT_WEBHOOK_URL:-}}"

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
  SENT=0
  if [[ -n "$WECOM" ]]; then
    curl -fsS --max-time 5 -X POST "$WECOM" \
      -H 'Content-Type: application/json' \
      -d "{\"msgtype\":\"text\",\"text\":{\"content\":\"$MSG\"}}" >/dev/null 2>&1 \
      && SENT=1 && echo "已推送企微告警" || echo "企微告警推送失败"
  fi
  if [[ -n "$FEISHU" ]]; then
    PAYLOAD=$(MSG="$MSG" FEISHU_SECRET="$FEISHU_SECRET" python3 - <<'PY'
import base64, hashlib, hmac, json, os, time

msg = os.environ["MSG"]
payload = {"msg_type": "text", "content": {"text": msg}}
secret = os.environ.get("FEISHU_SECRET", "")
if secret:
    ts = str(int(time.time()))
    sign = base64.b64encode(
        hmac.new(f"{ts}\n{secret}".encode(), digestmod=hashlib.sha256).digest()
    ).decode()
    payload["timestamp"] = ts
    payload["sign"] = sign
print(json.dumps(payload, ensure_ascii=False))
PY
)
    curl -fsS --max-time 5 -X POST "$FEISHU" \
      -H 'Content-Type: application/json' \
      -d "$PAYLOAD" >/dev/null 2>&1 \
      && SENT=1 && echo "已推送飞书告警" || echo "飞书告警推送失败"
  fi
  if [[ -n "$WEBHOOK" ]]; then
    PAYLOAD=$(MSG="$MSG" python3 - <<'PY'
import json, os, time
print(json.dumps({
    "source": "restaurant-agent-probe",
    "level": "严重",
    "title": "拨测连续 3 次失败",
    "detail": os.environ["MSG"],
    "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
}, ensure_ascii=False))
PY
)
    curl -fsS --max-time 5 -X POST "$WEBHOOK" \
      -H 'Content-Type: application/json' \
      -d "$PAYLOAD" >/dev/null 2>&1 \
      && SENT=1 && echo "已推送通用 Webhook 告警" || echo "通用 Webhook 告警推送失败"
  fi
  if (( SENT == 0 )); then
    echo "（未配置可用告警渠道或推送失败，仅本地记录）"
  fi
fi
exit 1
