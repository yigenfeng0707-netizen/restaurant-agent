#!/usr/bin/env bash
# 回滚脚本（spec 06 §2）：切回上一 TAG 并关闭灰度。
# 用法：deploy/rollback.sh [tag]     # 缺省回滚到 .release_state 记录的上一版本
set -euo pipefail

cd "$(dirname "$0")/.."
COMPOSE="docker compose -f deploy/docker-compose.yml"
STATE_FILE="deploy/.release_state"

TAG="${1:-}"
if [[ -z "$TAG" ]]; then
  if [[ -f "$STATE_FILE" ]]; then
    source "$STATE_FILE"
    TAG="${PREV_TAG:-}"
  fi
fi
if [[ -z "$TAG" ]]; then
  echo "用法: $0 <tag>（要回滚到的镜像 TAG）" >&2
  exit 1
fi

echo "== 回滚到 $TAG =="
# 关灰度 → 切镜像 → 重起 → 拨测
docker compose -f deploy/docker-compose.yml exec -T app-web \
  python -c "
import asyncio
from app.core.redis import get_redis
asyncio.run(get_redis().delete('ra:gray:enabled'))
print('灰度已关闭')
" 2>/dev/null || true

TAG="$TAG" $COMPOSE up -d --no-build

url="http://127.0.0.1:${RA_WEB_PORT:-8000}/api/v1/ops/health"
for i in $(seq 1 10); do
  if curl -fsS "$url" >/dev/null 2>&1; then
    echo "✅ 回滚完成，拨测通过（$TAG）"
    # 记录回滚事件
    echo "tag=$TAG" > "$STATE_FILE"
    echo "released_at=$(date +%s)" >> "$STATE_FILE"
    exit 0
  fi
  sleep 3
done
echo "❌ 回滚后拨测仍失败，需人工介入" >&2
exit 1
