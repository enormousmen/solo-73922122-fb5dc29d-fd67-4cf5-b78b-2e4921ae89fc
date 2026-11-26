"""全部 HTTP 路由：JSON API（供前端 / 程序化测试）+ 表单路由（无 JS 也可用）。"""
from __future__ import annotations

from urllib.parse import quote

from flask import (
    Blueprint,
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db
from .config import (
    CUSTOM_PLAN_WARMUP,
    EXPLORE_SITES,
    MAX_SITES,
    PRESET_SEQUENCE,
    REPLAY_SQL,
)
from .rounds import RoundConflict, RoundError, manager, normalize_sites

api = Blueprint("api", __name__, url_prefix="/api")
pages = Blueprint("pages", __name__)


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def extract_sites() -> list[str]:
    if request.is_json:
        data = request.get_json(silent=True) or {}
        raw = None
        for key in ("sites", "site_numbers", "siteNos", "inputs", "sequence", "site_list"):
            if key in data:
                raw = data[key]
                break
        if raw is None:
            raise RoundError("请求体中缺少 sites 站点号列表")
    elif request.form.get("sites_text") is not None:
        raw = request.form.get("sites_text", "")
    elif request.form.getlist("sites"):
        raw = request.form.getlist("sites")
    else:
        raw = None

    try:
        tokens = normalize_sites(raw if raw is not None else [])
    except ValueError as exc:
        raise RoundError(str(exc), 400) from exc

    if not tokens:
        raise RoundError("请至少填写 1 个站点号", 400)
    if len(tokens) > MAX_SITES:
        raise RoundError(
            f"最多填写 {MAX_SITES} 个站点号（允许重复），当前为 {len(tokens)} 个",
            400,
        )
    return tokens


def error_response(exc: RoundError):
    if request.path.startswith("/api/"):
        return jsonify({"error": exc.message, "ok": False}), exc.http_status
    flash(exc.message, "error")
    return redirect(url_for("pages.index"))


# --------------------------------------------------------------------------- #
# 健康检查 / 预置信息
# --------------------------------------------------------------------------- #
def health():
    try:
        conn = db.connect(connect_timeout=3)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return jsonify({"status": "ok", "database": "ok"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "degraded", "database": "error", "error": str(exc)}), 503


@api.get("/presets")
def get_presets():
    directory = []
    directory_error = None
    try:
        directory = db.fetch_site_directory()
    except Exception as exc:  # noqa: BLE001
        directory_error = str(exc)
    return jsonify(
        {
            "max_sites": MAX_SITES,
            "warmup_executions": CUSTOM_PLAN_WARMUP,
            "sequence": PRESET_SEQUENCE,
            "explore_sites": EXPLORE_SITES,
            "directory": directory,
            "directory_error": directory_error,
            "query": REPLAY_SQL,
            "plan_cache_note": (
                "PostgreSQL 对同一条预备语句的前 5 次执行始终使用自定义计划；"
                "第 6 次起 auto 模式可能固化为通用计划。"
            ),
        }
    )


# --------------------------------------------------------------------------- #
# 轮次 JSON API
# --------------------------------------------------------------------------- #
@api.post("/rounds")
def api_create_round():
    tokens = extract_sites()
    round_obj = manager.create(tokens)
    return jsonify({"ok": True, "round": round_obj.to_dict()}), 201


# 语义化别名：POST /api/replay 也用于创建一轮重放
@api.post("/replay")
def api_replay_alias():
    return api_create_round()


@api.get("/rounds/<round_id>")
def api_get_round(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    return jsonify({"ok": True, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/steps")
def api_step(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404

    body = request.get_json(silent=True) if request.is_json else {}
    step_no = None
    if isinstance(body, dict) and body.get("step_no") is not None:
        try:
            step_no = int(body["step_no"])
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "step_no 必须是整数"}), 400
    elif not request.is_json and request.form.get("step_no"):
        step_no = int(request.form["step_no"])

    try:
        step, replayed = round_obj.execute_step(step_no)
    except RoundConflict as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.http_status
    return jsonify(
        {
            "ok": True,
            "step": step,
            "replayed": replayed,
            "round": round_obj.to_dict(),
        }
    )


@api.post("/rounds/<round_id>/run-all")
def api_run_all(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    round_obj.run_all()
    return jsonify({"ok": True, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/reset")
def api_reset(round_id: str):
    try:
        round_obj = manager.reset(round_id)
    except RoundError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.http_status
    return jsonify({"ok": True, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/reconnect-custom")
def api_reconnect_custom(round_id: str):
    """续接强制自定义组：新会话准备好才替换旧会话，失败则保留进度可重试。"""
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    try:
        info = round_obj.reconnect_custom()
    except RoundError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.http_status
    return jsonify({"ok": True, "reconnect": info, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/simulate-custom-disconnect")
def api_simulate_custom_disconnect(round_id: str):
    """演示用：终止自定义组后端，模拟长连接在两步之间断开。"""
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    try:
        info = round_obj.terminate_custom_backend()
    except RoundError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.http_status
    return jsonify({"ok": True, "disconnect": info, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/force-custom-disconnect")
def api_force_custom_disconnect(round_id: str):
    """本地直接关闭自定义组连接来模拟断连（不依赖进程信号）。

    用于禁止 kill(2) 的受限环境与自动化测试；常规 Docker 演示使用
    ``simulate-custom-disconnect`` 走真实的 ``pg_terminate_backend``。
    """
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    try:
        info = round_obj.force_close_custom()
    except RoundError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.http_status
    return jsonify({"ok": True, "disconnect": info, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/force-default-disconnect")
def api_force_default_disconnect(round_id: str):
    """本地关闭默认组连接（模拟快照持有者丢失），仅供演练 / 自动化测试。"""
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    info = round_obj.force_close_default()
    return jsonify({"ok": True, "disconnect": info, "round": round_obj.to_dict()})


@api.post("/rounds/<round_id>/refresh-sessions")
def api_refresh_sessions(round_id: str):
    """探测两条长连接的存活状态并返回最新组状态。"""
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在或已随服务重启清空"}), 404
    states = round_obj.refresh_states()
    return jsonify({"ok": True, "states": states, "round": round_obj.to_dict()})


@api.delete("/rounds/<round_id>")
def api_delete(round_id: str):
    manager.delete(round_id)
    return jsonify({"ok": True})


@api.get("/rounds/<round_id>/drift")
def api_drift(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        return jsonify({"ok": False, "error": "轮次不存在"}), 404
    try:
        info = db.live_package_info()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 503
    return jsonify(
        {
            "ok": True,
            "snapshot_id": round_obj.snapshot_id,
            "snapshot_total": round_obj.snapshot_total,
            "live_total": info["live_total"],
            "drift": info["live_total"] - int(round_obj.snapshot_total or 0),
            "recent": info["recent"],
        }
    )


# --------------------------------------------------------------------------- #
# 补录包裹
# --------------------------------------------------------------------------- #
@api.post("/packages")
def api_add_package():
    data = request.get_json(silent=True) if request.is_json else request.form
    try:
        site_no = int(data.get("site_no"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "site_no 必须是整数站点号"}), 400
    if not (-2_000_000_000 <= site_no <= 2_000_000_000):
        return jsonify({"ok": False, "error": "site_no 超出允许范围"}), 400
    sender = (data.get("sender") or "").strip() if hasattr(data, "get") else ""
    try:
        pkg = db.insert_package(site_no, sender[:120] or None)
        info = db.live_package_info()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"补录失败：{exc}"}), 503
    return jsonify({"ok": True, "package": pkg, **info}), 201


@api.get("/packages")
def api_list_packages():
    try:
        return jsonify({"ok": True, **db.live_package_info()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 503


# --------------------------------------------------------------------------- #
# 服务端渲染页面 / 表单（无 JS 兜底）
# --------------------------------------------------------------------------- #
@pages.get("/")
def index():
    directory = []
    try:
        directory = db.fetch_site_directory()
    except Exception:  # noqa: BLE001
        directory = []
    return render_template(
        "index.html",
        max_sites=MAX_SITES,
        preset=PRESET_SEQUENCE,
        preset_text=",".join(map(str, PRESET_SEQUENCE)),
        explore=EXPLORE_SITES,
        directory=directory,
    )


@pages.get("/replay")
def replay_alias_page():
    return index()


@pages.post("/rounds")
@pages.post("/replay")
def form_create_round():
    try:
        tokens = extract_sites()
    except RoundError as exc:
        flash(exc.message, "error")
        return redirect(url_for("pages.index"))
    round_obj = manager.create(tokens)
    return redirect(url_for("pages.round_detail", round_id=round_obj.id))


@pages.get("/rounds/<round_id>")
def round_detail(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        flash("轮次不存在或已随服务重启清空，请重新开始一轮。", "error")
        return redirect(url_for("pages.index"))
    live = None
    try:
        live = db.live_package_info(recent_limit=6)
    except Exception:  # noqa: BLE001
        live = None
    return render_template(
        "round.html",
        r=round_obj.to_dict(),
        live=live,
        preset=PRESET_SEQUENCE,
    )


@pages.post("/rounds/<round_id>/steps")
def form_step(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        flash("轮次不存在或已随服务重启清空", "error")
        return redirect(url_for("pages.index"))
    try:
        _step, _replayed = round_obj.execute_step()
    except RoundConflict as exc:
        flash(exc.message, "error")
    anchor = f"#step-{len(round_obj.steps)}" if round_obj.steps else "#board-top"
    return redirect(url_for("pages.round_detail", round_id=round_id) + anchor)


@pages.post("/rounds/<round_id>/run-all")
def form_run_all(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        flash("轮次不存在或已随服务重启清空", "error")
        return redirect(url_for("pages.index"))
    round_obj.run_all()
    return redirect(url_for("pages.round_detail", round_id=round_id) + "#conclusion")


@pages.post("/rounds/<round_id>/reset")
def form_reset(round_id: str):
    try:
        round_obj = manager.reset(round_id)
    except RoundError as exc:
        flash(exc.message, "error")
        return redirect(url_for("pages.index"))
    return redirect(url_for("pages.round_detail", round_id=round_obj.id))


@pages.post("/rounds/<round_id>/reconnect-custom")
def form_reconnect_custom(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        flash("轮次不存在或已随服务重启清空", "error")
        return redirect(url_for("pages.index"))
    try:
        info = round_obj.reconnect_custom()
        flash(
            "自定义组已续接：新会话 PID {pid}（第 {gen} 代），仍读取轮次开始时的"
            "同一份快照，可从下一步继续。".format(
                pid=info["backend_pid"], gen=info["generation"]
            ),
            "success",
        )
    except RoundError as exc:
        flash(exc.message, "error")
    return redirect(
        url_for("pages.round_detail", round_id=round_id) + "#sessions"
    )


@pages.post("/rounds/<round_id>/simulate-custom-disconnect")
def form_simulate_custom_disconnect(round_id: str):
    round_obj = manager.get(round_id)
    if round_obj is None:
        flash("轮次不存在或已随服务重启清空", "error")
        return redirect(url_for("pages.index"))
    try:
        info = round_obj.terminate_custom_backend()
        flash(
            "已终止自定义组后端 PID {pid}：长连接在两步之间断开，请点击"
            "“续接自定义组”后再执行下一步。".format(pid=info["backend_pid"]),
            "error",
        )
    except RoundError as exc:
        flash(exc.message, "error")
    return redirect(
        url_for("pages.round_detail", round_id=round_id) + "#sessions"
    )


@pages.post("/packages")
def form_add_package():
    site_raw = (request.form.get("site_no") or "").strip()
    sender = (request.form.get("sender") or "").strip()
    try:
        site_no = int(site_raw)
        db.insert_package(site_no, sender[:120] or None)
        flash(f"已补录：站点 {site_no} 的待分拣包裹（已提交）", "success")
    except Exception as exc:  # noqa: BLE001
        flash(f"补录失败：{exc}", "error")
    referrer = request.form.get("next") or request.referrer or "/"
    # 只允许站内跳转
    if not referrer.startswith("/"):
        referrer = "/"
    return redirect(referrer)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "replay-lab-dev-secret"
    app.config["JSON_AS_ASCII"] = False  # Flask<3.1 兼容
    try:
        app.json.ensure_ascii = False  # Flask>=2.3：直接输出 UTF-8 中文
    except Exception:  # noqa: BLE001
        pass
    app.register_blueprint(api)
    app.register_blueprint(pages)
    app.add_url_rule("/health", "health", health, methods=["GET"])
    app.add_url_rule("/healthz", "healthz", health, methods=["GET"])

    @app.errorhandler(RoundError)
    def handle_round_error(exc: RoundError):
        return error_response(exc)

    @app.get("/api")
    def api_index():
        return jsonify(
            {
                "service": "cold-hot-site-package-replay",
                "endpoints": [
                    "GET  /health",
                    "GET  /api/presets",
                    "POST /api/rounds",
                    "GET  /api/rounds/<id>",
                    "POST /api/rounds/<id>/steps",
                    "POST /api/rounds/<id>/run-all",
                    "POST /api/rounds/<id>/reset",
                    "POST /api/rounds/<id>/reconnect-custom",
                    "POST /api/rounds/<id>/simulate-custom-disconnect",
                    "POST /api/rounds/<id>/force-custom-disconnect",
                    "POST /api/rounds/<id>/refresh-sessions",
                    "GET  /api/rounds/<id>/drift",
                    "POST /api/packages",
                    "GET  /api/packages",
                ],
            }
        )

    return app
