"""数据库连接辅助。

重放轮次使用两条长连接（见 rounds.py）；补录包裹等普通操作使用短连接，
以保证补录内容立即提交、且不会污染重放轮次的已提交快照。
"""
from __future__ import annotations

import time
from typing import Any

import psycopg

from .config import db_kwargs


def connect(*, autocommit: bool = True, **overrides: Any) -> psycopg.Connection:
    kwargs = db_kwargs()
    kwargs.update(overrides)
    conn = psycopg.connect(**kwargs)
    conn.autocommit = autocommit
    return conn


def wait_for_database(timeout_seconds: int = 60, interval: float = 1.0) -> bool:
    """容器启动时等待 postgres 健康。"""
    deadline = time.time() + timeout_seconds
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            conn = connect(connect_timeout=3)
            conn.execute("SELECT 1").fetchone()
            conn.close()
            return True
        except Exception as exc:  # noqa: BLE001 - 启动等待需要吞掉所有连接错误
            last_error = exc
            time.sleep(interval)
    if last_error:
        raise last_error
    return False


def fetch_site_directory() -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT site_no, site_name, kind, note "
            "FROM site_directory ORDER BY site_no"
        ).fetchall()
        return [
            {"site_no": int(no), "site_name": name, "kind": kind, "note": note}
            for no, name, kind, note in rows
        ]
    finally:
        conn.close()


def live_package_info(recent_limit: int = 8) -> dict[str, Any]:
    """最新已提交数据（新连接 / 新快照），用于和重放快照对比。"""
    conn = connect()
    try:
        total = conn.execute("SELECT count(*) FROM packages").fetchone()[0]
        rows = conn.execute(
            "SELECT id, package_no, site_no, status, created_at "
            "FROM packages ORDER BY id DESC LIMIT %s",
            (recent_limit,),
        ).fetchall()
        recent = [
            {
                "id": int(r[0]),
                "package_no": r[1],
                "site_no": int(r[2]),
                "status": r[3],
                "created_at": r[4].isoformat() if r[4] else None,
            }
            for r in rows
        ]
        return {"live_total": int(total), "recent": recent}
    finally:
        conn.close()


def insert_package(site_no: int, sender: str | None = None) -> dict[str, Any]:
    """补录一件包裹并立即提交（独立短连接）。"""
    conn = connect()
    try:
        row = conn.execute(
            """
            INSERT INTO packages (package_no, site_no, status, weight_kg, sender)
            VALUES (
                'PKGW' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 12)),
                %s, 'pending',
                round((random() * 20 + 0.5)::numeric, 2),
                COALESCE(NULLIF(%s, ''), 'WEB-INTAKE')
            )
            RETURNING id, package_no, site_no, status, weight_kg, sender, created_at
            """,
            (site_no, sender),
        ).fetchone()
        return {
            "id": int(row[0]),
            "package_no": row[1],
            "site_no": int(row[2]),
            "status": row[3],
            "weight_kg": float(row[4]) if row[4] is not None else None,
            "sender": row[5],
            "created_at": row[6].isoformat() if row[6] else None,
        }
    finally:
        conn.close()
