#!/usr/bin/env bash
# 阿里云 ECS 一键发布脚本（本地与 GitHub Actions 共用）。
#
# 流程：git archive HEAD 同步代码 → 备份数据库/vars → 构建镜像 → alembic 迁移
#       → 切换 app-web/app-worker → 健康检查（失败自动回滚到上一镜像）。
#
# 用法：
#   deploy/deploy-ecs.sh              # 发布当前 git HEAD（未提交改动不会上线）
#   TAG=prod-20270102-abc1234 deploy/deploy-ecs.sh
#   DRY_RUN=1 deploy/deploy-ecs.sh    # 仅打印步骤，不改动服务器
#
# 环境变量（默认值即当前生产配置，均可覆盖）：
#   ECS_HOST=47.98.35.86   ECS_USER=root   ECS_PORT=22
#   ECS_SSH_KEY=$HOME/.ssh/aliyun_ecs
#   ECS_DIR=/opt/restaurant-agent
#   ECS_PUBLIC_URL=https://restaurant.opcopcos.cn
#   PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/   # 仅 ECS 构建使用
#   NPM_REGISTRY=https://registry.npmmirror.com             # 仅 ECS 构建使用
#   PIP_INDEX_URL_FALLBACK=https://pypi.tuna.tsinghua.edu.cn/simple  # 主源失败/超时自动切换
#   NPM_REGISTRY_FALLBACK=https://registry.npmjs.org                 # 主源失败/超时自动切换
#   BUILD_TIMEOUT_SEC=900  # 单次镜像构建超时（秒），超时视作失败并切换备用源
#   KEEP_IMAGES=3          # 发布成功后保留最近 N 个镜像（含回滚用旧镜像）
set -euo pipefail

cd "$(dirname "$0")/.."

ECS_HOST="${ECS_HOST:-47.98.35.86}"
ECS_USER="${ECS_USER:-root}"
ECS_PORT="${ECS_PORT:-22}"
ECS_SSH_KEY="${ECS_SSH_KEY:-$HOME/.ssh/aliyun_ecs}"
# 环境变量里的 ~ 不会自动展开（如 CI 传 ~/.ssh/ecs_deploy），这里显式展开
case "$ECS_SSH_KEY" in
  "~/"*) ECS_SSH_KEY="${HOME}/${ECS_SSH_KEY#\~/}" ;;
esac
ECS_DIR="${ECS_DIR:-/opt/restaurant-agent}"
ECS_PUBLIC_URL="${ECS_PUBLIC_URL:-https://restaurant.opcopcos.cn}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}"
NPM_REGISTRY="${NPM_REGISTRY:-https://registry.npmmirror.com}"
PIP_INDEX_URL_FALLBACK="${PIP_INDEX_URL_FALLBACK:-https://pypi.tuna.tsinghua.edu.cn/simple}"
NPM_REGISTRY_FALLBACK="${NPM_REGISTRY_FALLBACK:-https://registry.npmjs.org}"
BUILD_TIMEOUT_SEC="${BUILD_TIMEOUT_SEC:-900}"
KEEP_IMAGES="${KEEP_IMAGES:-3}"
DRY_RUN="${DRY_RUN:-0}"

TAG="${TAG:-prod-$(date +%Y%m%d)-$(git rev-parse --short HEAD)}"
SSH_OPTS=(-i "$ECS_SSH_KEY" -p "$ECS_PORT" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)

log() { printf '\033[1;36m[deploy-ecs]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[deploy-ecs] %s\033[0m\n' "$*" >&2; exit 1; }

remote() {
  ssh "${SSH_OPTS[@]}" "${ECS_USER}@${ECS_HOST}" "$@"
}

[ -f "$ECS_SSH_KEY" ] || fail "SSH 私钥不存在：$ECS_SSH_KEY"
git rev-parse --git-dir >/dev/null 2>&1 || fail "请在 git 仓库内执行（需要 git archive HEAD）"

log "目标：${ECS_USER}@${ECS_HOST}:${ECS_DIR}  镜像标签：${TAG}  公网：${ECS_PUBLIC_URL}"

