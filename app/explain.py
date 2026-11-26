"""解析 EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 的结果。"""
from __future__ import annotations

import json
import re
from typing import Any

#: 通用计划的表达式里保留 $1/$2 参数符号；自定义计划会把绑定值替换成常量。
_PARAM_RE = re.compile(r"\$\d+")

SCAN_KIND_ZH = {
    "Seq Scan": "顺序扫描",
    "Index Scan": "索引扫描",
    "Index Only Scan": "仅索引扫描",
    "Bitmap Heap Scan": "位图堆扫描",
    "Bitmap Index Scan": "位图索引扫描",
}

#: 表扫描节点的优先级（用于“主要扫描方式”）
_TABLE_SCAN_PRIORITY = [
    "Seq Scan",
    "Bitmap Heap Scan",
    "Index Scan",
    "Index Only Scan",
]


def _walk(node: dict[str, Any]):
    yield node
    for child in node.get("Plans") or []:
        yield from _walk(child)


def detect_plan_kind(plan: dict[str, Any]) -> str:
    """返回 ``generic`` / ``custom`` / ``unknown``。

    PostgreSQL 不直接在 EXPLAIN 里打印 “Generic/Custom Plan” 字样，
    但通用计划的条件中保留 ``$1``，自定义计划会内联绑定常量，
    这是稳定可观察的判别信号。
    """
    try:
        text = json.dumps(plan, ensure_ascii=False)
    except (TypeError, ValueError):
        return "unknown"
    return "generic" if _PARAM_RE.search(text) else "custom"


def parse_explain(payload: Any) -> dict[str, Any]:
    """把 EXPLAIN JSON 解析成页面需要的指标。

    共享块访问量 = Shared Hit Blocks + Shared Read Blocks（命中 + 读取）。
    顶层 Plan 节点的缓冲区计数是整个执行器的累计值，
    与文本输出最外层的 ``Buffers: shared hit=.. read=..`` 一致。
    """
    if isinstance(payload, str):
        payload = json.loads(payload)
    root = payload[0]
    plan = root["Plan"]

    hit = int(plan.get("Shared Hit Blocks") or 0)
    read = int(plan.get("Shared Read Blocks") or 0)

    scan_nodes: list[dict[str, Any]] = []
    for node in _walk(plan):
        node_type = node.get("Node Type", "")
        if "Scan" not in node_type:
            continue
        scan_nodes.append(
            {
                "node_type": node_type,
                "node_type_zh": SCAN_KIND_ZH.get(node_type, node_type),
                "relation": node.get("Relation Name"),
                "index_name": node.get("Index Name"),
                "actual_rows": int((node.get("Actual Rows") or 0)),
                "loops": int(node.get("Actual Loops") or 1),
                "shared_hit": int(node.get("Shared Hit Blocks") or 0),
                "shared_read": int(node.get("Shared Read Blocks") or 0),
                "filter": node.get("Filter"),
                "index_cond": node.get("Index Cond"),
                "recheck_cond": node.get("Recheck Cond"),
            }
        )

    primary: dict[str, Any] | None = None
    for wanted in _TABLE_SCAN_PRIORITY:
        primary = next((s for s in scan_nodes if s["node_type"] == wanted), None)
        if primary is not None:
            break
    if primary is None and scan_nodes:
        primary = scan_nodes[0]

    # 位图堆扫描时，把 Bitmap Index Scan 的索引名补充进来
    index_name = primary.get("index_name") if primary else None
    if not index_name and primary and primary["node_type"] == "Bitmap Heap Scan":
        bitmap_idx = next(
            (s for s in scan_nodes if s["node_type"] == "Bitmap Index Scan"), None
        )
        if bitmap_idx:
            index_name = bitmap_idx.get("index_name")

    scan_type = primary["node_type"] if primary else (plan.get("Node Type") or "Unknown")
    scan_type_zh = SCAN_KIND_ZH.get(scan_type, scan_type)

    return {
        "status": "ok",
        "plan_kind": detect_plan_kind(plan),
        "top_node": plan.get("Node Type"),
        "scan_type": scan_type,
        "scan_type_zh": scan_type_zh,
        "index_name": index_name,
        "actual_rows": int(plan.get("Actual Rows") or 0),
        "shared_hit": hit,
        "shared_read": read,
        "shared_blocks": hit + read,
        "execution_ms": round(float(root.get("Execution Time") or 0.0), 3),
        "planning_ms": round(float(root.get("Planning Time") or 0.0), 3),
        "scan_nodes": scan_nodes,
        "error": None,
        "sqlstate": None,
    }
