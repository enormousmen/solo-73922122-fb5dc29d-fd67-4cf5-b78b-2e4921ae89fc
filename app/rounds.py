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

续接自定义组（``reconnect_custom``）
------------------------------------
强制自定义组的长连接可能在两步之间断开（如对端重启、被 ``pg_terminate_backend``
回收）。续接时：

* 默认组的连接、预备语句与已执行次数**原样保留**，已跑步骤仍可在历史中查询；
* 新会话在默认组事务仍然存活的前提下，重新 ``SET TRANSACTION SNAPSHOT`` 回
  轮次开始时导出的**同一份快照**并重新 PREPARE 同名预备语句，
  因此续接后两组仍读同一份快照，期间补录的包裹对两组都不可见；
* 新会话完整准备好之后才替换引用并释放旧会话；准备过程中任一步失败都会
  给出数据库原因、旧进度完全保留，可再次重试；
* 若默认组也已失去原会话（快照不再可用），无法重建同快照会话，
  接口返回 409，提示另开一轮；
* 轮次锁串行化所有操作：续接若碰上正在执行的步骤会等其结束，该步仍使用
  原来的两条连接，续接只影响下一步。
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

#: 组会话状态
STATE_READY = "ready"          # 会话正常可用
STATE_BROKEN = "broken"        # 会话已断开，等待续接（仅 custom 可续接）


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

        # 两条长连接及其会话元数据。custom 组支持断开后续接。
        self._conn_default = None
        self._conn_custom = None
        self.default_pid: int | None = None
        self.custom_pid: int | None = None
        self.default_state: str = STATE_READY
        self.custom_state: str = STATE_READY
        self.default_generation: int = 1
        self.custom_generation: int = 1
        self.custom_reconnect_count: int = 0
        # 续接 / 断连事件，供页面与 API 追溯（只保留最近 20 条）
        self.session_events: list[dict[str, Any]] = []

        self._init_connections()

    # ------------------------------------------------------------- internal
    def _record_event(self, kind: str, detail: str, **extra: Any) -> None:
        event = {
            "at": time.time(),
            "kind": kind,
            "detail": detail,
        }
        event.update(extra)
        self.session_events.append(event)
        del self.session_events[:-20]

    def _open_default_connection(self) -> Any:
        """建立默认组会话：只读 RR 事务 + 导出快照 + PREPARE。"""
        d = db.connect()
        d.execute("SET max_parallel_workers_per_gather = 0")
        d.execute("SET jit = off")
        d.execute("SET plan_cache_mode = auto")
        d.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if self.snapshot_total is None:
            self.snapshot_total = int(
                d.execute("SELECT count(*) FROM packages").fetchone()[0]
            )
        if self.snapshot_id is None:
            self.snapshot_id = d.execute(
                "SELECT pg_export_snapshot()"
            ).fetchone()[0]
        self.default_pid = d.execute("SELECT pg_backend_pid()").fetchone()[0]
        d.execute(PREPARE_DEFAULT_SQL)
        return d

    def _open_custom_connection(self) -> tuple[Any, int]:
        """建立自定义组会话：加入轮次共享快照 + PREPARE 同名预备语句。

        必须在默认组事务（快照持有者）仍然存活时调用。
        返回 ``(connection, backend_pid)``；准备过程不修改实例上的
        ``custom_pid``，只有续接成功、替换引用时才更新，保证准备失败后
        页面仍显示旧会话信息。
        """
        if not self.snapshot_id:
            raise RoundInitError("轮次快照不存在，无法续接自定义组")
        k = db.connect()
        k.execute("SET max_parallel_workers_per_gather = 0")
        k.execute("SET jit = off")
        k.execute("SET plan_cache_mode = force_custom_plan")
        k.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        k.execute(
            sql.SQL("SET TRANSACTION SNAPSHOT {}").format(
                sql.Literal(self.snapshot_id)
            )
        )
        pid = k.execute("SELECT pg_backend_pid()").fetchone()[0]
        k.execute(PREPARE_CUSTOM_SQL)
        return k, pid

    # ------------------------------------------------------------------ setup
    def _init_connections(self) -> None:
        try:
            self._conn_default = self._open_default_connection()
            try:
                self._conn_custom, self.custom_pid = self._open_custom_connection()
            except Exception:
                # 自定义组初始化失败时连带关闭默认组，整体重试由 manager 负责
                self._close_quietly(self._conn_default)
                self._conn_default = None
                raise
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise RoundInitError(f"初始化重放轮次失败：{exc}") from exc

    @staticmethod
    def _close_quietly(conn: Any) -> None:
        if conn is None:
            return
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        with self.lock:
            self._close_quietly(self._conn_default)
            self._close_quietly(self._conn_custom)
            self._conn_default = None
            self._conn_custom = None

    # ------------------------------------------------------- session health
    def _probe(self, conn: Any) -> bool:
        """轻量探测会话是否仍然可用（调用方持有锁）。"""
        if conn is None:
            return False
        try:
            conn.execute("SELECT 1").fetchone()
            return True
        except Exception:  # noqa: BLE001 - 任何异常都视为会话已失效
            return False

    def refresh_states(self) -> dict[str, str]:
        """探测两条长连接并更新状态，返回 ``{"default": ..., "custom": ...}``。"""
        with self.lock:
            if self.default_state != STATE_BROKEN and not self._probe(
                self._conn_default
            ):
                self.default_state = STATE_BROKEN
                self._record_event(
                    "default_broken", "默认组长连接探测失败，原会话已不可用"
                )
            if self.custom_state != STATE_BROKEN and not self._probe(
                self._conn_custom
            ):
                self.custom_state = STATE_BROKEN
                self._record_event(
                    "custom_broken", "强制自定义组长连接探测失败，等待续接"
                )
            return {
                "default": self.default_state,
                "custom": self.custom_state,
            }

    def mark_custom_broken(self, reason: str) -> None:
        """显式标记自定义组会话断开（演示用 pg_terminate_backend 后调用）。"""
        with self.lock:
            if self.custom_state == STATE_BROKEN:
                return
            self.custom_state = STATE_BROKEN
            self._record_event("custom_broken", reason)

    def terminate_custom_backend(self) -> dict[str, Any]:
        """通过另一条短连接终止自定义组后端，模拟长连接在两步之间断开。

        依赖 PostgreSQL 向目标后端发送 SIGTERM；若运行环境禁止信号
        （受限沙箱里 ``pg_terminate_backend`` 会返回 false 并在日志写
        "could not send signal ... Permission denied"），抛出冲突并提示
        改用 :meth:`force_close_custom` 之类的本地断连模拟。
        """
        with self.lock:
            if self.custom_state == STATE_BROKEN:
                raise RoundConflict("自定义组会话已经断开，请直接续接或重试")
            pid = self.custom_pid
            if not pid:
                raise RoundConflict("自定义组没有可用的后端 PID", 503)
            conn = db.connect()
            try:
                row = conn.execute(
                    "SELECT pg_terminate_backend(%s)", (pid,)
                ).fetchone()
                terminated = bool(row and row[0])
            finally:
                conn.close()
            if not terminated:
                raise RoundConflict(
                    "数据库未能终止自定义组后端（pg_terminate_backend 返回 false，"
                    "通常是当前运行环境禁止进程间信号）；无法用该方式模拟断连。",
                    503,
                )
            # 被终止的本地连接对象尽快释放，避免后续误用
            old = self._conn_custom
            self._conn_custom = None
            self._close_quietly(old)
            self.custom_state = STATE_BROKEN
            self._record_event(
                "custom_broken",
                f"演示：已终止自定义组后端进程 PID {pid}，长连接在两步之间断开",
                backend_pid=pid,
            )
            return {
                "terminated": terminated,
                "backend_pid": pid,
                "custom_state": self.custom_state,
            }

    def force_close_custom(self, reason: str | None = None) -> dict[str, Any]:
        """本地直接关闭自定义组连接，模拟长连接在两步之间断开。

        与 :meth:`terminate_custom_backend` 的服务端信号路径不同，这条路径
        不依赖 kill(2)，用于不允许进程信号的受限环境 / 自动化测试；
        Docker 演示仍走页面上的“模拟自定义组断连（终止后端）”。
        """
        with self.lock:
            if self.custom_state == STATE_BROKEN:
                raise RoundConflict("自定义组会话已经断开，请直接续接或重试")
            old_pid = self.custom_pid
            old = self._conn_custom
            self._conn_custom = None
            self._close_quietly(old)
            self.custom_state = STATE_BROKEN
            detail = reason or (
                f"自定义组长连接（PID {old_pid}）已在本地关闭，模拟两步之间断开"
            )
            self._record_event("custom_broken", detail, backend_pid=old_pid)
            return {
                "terminated": False,
                "backend_pid": old_pid,
                "custom_state": self.custom_state,
            }

    def force_close_default(self, reason: str | None = None) -> dict[str, Any]:
        """本地直接关闭默认组连接（模拟快照持有者丢失），仅供测试 / 演练。"""
        with self.lock:
            old_pid = self.default_pid
            old = self._conn_default
            self._conn_default = None
            self._close_quietly(old)
            self.default_state = STATE_BROKEN
            detail = reason or (
                f"默认组长连接（PID {old_pid}）已在本地关闭，共享快照随之失效"
            )
            self._record_event("default_broken", detail, backend_pid=old_pid)
            return {"backend_pid": old_pid, "default_state": self.default_state}

    # ----------------------------------------------------------- reconnect
    def reconnect_custom(self) -> dict[str, Any]:
        """续接强制自定义组：新建同快照会话，就绪后再替换并释放旧会话。

        :returns: 续接结果 dict（含新旧 PID、代际与事件）
        :raises RoundConflict: 默认组会话也失效 / 已跑完 / 当前会话仍正常等
        :raises RoundInitError: 新会话准备失败（旧进度保留，可重试）
        """
        with self.lock:
            if len(self.steps) >= self.total:
                raise RoundConflict("本轮所有步骤都已执行完，无需续接")
            if self.custom_state == STATE_READY and self._probe(self._conn_custom):
                raise RoundConflict("自定义组会话当前正常，无需续接")

            # 快照由默认组事务持有；默认组也丢了就无法重建同快照会话
            if self.default_state == STATE_BROKEN or not self._probe(
                self._conn_default
            ):
                self.default_state = STATE_BROKEN
                self._record_event(
                    "reconnect_blocked",
                    "续接被拒绝：默认组原会话也已失效，共享快照无法重建",
                )
                raise RoundConflict(
                    "默认组的原会话也已断开，轮次开始时的共享快照无法重建，"
                    "不能在同轮续接；请另开一轮重放。",
                    409,
                )

            old_pid = self.custom_pid
            old_generation = self.custom_generation
            new_conn: Any = None
            new_pid: int | None = None
            try:
                # 1) 先在全新会话里完成全部准备工作；此阶段不动现有引用，
                #    也不覆盖 custom_pid，失败时页面仍显示旧会话信息
                new_conn, new_pid = self._open_custom_connection()
                # 2) 再做一次只读校验，确认新会话看到的仍是同一份快照
                total_now = int(
                    new_conn.execute("SELECT count(*) FROM packages").fetchone()[0]
                )
                if total_now != int(self.snapshot_total):
                    raise RoundInitError(
                        "新会话快照校验失败：快照内包裹总数 "
                        f"{self.snapshot_total} 与新会话读到的 {total_now} 不一致"
                    )
            except Exception as exc:  # noqa: BLE001 - 准备失败要保留现场并提示原因
                self._close_quietly(new_conn)
                reason = f"续接自定义组失败，原进度已保留，可重试：{exc}"
                self._record_event(
                    "reconnect_failed",
                    reason,
                    old_backend_pid=old_pid,
                    sqlstate=getattr(exc, "sqlstate", None),
                )
                raise RoundInitError(reason) from exc

            # 3) 新会话就绪后才替换引用，并释放旧会话
            old_conn = self._conn_custom
            self._conn_custom = new_conn
            self.custom_pid = new_pid
            self.custom_state = STATE_READY
            self.custom_generation = old_generation + 1
            self.custom_reconnect_count += 1
            self._close_quietly(old_conn)
            self._record_event(
                "custom_reconnected",
                f"自定义组已续接：旧会话 PID {old_pid}（第 {old_generation} 代）"
                f" 替换为新会话 PID {new_pid}（第 {self.custom_generation} 代），"
                "仍使用轮次开始时的同一份快照",
                old_backend_pid=old_pid,
                backend_pid=new_pid,
                generation=self.custom_generation,
            )
            return {
                "ok": True,
                "old_backend_pid": old_pid,
                "backend_pid": new_pid,
                "generation": self.custom_generation,
                "reconnect_count": self.custom_reconnect_count,
                "snapshot_id": self.snapshot_id,
                "snapshot_total": self.snapshot_total,
            }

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

            # 断连保护：会话失效时不产生“失败步骤”，先提示续接 / 另开一轮
            if self.default_state == STATE_BROKEN or not self._probe(
                self._conn_default
            ):
                self.default_state = STATE_BROKEN
                self._record_event(
                    "step_blocked", "默认组会话已断开，步骤未执行"
                )
                raise RoundConflict(
                    "默认组的原会话已断开，共享快照无法在同轮恢复，"
                    "请另开一轮重放。",
                    409,
                )
            if self.custom_state == STATE_BROKEN or not self._probe(
                self._conn_custom
            ):
                self.custom_state = STATE_BROKEN
                self._record_event(
                    "step_blocked", "自定义组会话已断开，步骤未执行，等待续接"
                )
                raise RoundConflict(
                    "强制自定义组的长连接已断开，请先在轮次页“续接自定义组”，"
                    "再从下一步继续；已执行步骤的历史不受影响。",
                    409,
                )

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

        # 执行过程中若连接被回收，及时把组状态标记为断开
        if default_result["status"] == "error" and not self._probe(
            self._conn_default
        ):
            self.default_state = STATE_BROKEN
            self._record_event(
                "default_broken", f"第 {step_no} 步执行后默认组会话不可用"
            )
        if custom_result["status"] == "error" and not self._probe(
            self._conn_custom
        ):
            self.custom_state = STATE_BROKEN
            self._record_event(
                "custom_broken", f"第 {step_no} 步执行后自定义组会话不可用"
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
            # 记录该步实际使用的会话代际，证明“正在执行的步骤仍用原连接，
            # 下一步才用新会话”
            "default_generation": self.default_generation,
            "custom_generation": self.custom_generation,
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
                        "connection_state": self.default_state,
                        "generation": self.default_generation,
                        "reconnectable": False,
                    },
                    "custom": {
                        "prepared_statement": CUSTOM_STATEMENT,
                        "plan_cache_mode": "force_custom_plan（强制自定义计划）",
                        "backend_pid": self.custom_pid,
                        "long_lived_connection": True,
                        "connection_state": self.custom_state,
                        "generation": self.custom_generation,
                        "reconnectable": True,
                        "reconnect_count": self.custom_reconnect_count,
                    },
                },
                "session_events": list(self.session_events),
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
