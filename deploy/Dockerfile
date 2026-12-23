# ---- 基础镜像 ----
FROM python:3.12-slim AS builder

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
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

# 健康检查：api 暴露 /health；worker 无 HTTP 端口，用进程探活
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD test "$RA_PROCESS" = "worker" || curl -fsS "http://127.0.0.1:${RA_PORT:-8000}/health" || exit 1

EXPOSE 8000

# 入口脚本根据 RA_PROCESS 选择进程
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