if [ "$DRY_RUN" = "1" ]; then
  log "DRY_RUN=1：将执行以下步骤（不实际改动服务器）"
  log "1) git archive HEAD | ssh tar -x -C ${ECS_DIR}"
  log "2) 备份 DB → backups/pre_deploy_${TAG}.dump 与 vars-prod.${TAG}.bak"
  log "3) docker build（超时 ${BUILD_TIMEOUT_SEC}s；主源 PIP=${PIP_INDEX_URL} NPM=${NPM_REGISTRY}，失败自动切换备用源 PIP=${PIP_INDEX_URL_FALLBACK} NPM=${NPM_REGISTRY_FALLBACK}）-t restaurant-agent:${TAG} ."
  log "4) TAG=${TAG} ./ra-compose.sh run --rm --no-deps [-e RA_DATABASE_URL=\$RA_MIGRATION_DATABASE_URL] --entrypoint sh app-web -c 'cd /app && alembic upgrade head'（配置迁移专用账号时使用 dba_ddl）"
  log "5) TAG=${TAG} ./ra-compose.sh up -d --no-build --no-deps app-web app-worker"
  log "6) 更新 vars-prod 的 TAG → 健康检查 ${ECS_PUBLIC_URL}/api/v1/health（失败自动回滚）"
  exit 0
fi

# 1. 同步 git HEAD 到服务器（仅覆盖 git 跟踪文件；服务器私有 compose/vars/backups 不受影响）
log "1/6 同步代码（git archive HEAD）..."
git archive HEAD | remote "mkdir -p '${ECS_DIR}' && tar -x -C '${ECS_DIR}'"

# 2. 备份（DB 逻辑备份 + vars-prod）
log "2/6 备份数据库与生产变量..."
OLD_TAG="$(remote "cd '${ECS_DIR}' && grep -E '^TAG=' vars-prod | cut -d= -f2 | tr -d '\r'")"
[ -n "$OLD_TAG" ] || OLD_TAG="prod"
remote "cd '${ECS_DIR}' && mkdir -p backups \
  && docker exec ra-postgres pg_dump -U ra -d restaurant_agent -Fc > backups/pre_deploy_${TAG}.dump \
  && cp -p vars-prod backups/vars-prod.${TAG}.bak \
  && ls -lh backups/pre_deploy_${TAG}.dump | awk '{print \"  备份：\" \$5, \$9}'"
log "   上一版本镜像：${OLD_TAG}"

# 3. 构建镜像（单次构建，web/worker 共用；主镜像源失败/超时自动切换备用源重试）
build_once() {
  local pip_url="$1" npm_url="$2"
  remote "cd '${ECS_DIR}' && timeout ${BUILD_TIMEOUT_SEC}s docker build --progress=plain -f deploy/Dockerfile \
    --build-arg PIP_INDEX_URL='${pip_url}' \
    --build-arg NPM_REGISTRY='${npm_url}' \
    --build-arg PIP_DEFAULT_TIMEOUT=60 \
    --build-arg PIP_RETRIES=5 \
    -t 'restaurant-agent:${TAG}' . > ra-build.log 2>&1"
}
log "3/6 构建镜像 restaurant-agent:${TAG}（超时 ${BUILD_TIMEOUT_SEC}s，主源失败自动切换备用源）..."
if ! build_once "${PIP_INDEX_URL}" "${NPM_REGISTRY}"; then
  log "   主镜像源构建失败/超时，切换备用源重试（PIP=${PIP_INDEX_URL_FALLBACK} NPM=${NPM_REGISTRY_FALLBACK}）..."
  remote "cd '${ECS_DIR}' && tail -15 ra-build.log" || true
  if ! build_once "${PIP_INDEX_URL_FALLBACK}" "${NPM_REGISTRY_FALLBACK}"; then
    remote "cd '${ECS_DIR}' && tail -30 ra-build.log" || true
    fail "镜像构建失败（主/备镜像源均失败），线上旧容器 ${OLD_TAG} 未切换"
  fi
fi
remote "cd '${ECS_DIR}' && tail -2 ra-build.log"

