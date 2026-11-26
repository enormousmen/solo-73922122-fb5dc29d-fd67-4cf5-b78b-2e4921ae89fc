"""gunicorn / flask 入口：``gunicorn -b 0.0.0.0:5000 wsgi:app``。

注意：轮次状态（含两条长连接）保存在进程内存中，因此 compose 中
只使用 1 个 gunicorn worker、多线程处理请求。
"""
from __future__ import annotations

import os

from app import create_app
from app.db import wait_for_database

if os.environ.get("WAIT_FOR_DB", "1") == "1":
    try:
        wait_for_database(timeout_seconds=int(os.environ.get("DB_WAIT_TIMEOUT", "60")))
    except Exception as exc:  # noqa: BLE001
        # 让进程仍然启动，/health 会报 database error；compose 的 restart 策略会重启
        print(f"[wsgi] wait_for_database failed: {exc}", flush=True)

app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", os.environ.get("WEB_PORT", "5000")))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
