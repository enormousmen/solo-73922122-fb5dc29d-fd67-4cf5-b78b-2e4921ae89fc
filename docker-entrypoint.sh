#!/bin/sh
# 容器入口：用 1 个 gunicorn worker + 多线程运行（轮次长连接保存在进程内存中）。
set -e

PORT="${PORT:-5000}"
THREADS="${WEB_THREADS:-16}"

exec gunicorn \
  --workers 1 \
  --threads "${THREADS}" \
  --worker-class gthread \
  --bind "0.0.0.0:${PORT}" \
  --timeout 120 \
  --access-logfile - \
  wsgi:app