# 4. 数据库迁移（容器内执行 alembic，事务化 DDL，幂等；优先使用 RA_MIGRATION_DATABASE_URL=dba_ddl）
log "4/6 执行数据库迁移..."
remote "cd '${ECS_DIR}' && MIG_URL=\$(sed -n 's/^RA_MIGRATION_DATABASE_URL=//p' vars-prod | tr -d '\r') \
  && if [ -n \"\$MIG_URL\" ]; then \
    TAG='${TAG}' ./ra-compose.sh run --rm --no-deps -e RA_DATABASE_URL=\"\$MIG_URL\" --entrypoint sh app-web -c 'cd /app && alembic upgrade head'; \
  else \
    TAG='${TAG}' ./ra-compose.sh run --rm --no-deps --entrypoint sh app-web -c 'cd /app && alembic upgrade head'; \
  fi"

# 5. 切换容器（仅 app-web / app-worker；失败自动回滚上一镜像）
SWITCHED=0
rollback() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ "$SWITCHED" = "1" ]; then
    printf '\033[1;31m[deploy-ecs] 发布失败，自动回滚到 %s ...\033[0m\n' "$OLD_TAG" >&2
    remote "cd '${ECS_DIR}' && TAG='${OLD_TAG}' ./ra-compose.sh up -d --no-build --no-deps app-web app-worker" || true
    remote "cd '${ECS_DIR}' && sed -i 's|^TAG=.*|TAG=${OLD_TAG}|' vars-prod" || true
    sleep 5
    if curl -fsS --max-time 10 "${ECS_PUBLIC_URL}/api/v1/health" >/dev/null 2>&1; then
      echo "已回滚到 ${OLD_TAG} 且健康检查通过；数据库备份：${ECS_DIR}/backups/pre_deploy_${TAG}.dump" >&2
    else
      echo "回滚后健康检查仍失败，请人工介入（备份：${ECS_DIR}/backups/pre_deploy_${TAG}.dump）" >&2
    fi
  fi
  exit "$rc"
}
trap rollback EXIT

log "5/6 切换 app-web / app-worker 到新镜像..."
SWITCHED=1
remote "cd '${ECS_DIR}' && TAG='${TAG}' ./ra-compose.sh up -d --no-build --no-deps app-web app-worker"

# 6. 健康检查（容器 healthy + 公网 /api/v1/health）
log "6/6 健康检查（最长 120s）..."
healthy=0
for _ in $(seq 1 40); do
  if curl -fsS --max-time 8 "${ECS_PUBLIC_URL}/api/v1/health" 2>/dev/null | grep -q '"ok"' \
     && remote "docker ps --format '{{.Names}}={{.Status}}' | grep -E '^ra-(web|worker)=.*\(healthy\)' | wc -l | grep -qx 2" 2>/dev/null; then
    healthy=1
    break
  fi
  sleep 3
done
if [ "$healthy" != "1" ]; then
  remote "docker logs --tail 20 ra-web 2>&1 | tail -20" || true
  fail "健康检查超时（120s）"
fi
SWITCHED=0
trap - EXIT

# 更新 vars-prod 的 TAG，保证后续手动 up -d 仍使用新版本
remote "cd '${ECS_DIR}' && sed -i 's|^TAG=.*|TAG=${TAG}|' vars-prod && grep -E '^TAG=' vars-prod"

# 清理旧镜像（保留最近 KEEP_IMAGES 个，且不删除当前/回滚版本）
if [ "${KEEP_IMAGES}" -gt 1 ]; then
  remote "docker images restaurant-agent --format '{{.Tag}}|{{.CreatedAt}}' | grep -vE '^(<none>|prod)\\|' | sort -t'|' -k2 -r | awk -F'|' '{print \$1}' | tail -n +$((KEEP_IMAGES + 1)) | grep -vxE '${TAG}|${OLD_TAG}' | xargs -r -I{} docker rmi 'restaurant-agent:{}' >/dev/null 2>&1 || true"
fi

log "发布完成 ✅  镜像=${TAG}  旧版本=${OLD_TAG}（保留可回滚）"
log "健康检查：$(curl -fsS --max-time 8 "${ECS_PUBLIC_URL}/api/v1/health")"
log "数据库备份：${ECS_DIR}/backups/pre_deploy_${TAG}.dump"
