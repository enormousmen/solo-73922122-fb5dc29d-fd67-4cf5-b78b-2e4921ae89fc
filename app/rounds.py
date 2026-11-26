"""重放轮次：两条长连接、同一已提交快照、两条复用的预备语句。

设计要点
--------
* 每个 Round 持有两条专用 psycopg 长连接：
    - default 连接：``plan_cache_mode=auto``（PostgreSQL 默认策略），
      只 PREPARE 一次 ``replay_default``，之后每步 EXECUTE 同一条预备语句；
    - custom 连接：``plan_cache_mode=force_custom_plan``，
      只 PREPARE 一次 ``replay_custom``，每步复用。
* 轮次开始时在 default 连接开启 REPEATABLE READ 只读事务并
  ``pg_export_snapshot()``，custom 连接 ``SET TRANSACTION SNAPSHOT``
  到同一个快照。因此整轮（含两组的每一步）读取同一个已提交快照；
  网页通过其它短连接补录并提交的包裹对本轮不可见。
* 每个站点输入对应一个 step，服务端用 ``next_index`` 保证每个输入只执行一次；
  客户端携带 step_no 重试时直接返回已记录结果，不会重复执行。
* 每组执行包在独立 SAVEPOINT 中，任何一步失败都记录数据库给出的原因，
  回滚到保存点后快照事务仍然有效，后续步骤可以继续；但整轮不再给比较结论。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Iterable

from psycopg import sql

from . import db
from .config import (
    MAX_SITES,
    PREPARE_CUSTOM_SQL,
    PREPARE_DEFAULT_SQL,
    REPLAY_SQL,
)
from .explain import parse_explain

DEFAULT_STATEMENT = "replay_default"
CUSTOM_STATEMENT = "replay_custom"


class RoundError(Exception):
    """:param http_status: 建议的 HTTP 状态码。"""

    http_status = 400

    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.message = message
        if http_status is not None:
            self.http_status = http_status


class RoundInitError(RoundError):
    http_status = 503


class RoundConflict(RoundError):
    http_status = 409


def normalize_sites(value: Any) -> list[str]:
    """把 JSON / 表单输入规整成保留重复值的字符串 token 列表。

    不在创建时做整数校验：非法站点号要作为“执行失败的一步”把数据库原因展示出来。
    """
    import re

    sep = re.compile(r"[,，;；\s、]+")
    tokens: list[str] = []

    def consume_scalar(item: Any) -> None:
        if item is None or isinstance(item, bool) or isinstance(item, (dict, list)):
            raise ValueError("站点号只能是整数或字符串")
        if isinstance(item, int):
            text = str(item)
        elif isinstance(item, float):
            text = str(int(item)) if item.is_integer() else str(item)
        else:
            text = str(item)
        for part in sep.split(text):
            part = part.strip()
            if part:
                if len(part) > 40:
                    raise ValueError("单个站点号长度不能超过 40 个字符")
                tokens.append(part)

    if value is None:
        return []
    if isinstance(value, str):
        consume_scalar(value)
    elif isinstance(value, Iterable):
        for item in value:
            consume_scalar(item)
    else:
        consume_scalar(value)
    return tokens


def _invalid_reason(exc: Exception) -> dict[str, Any]:
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) or str(exc).splitlines()[0]
    detail = getattr(diag, "message_detail", None)
    hint = getattr(diag, "message_hint", None)
    reason = primary
    if detail:
        reason = f"{reason}（{detail}）"
    return {
        "status": "error",
        "plan_kind": None,
        "top_node": None,
        "scan_type": None,
        "scan_type_zh": None,
        "index_name": None,
        "actual_rows": None,
        "shared_hit": None,
        "shared_read": None,
        "shared_blocks": None,
        "execution_ms": None,
        "planning_ms": None,
        "scan_nodes": [],
        "error": reason,
        "hint": hint,
        "sqlstate": getattr(exc, "sqlstate", None),
    }


class Round:
    def __init__(self, raw_sites: list[str], round_id: str | None = None):
        self.id = round_id or uuid.uuid4().hex[:12]
        self.raw_sites = list(raw_sites)
        self.total = len(self.raw_sites)
        self.steps: list[dict[str, Any]] = []
        self.has_failure = False
        self.created_at = time.time()
        self.lock = threading.RLock()

        self.snapshot_id: str | None = None
        self.snapshot_total: int | None = None
        self.default_pid: int | None = None
        self.custom_pid: int | None = None

        self._conn_default = None
        self._conn_custom = None
        self._init_connections()

    # ------------------------------------------------------------------ setup
    def _init_connections(self) -> None:
        try:
            d = db.connect()
            self._conn_default = d
            d.execute("SET max_parallel_workers_per_gather = 0")
            d.execute("SET jit = off")
            d.execute("SET plan_cache_mode = auto")
            d.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            self.snapshot_total = int(
                d.execute("SELECT count(*) FROM packages").fetchone()[0]
            )
            self.snapshot_id = d.execute("SELECT pg_export_snapshot()").fetchone()[0]
            self.default_pid = d.execute("SELECT pg_backend_pid()").fetchone()[0]
            d.execute(PREPARE_DEFAULT_SQL)

            k = db.connect()
            self._conn_custom = k
            k.execute("SET max_parallel_workers_per_gather = 0")
            k.execute("SET jit = off")
            k.execute("SET plan_cache_mode = force_custom_plan")
            k.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            k.execute(
                sql.SQL("SET TRANSACTION SNAPSHOT {}").format(
                    sql.Literal(self.snapshot_id)
                )
            )
            self.custom_pid = k.execute("SELECT pg_backend_pid()").fetchone()[0]
            k.execute(PREPARE_CUSTOM_SQL)
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise RoundInitError(f"初始化重放轮次失败：{exc}") from exc

    def close(self) -> None:
        for conn in (self._conn_default, self._conn_custom):
            if conn is None:
                continue
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._conn_default = None
        self._conn_custom = None

    # ----------------------------------------------------------------- steps
    def execute_step(
        self, step_no: int | None = None
    ) -> tuple[dict[str, Any], bool]:
        """执行下一步。

        :returns: (step_dict, replayed)；replayed=True 表示该步此前已执行，
                  本次直接返回历史结果，没有再次访问数据库。
        """
        with self.lock:
            done = len(self.steps)
            if step_no is not None:
                if step_no < 1 or step_no > self.total:
                    raise RoundConflict(f"步骤号必须在 1..{self.total} 之间", 404)
                if step_no <= done:
                    return self.steps[step_no - 1], True
                if step_no != done + 1:
                    raise RoundConflict(
                        f"必须按输入顺序逐步执行：下一步是第 {done + 1} 步"
                    )
            if done >= self.total:
                raise RoundConflict("本轮所有站点都已执行完，请开启新一轮")

            step = self._run_step(done + 1, self.raw_sites[done])
            self.steps.append(step)
            if step["status"] == "error":
                self.has_failure = True
            return step, False

    def run_all(self) -> None:
        with self.lock:
            while len(self.steps) < self.total:
                self.execute_step()

    def _run_group(
        self,
        conn: Any,
        statement: str,
        tag: str,
        step_no: int,
        raw_site: str,
    ) -> dict[str, Any]:
        savepoint = f"sp_{tag}_{step_no}"
        cur = conn.cursor()
        try:
            cur.execute(f"SAVEPOINT {savepoint}")
            cur.execute(
                sql.SQL(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE {}({})"
                ).format(sql.Identifier(statement), sql.Literal(raw_site))
            )
            payload = cur.fetchone()[0]
            cur.execute(f"RELEASE SAVEPOINT {savepoint}")
            return parse_explain(payload)
        except Exception as exc:  # noqa: BLE001 - 任何数据库失败都要展示原因
            reason = _invalid_reason(exc)
            try:
                cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            except Exception:  # noqa: BLE001 - 连接可能已不可用
                reason["error"] = (
                    f"{reason['error']}（且无法回滚到保存点，轮次连接可能已断开）"
                )
            return reason
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_step(self, step_no: int, raw_site: str) -> dict[str, Any]:
        default_result = self._run_group(
            self._conn_default, DEFAULT_STATEMENT, "d", step_no, raw_site
        )
        custom_result = self._run_group(
            self._conn_custom, CUSTOM_STATEMENT, "c", step_no, raw_site
        )

        site_value: int | None
        try:
            site_value = int(raw_site)
            input_valid = True
        except (TypeError, ValueError):
            site_value = None
            input_valid = False

        both_ok = default_result["status"] == "ok" and custom_result["status"] == "ok"
        default_more = bool(
            both_ok
            and default_result["shared_blocks"] > custom_result["shared_blocks"]
        )
        delta = (
            default_result["shared_blocks"] - custom_result["shared_blocks"]
            if both_ok
            else None
        )

        error = None
        if default_result["status"] == "error":
            error = f"默认组：{default_result['error']}"
        elif custom_result["status"] == "error":
            error = f"自定义组：{custom_result['error']}"

        return {
            "step_no": step_no,
            "site_raw": raw_site,
            "site_value": site_value,
            "input_valid": input_valid,
            "status": "error" if error else "ok",
            "error": error,
            "default": default_result,
            "custom": custom_result,
            "default_more_blocks": default_more,
            "block_difference": delta,
        }

    # ------------------------------------------------------------ conclusion
    def _conclusion(self) -> tuple[dict[str, Any] | None, str, str | None]:
        """返回 (conclusion, conclusion_state, conclusion_message)。"""
        done = len(self.steps)
        if self.has_failure:
            failed = next(s for s in self.steps if s["status"] == "error")
            message = (
                f"第 {failed['step_no']} 步执行失败：{failed['error']}。"
                "按照要求，整轮不给比较结论；已成功步骤的逐步指标仍如实展示。"
            )
            return None, "withheld", message
        if done < self.total:
            return (
                None,
                "pending",
                "轮次尚未执行完：全部步骤成功完成后才会给出整轮比较结论。",
            )

        ok_steps = self.steps
        generic_steps = [
            s["step_no"]
            for s in ok_steps
            if s["default"]["plan_kind"] == "generic"
        ]
        custom_default_steps = [
            s["step_no"]
            for s in ok_steps
            if s["default"]["plan_kind"] == "custom"
        ]
        marked = [s["step_no"] for s in ok_steps if s["default_more_blocks"]]
        first_generic = generic_steps[0] if generic_steps else None

        if marked:
            first_mark = marked[0]
            marked_steps_data = [s for s in ok_steps if s["default_more_blocks"]]
            avg_delta = round(
                sum(s["block_difference"] for s in marked_steps_data) / len(marked)
            )
            custom_text = "、".join(map(str, custom_default_steps)) or "无"
            summary = (
                "默认预备语句前 5 次执行使用参数相关的自定义计划"
                f"（本轮默认组使用自定义计划的步骤：{custom_text}）；"
                + (
                    f"第 {first_generic} 次起切换为通用计划，"
                    if first_generic
                    else "本轮未切换到通用计划，"
                )
                + f"在第 {('、'.join(map(str, marked)))} 步中，"
                f"默认组比强制自定义组多访问共享块（命中+读取），"
                f"共 {len(marked)} 步，平均每步多约 {avg_delta} 块，"
                f"首个差异步骤为第 {first_mark} 步。"
            )
        else:
            summary = (
                "本轮全部成功，但没有任何一步出现“默认组共享块访问量高于"
                "强制自定义组”。可以改用页面提供的演示序列"
                "（先重复 5 次热站 1，再执行冷站 10）观察计划固化后的差异。"
            )

        return (
            {
                "available": True,
                "custom_default_steps": custom_default_steps,
                "generic_default_steps": generic_steps,
                "first_generic_step": first_generic,
                "marked_step_numbers": marked,
                "marked_count": len(marked),
                "summary": summary,
            },
            "ready",
            summary,
        )

    # ------------------------------------------------------------------- dto
    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            done = len(self.steps)
            if done == 0:
                state = "ready"
            elif done < self.total:
                state = "running"
            else:
                state = "done"
            finished = done >= self.total
            if not finished:
                outcome = None
            else:
                outcome = "has_error" if self.has_failure else "all_ok"
            conclusion, conclusion_state, message = self._conclusion()
            return {
                "id": self.id,
                "max_sites": MAX_SITES,
                "total": self.total,
                "executed_count": done,
                "next_step": done + 1 if done < self.total else None,
                "state": state,
                "finished": finished,
                "outcome": outcome,
                "has_failure": self.has_failure,
                "sites": [
                    {
                        "position": i + 1,
                        "raw": raw,
                        "site_value": _try_int(raw),
                        "input_valid": _try_int(raw) is not None,
                    }
                    for i, raw in enumerate(self.raw_sites)
                ],
                "steps": list(self.steps),
                "snapshot_id": self.snapshot_id,
                "snapshot_total": self.snapshot_total,
                "sql": REPLAY_SQL,
                "groups": {
                    "default": {
                        "prepared_statement": DEFAULT_STATEMENT,
                        "plan_cache_mode": "auto（PostgreSQL 默认策略）",
                        "backend_pid": self.default_pid,
                        "long_lived_connection": True,
                    },
                    "custom": {
                        "prepared_statement": CUSTOM_STATEMENT,
                        "plan_cache_mode": "force_custom_plan（强制自定义计划）",
                        "backend_pid": self.custom_pid,
                        "long_lived_connection": True,
                    },
                },
                "conclusion": conclusion,
                "conclusion_state": conclusion_state,
                "conclusion_message": message,
                "created_at": self.created_at,
            }


def _try_int(raw: str) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


class RoundManager:
    def __init__(self, max_rounds: int = 60):
        self._rounds: dict[str, Round] = {}
        self._lock = threading.Lock()
        self.max_rounds = max_rounds

    def create(self, raw_sites: list[str]) -> Round:
        round_obj = Round(raw_sites)
        with self._lock:
            self._rounds[round_obj.id] = round_obj
            self._evict_locked()
        return round_obj

    def get(self, round_id: str) -> Round | None:
        return self._rounds.get(round_id)

    def reset(self, round_id: str) -> Round:
        with self._lock:
            old = self._rounds.get(round_id)
            if old is None:
                raise RoundError("轮次不存在", 404)
            tokens = list(old.raw_sites)
            old.close()
            new_round = Round(tokens, round_id=round_id)
            self._rounds[round_id] = new_round
            return new_round

    def delete(self, round_id: str) -> None:
        with self._lock:
            old = self._rounds.pop(round_id, None)
        if old:
            old.close()

    def _evict_locked(self) -> None:
        if len(self._rounds) <= self.max_rounds:
            return
        oldest_ids = sorted(
            self._rounds, key=lambda rid: self._rounds[rid].created_at
        )[: len(self._rounds) - self.max_rounds]
        for rid in oldest_ids:
            old = self._rounds.pop(rid, None)
            if old:
                old.close()


manager = RoundManager()
