"""配置：全部来自环境变量，docker-compose 已给出可直接运行的默认值。"""
from __future__ import annotations

import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


#: 单轮最多站点数（需求明确为至多 12 个）
MAX_SITES = 12

#: PostgreSQL 预备语句 auto 模式下，前 N 次一定使用自定义计划，第 N+1 次起才可能固化通用计划
CUSTOM_PLAN_WARMUP = 5

#: 一键填入的演示序列：5 次热站“预热” + 7 次冷站（允许重复）
PRESET_SEQUENCE = [1, 1, 1, 1, 1, 10, 10, 10, 10, 10, 10, 10]

#: 页面上额外提供的探索站点（不影响主演示序列）
EXPLORE_SITES = [
    {"site_no": 1, "label": "1 · 热站（200000 待分拣）"},
    {"site_no": 10, "label": "10 · 冷站（12 待分拣）"},
    {"site_no": 11, "label": "11 · 新站（0 包裹）"},
    {"site_no": 999, "label": "999 · 不存在站点"},
]

REPLAY_SQL = (
    "SELECT id, package_no, site_no, status, weight_kg, sender, created_at "
    "FROM packages "
    "WHERE site_no = $1 AND status = 'pending'"
)

PREPARE_DEFAULT_SQL = f"PREPARE replay_default(integer) AS {REPLAY_SQL}"
PREPARE_CUSTOM_SQL = f"PREPARE replay_custom(integer) AS {REPLAY_SQL}"


def db_kwargs() -> dict:
    """psycopg.connect 使用的连接参数。"""
    return {
        "host": os.environ.get("PGHOST", "db"),
        "port": _int("PGPORT", 5432),
        "dbname": os.environ.get("PGDATABASE", os.environ.get("POSTGRES_DB", "sortlab")),
        "user": os.environ.get("PGUSER", os.environ.get("POSTGRES_USER", "sortlab")),
        "password": os.environ.get("PGPASSWORD", os.environ.get("POSTGRES_PASSWORD", "sortlab")),
        "connect_timeout": _int("PGCONNECT_TIMEOUT", 5),
    }


WEB_PORT = _int("PORT", _int("WEB_PORT", 5000))
