# ---- 管理后台 SPA 构建（React + Vite + TS，spec 07）----
FROM node:22-alpine AS admin-builder
# 构建期可切换 npm 镜像（国内 ECS 用 npmmirror 加速）与网络重试参数
ARG NPM_REGISTRY=https://registry.npmjs.org
ARG NPM_FETCH_TIMEOUT=60000
ARG NPM_FETCH_RETRIES=3
WORKDIR /admin-web
COPY admin-web/package*.json ./
RUN npm config set registry "${NPM_REGISTRY}" \
    && npm config set fetch-timeout "${NPM_FETCH_TIMEOUT}" \
    && npm config set fetch-retries "${NPM_FETCH_RETRIES}" \
    && npm ci --no-audit --no-fund
COPY admin-web/ ./
RUN npm run build


# ---- 基础镜像 ----
FROM python:3.12-slim AS builder

# 构建期可切换 PyPI 镜像（国内 ECS 用阿里云镜像加速）与超时/重试参数
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_DEFAULT_TIMEOUT=60
ARG PIP_RETRIES=5
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} PIP_DEFAULT_TIMEOUT=${PIP_DEFAULT_TIMEOUT} PIP_RETRIES=${PIP_RETRIES}
WORKDIR /build

COPY backend/pyproject.toml ./
COPY backend/app ./app
RUN python -m pip install --upgrade pip \
    && pip wheel --wheel-dir /wheels .


# ---- 运行镜像（web 与 worker 共用） ----
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# 容器内可执行入口：api（uvicorn） 或 worker（APScheduler+队列消费）
ENV RA_PROCESS=api

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /wheels /wheels
RUN pip install --no-index --find-links=/wheels restaurant-agent-backend \
    && rm -rf /wheels

COPY backend/ ./
# 管理后台 SPA dist（/admin/）；旧单页保留在 /admin-legacy/ 一个发布周期
COPY --from=admin-builder /admin-web/dist ./static/admin

# 健康检查：api 暴露 /health；worker 无 HTTP 端口，用进程探活
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD test "$RA_PROCESS" = "worker" || curl -fsS "http://127.0.0.1:${RA_PORT:-8000}/health" || exit 1

EXPOSE 8000

# 入口脚本根据 RA_PROCESS 选择进程
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
