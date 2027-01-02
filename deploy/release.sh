#!/usr/bin/env bash
# 发布脚本（spec 06 §2 / P9）：发布窗口守卫 + 灰度（10%→24h→全量）+ 回滚入口。
#
# 说明：生产 ECS（https://restaurant.opcopcos.cn）的自动/手动发布请使用 deploy/deploy-ecs.sh
#       （含 DB 备份、镜像构建源回退、迁移、健康检查与失败自动回滚）；本脚本用于本地/预发
#       compose 环境的发布窗口守卫与灰度演练。RELEASE_SKIP_WINDOW=1 可跳过窗口守卫（演练用）。
#
# 用法：
#   deploy/release.sh <tag>        # 阶段 1：构建 + 起容器 + 拨测 + 开灰度
#   deploy/release.sh full <tag>   # 阶段 2：灰度观察 ≥24h 无告警后全量
#   deploy/release.sh status       # 查看当前发布状态
#
# 发布窗口：仅周二/周四 10:00-17:00（spec 05 §11 发布守卫）。
set -euo pipefail

cd "$(dirname "$0")/.."
COMPOSE="docker compose -f deploy/docker-compose.yml"
STATE_FILE="deploy/.release_state"
GRAY_HOURS=24

now_weekday=$(date +%u)   # 1=周一 ... 7=周日
now_hour=$(date +%H)

guard_window() {
  if [[ "${RELEASE_SKIP_WINDOW:-0}" == "1" ]]; then
    echo "⚠️ RELEASE_SKIP_WINDOW=1：跳过发布窗口守卫（仅限演练/紧急发布）"
    return 0
  fi
  if [[ "$now_weekday" != "2" && "$now_weekday" != "4" ]]; then
    echo "⛔ 发布窗口守卫：仅周二/周四可发布（今天周$now_weekday）。紧急发布请 deploy/release.sh force <tag>" >&2
    exit 1
  fi
  if (( now_hour < 10 || now_hour >= 17 )); then
    echo "⛔ 发布窗口守卫：仅 10:00-17:00 可发布（现在 $now_hour 点）" >&2
    exit 1
  fi
}

probe() {
  local url="http://127.0.0.1:${RA_WEB_PORT:-8000}/api/v1/ops/health"
  for i in $(seq 1 10); do
    if curl -fsS "$url" >/dev/null 2>&1; then
      echo "✅ 拨测通过"
      return 0
    fi
    sleep 3
  done
  echo "❌ 拨测连续 10 次失败" >&2
  return 1
}

gray_on() {
  # 打开灰度（Redis 标记 + 种子门店 10% 逻辑灰度，见 ops /gray/on）
  docker compose -f deploy/docker-compose.yml exec -T app-web \
    python -c "
import asyncio
from app.core.redis import get_redis
asyncio.run(get_redis().set('ra:gray:enabled', '1', ex=7*86400))
print('灰度已开启（10% 种子门店）')
" || echo "⚠️ 灰度开启失败（继续但需人工确认）"
}

gray_off() {
  docker compose -f deploy/docker-compose.yml exec -T app-web \
    python -c "
import asyncio
from app.core.redis import get_redis
asyncio.run(get_redis().delete('ra:gray:enabled'))
print('灰度已关闭（全量）')
" || echo "⚠️ 灰度关闭失败（需人工确认）"
}

case "${1:-}" in
  force)
    TAG="$2"
    guard_window || true  # 紧急发布跳过窗口守卫但记录
    ;;
  full)
    TAG="$2"
    if [[ ! -f "$STATE_FILE" ]]; then
      echo "❌ 无进行中的发布（先执行 release.sh <tag>）" >&2
      exit 1
    fi
    source "$STATE_FILE"
    elapsed_h=$(( ( $(date +%s) - RELEASED_AT ) / 3600 ))
    if (( elapsed_h < GRAY_HOURS )); then
      echo "⏳ 灰度观察期不足 ${GRAY_HOURS}h（已 ${elapsed_h}h），暂不全量" >&2
      exit 1
    fi
    gray_off
    echo "released_at=$(date +%s)" > "$STATE_FILE"
    echo "✅ 全量发布完成：$TAG"
    exit 0
    ;;
  status)
    if [[ -f "$STATE_FILE" ]]; then source "$STATE_FILE"; echo "进行中: $TAG（$(date -d @RELEASED_AT '+%F %T' 2>/dev/null || date -r RELEASED_AT '+%F %T' 2>/dev/null)）"; else echo "无进行中的发布"; fi
    exit 0
    ;;
  *)
    TAG="${1:-}"
    if [[ -z "$TAG" ]]; then
      echo "用法: $0 <tag> | $0 full <tag> | $0 force <tag> | $0 status" >&2
      exit 1
    fi
    guard_window
    ;;
esac

echo "== 发布 $TAG =="
TAG="$TAG" $COMPOSE build app-web app-worker
TAG="$TAG" $COMPOSE up -d

if ! probe; then
  echo "发布失败，执行回滚：deploy/rollback.sh" >&2
  exit 1
fi

gray_on
echo "released_at=$(date +%s)" > "$STATE_FILE"
echo "tag=$TAG" >> "$STATE_FILE"
echo "✅ 阶段 1 完成：灰度中（10% 种子门店），${GRAY_HOURS}h 后执行 $0 full $TAG 全量"
