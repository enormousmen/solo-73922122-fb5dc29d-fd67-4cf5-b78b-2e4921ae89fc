FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py ./
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

EXPOSE 5000

# 轮次状态（含 PostgreSQL 长连接）在进程内存中，只能用 1 个 worker + 多线程。
# 入口脚本会 exec gunicorn，并允许用 PORT 覆盖监听端口（默认 5000）。
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
