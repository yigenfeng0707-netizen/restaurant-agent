#!/bin/sh
# 模块化单体的进程入口：web（uvicorn）或 worker（APScheduler + 队列消费）。
# 方案 3.1：应用服务层与任务调度同进程族，单机双容器组。
set -e

case "$RA_PROCESS" in
  api)
    exec uvicorn app.main:app --host "${RA_HOST:-0.0.0.0}" --port "${RA_PORT:-8000}" --workers "${RA_WEB_WORKERS:-2}"
    ;;
  worker)
    exec python -m app.tasks.worker
    ;;
  *)
    echo "未知 RA_PROCESS=$RA_PROCESS（应为 api 或 worker）" >&2
    exit 1
    ;;
esac
