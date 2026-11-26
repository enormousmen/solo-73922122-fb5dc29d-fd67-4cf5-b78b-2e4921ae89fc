#!/usr/bin/env python3
"""端到端自测：Flask test_client + 真实 PostgreSQL。

运行前通过 PG* 环境变量指向“已执行 db/init/01_init.sql”的库，例如：

    PGHOST=/tmp/pgdata PGUSER=postgres PGDATABASE=sortlab_test python tests/selftest.py

退出码 0 表示全部通过。
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import db  # noqa: E402
from app.rounds import manager  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    app = create_app()
    c = app.test_client()

    section("健康检查 / 预置信息")
    r = c.get("/health")
    check("GET /health 200 且 database=ok",
          r.status_code == 200 and r.get_json().get("database") == "ok",
          str(r.get_json()))

    j = c.get("/api/presets").get_json()
    check("预置序列为 12 个且前 5 个为热站 1",
          j["sequence"][:5] == [1] * 5 and len(j["sequence"]) == 12,
          str(j["sequence"]))
    check("预置 max_sites=12 / warmup=5",
          j["max_sites"] == 12 and j["warmup_executions"] == 5)
    check("站点名录可读取", len(j.get("directory", [])) >= 2)

    section("输入校验")
    check("13 个站点 -> 400",
          c.post("/api/rounds", json={"sites": list(range(13))}).status_code == 400)
    check("空列表 -> 400",
          c.post("/api/rounds", json={"sites": []}).status_code == 400)
    check("缺少 sites -> 400/error",
          c.post("/api/rounds", json={}).status_code == 400)
    r = c.post("/api/rounds", json={"sites": "1, 1,1,1,1, 10 ,10"})
    check("逗号字符串可解析并保留重复",
          r.status_code == 201 and r.get_json()["round"]["total"] == 7)

    section("完整演示序列：计划切换 + 共享块对比")
    rid = c.post("/api/rounds",
                 json={"sites": [1, 1, 1, 1, 1, 10, 10, 10, 10, 10, 10, 10]}
                 ).get_json()["round"]["id"]
    rd = c.post(f"/api/rounds/{rid}/run-all").get_json()["round"]
    check("12 步全部完成且无失败",
          rd["state"] == "done" and not rd["has_failure"], str(rd.get("outcome")))
    check("第 6 步默认组切换为通用计划",
          rd["steps"][5]["default"]["plan_kind"] == "generic")
    check("前 5 步默认组均为自定义计划",
          all(s["default"]["plan_kind"] == "custom" for s in rd["steps"][:5]))
    check("第 6 步起默认组为顺序扫描",
          all(s["default"]["scan_type"] == "Seq Scan" for s in rd["steps"][5:]))
    check("强制自定义组冷站步骤使用索引类扫描",
          all("Index" in s["custom"]["scan_type"] for s in rd["steps"][5:]))
    marked = [s["step_no"] for s in rd["steps"] if s["default_more_blocks"]]
    check("第 6-12 步全部标为默认组共享块更多",
          marked == [6, 7, 8, 9, 10, 11, 12], str(marked))
    check("差异步默认组共享块 >= 500，自定义组 <= 50",
          all(s["default"]["shared_blocks"] >= 500
              and s["custom"]["shared_blocks"] <= 50
              for s in rd["steps"][5:]))
    check("返回行数：热站恰好 200000、冷站为少量行（重复跑测试的补录残留不影响）",
          rd["steps"][0]["default"]["actual_rows"] == 200000
          and 0 < rd["steps"][5]["default"]["actual_rows"] < 2000,
          f"{rd['steps'][0]['default']['actual_rows']}, {rd['steps'][5]['default']['actual_rows']}")
    check("结论已生成且 marked_count=7",
          rd["conclusion_state"] == "ready"
          and rd["conclusion"]["marked_count"] == 7
          and rd["conclusion"]["first_generic_step"] == 6)
    check("两组各有固定预备语句名与 backend pid",
          rd["groups"]["default"]["prepared_statement"] == "replay_default"
          and rd["groups"]["custom"]["prepared_statement"] == "replay_custom"
          and rd["groups"]["default"]["backend_pid"]
          and rd["groups"]["custom"]["backend_pid"])
    check("共享快照 id 已导出", bool(rd["snapshot_id"]))

    section("逐步执行 / 幂等 / 顺序 / 新一轮")
    rid2 = c.post("/api/rounds", json={"sites": [1, 1, 10, 10]}).get_json()["round"]["id"]
    r1 = c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 1}).get_json()
    check("第 1 步执行成功", r1["ok"] and r1["step"]["step_no"] == 1 and not r1["replayed"])
    r1b = c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 1}).get_json()
    check("重复请求第 1 步 -> replayed 且历史仍只有 1 步",
          r1b["replayed"] and len(r1b["round"]["steps"]) == 1)
    conflict = c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 3})
    check("跳过第 2 步直接要第 3 步 -> 409", conflict.status_code == 409)
    c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 2})
    c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 3})
    r4 = c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 4})
    check("顺序执行到第 4 步成功", r4.status_code == 200)
    over = c.post(f"/api/rounds/{rid2}/steps", json={"step_no": 5})
    check("超出总步数 -> 404/409", over.status_code in (404, 409))

    rr = c.post(f"/api/rounds/{rid2}/reset").get_json()["round"]
    check("reset 后从空历史开始", rr["executed_count"] == 0 and rr["steps"] == [])

    rid3 = c.post("/api/rounds", json={"sites": [1, 10]}).get_json()["round"]["id"]
    check("新一轮 id 不同且历史为空", rid3 != rid2
          and c.get(f"/api/rounds/{rid3}").get_json()["round"]["steps"] == [])

    section("同一快照 + 网页补录包裹")
    rid4 = c.post("/api/rounds", json={"sites": [10, 10]}).get_json()["round"]["id"]
    s_before = c.post(f"/api/rounds/{rid4}/steps", json={"step_no": 1}).get_json()["step"]
    rows_before = s_before["default"]["actual_rows"]
    snap_total = c.get(f"/api/rounds/{rid4}").get_json()["round"]["snapshot_total"]
    ins = c.post("/api/packages", json={"site_no": 10, "sender": "selftest"})
    check("补录包裹 201", ins.status_code == 201 and ins.get_json()["package"]["site_no"] == 10)
    drift = c.get(f"/api/rounds/{rid4}/drift").get_json()
    check("drift 显示实时总数 +1", drift["ok"] and drift["live_total"] == snap_total + 1
          and drift["drift"] >= 1, str(drift.get("drift")))
    s_after = c.post(f"/api/rounds/{rid4}/steps", json={"step_no": 2}).get_json()["step"]
    check("快照内返回行数不受补录影响",
          s_after["default"]["actual_rows"] == rows_before
          and s_after["custom"]["actual_rows"] == rows_before,
          f"{rows_before} -> {s_after['default']['actual_rows']}")

    section("失败步骤：显示原因且整轮无比较结论")
    rid5 = c.post("/api/rounds", json={"sites": ["1", "not-an-int", "10"]}).get_json()["round"]["id"]
    c.post(f"/api/rounds/{rid5}/steps", json={"step_no": 1})
    bad = c.post(f"/api/rounds/{rid5}/steps", json={"step_no": 2}).get_json()
    check("非法站点返回 step error 且含 PG 原因",
          bad["step"]["status"] == "error"
          and "invalid input syntax" in bad["step"]["error"],
          str(bad)[:200])
    cont = c.post(f"/api/rounds/{rid5}/steps", json={"step_no": 3})
    check("失败后仍可继续后续步骤（保存点恢复）", cont.status_code == 200
          and cont.get_json()["step"]["status"] == "ok")
    rd5 = c.get(f"/api/rounds/{rid5}").get_json()["round"]
    check("has_failure=True 且 conclusion=None/withheld",
          rd5["has_failure"] and rd5["conclusion"] is None
          and rd5["conclusion_state"] == "withheld")
    check("给出不出结论的中文说明", "整轮不给比较结论" in rd5["conclusion_message"])

    section("续接自定义组：断连 -> 同快照续接 -> 从下一步继续")
    rid6 = c.post("/api/rounds", json={"sites": [1, 1, 10, 10, 10]}).get_json()["round"]["id"]
    rnd6 = manager.get(rid6)
    # 先跑两步（第 1、2 步均为热站 1）
    c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 1})
    c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 2})
    before = c.get(f"/api/rounds/{rid6}").get_json()["round"]
    old_custom_pid = before["groups"]["custom"]["backend_pid"]
    default_pid = before["groups"]["default"]["backend_pid"]
    snapshot_id = before["snapshot_id"]
    snapshot_total = before["snapshot_total"]
    check("初始两组会话均 ready 且为第 1 代",
          before["groups"]["custom"]["connection_state"] == "ready"
          and before["groups"]["custom"]["generation"] == 1
          and before["groups"]["default"]["generation"] == 1)

    # 会话健康时续接应被拒绝
    healthy = c.post(f"/api/rounds/{rid6}/reconnect-custom")
    check("会话正常时续接 -> 409", healthy.status_code == 409)

    # 续接前补录一件包裹：续接后的新会话也必须看不到它
    intake = c.post("/api/packages", json={"site_no": 10, "sender": "reconnect-test"})
    check("续接前补录包裹 201", intake.status_code == 201)
    # 冷站 10 在快照内的待分拣行数（预置 12 行；补录的 1 件在快照外）
    probe = db.connect()
    try:
        live_cold = probe.execute(
            "SELECT count(*) FROM packages WHERE site_no=10 AND status='pending'"
        ).fetchone()[0]
    finally:
        probe.close()
    rows_snapshot = live_cold - 1

    # 模拟自定义组在两步之间断开（本地关闭连接，不依赖进程信号）
    disc_info = rnd6.force_close_custom()
    disc_round = c.get(f"/api/rounds/{rid6}").get_json()["round"]
    check("本地断连后状态变 broken 且记录旧 PID",
          disc_info["custom_state"] == "broken"
          and disc_round["groups"]["custom"]["connection_state"] == "broken"
          and disc_round["groups"]["custom"]["backend_pid"] == old_custom_pid)
    # 信号路径在允许 kill(2) 的环境返回 200；受限沙箱返回明确 503，不允许假成功
    sig = c.post(f"/api/rounds/{rid6}/simulate-custom-disconnect")
    check("已断开时信号模拟接口返回 409（状态优先）", sig.status_code == 409)
    # 断开后直接执行下一步 -> 409，且不产生失败步骤、历史仍是 2 步
    blocked = c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 3})
    check("断连后执行步骤被 409 拦截且提示先续接",
          blocked.status_code == 409 and "续接" in blocked.get_json()["error"]
          and len(c.get(f"/api/rounds/{rid6}").get_json()["round"]["steps"]) == 2)

    # 续接：新会话准备好后替换
    rec = c.post(f"/api/rounds/{rid6}/reconnect-custom").get_json()
    check("续接成功且为第 2 代会话、PID 变化",
          rec["ok"] and rec["reconnect"]["generation"] == 2
          and rec["reconnect"]["backend_pid"] != old_custom_pid
          and rec["reconnect"]["reconnect_count"] == 1)
    after = c.get(f"/api/rounds/{rid6}").get_json()["round"]
    check("续接后自定义组恢复 ready，默认组连接/PID/代际完全保留",
          after["groups"]["custom"]["connection_state"] == "ready"
          and after["groups"]["default"]["backend_pid"] == default_pid
          and after["groups"]["default"]["generation"] == 1)
    check("续接后仍是轮次开始时的同一份快照",
          after["snapshot_id"] == snapshot_id and after["snapshot_total"] == snapshot_total)
    check("续接事件已记录到 session_events",
          any(ev["kind"] == "custom_reconnected" for ev in after["session_events"])
          and any(ev["kind"] == "custom_broken" for ev in after["session_events"]))

    # 续接后从下一步（第 3 步）继续，历史步骤仍可查且标记为第 1 代
    s3 = c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 3}).get_json()["step"]
    check("续接后第 3 步成功且使用第 2 代自定义会话",
          s3["status"] == "ok" and s3["custom_generation"] == 2
          and s3["default_generation"] == 1)
    check("已跑步骤历史保留且记录第 1 代会话",
          after["steps"][0]["custom_generation"] == 1
          and len(after["steps"]) == 2)
    check("续接后新会话仍读旧快照：补录包裹对两组不可见",
          s3["custom"]["actual_rows"] == rows_snapshot
          and s3["default"]["actual_rows"] == rows_snapshot,
          f"基线 {rows_snapshot} -> 自定义 {s3['custom']['actual_rows']} / 默认 {s3['default']['actual_rows']}")
    # 新会话预备语句执行计数从 1 开始：冷站第 1 次执行必为 Custom 计划
    check("新会话预备语句计数重置：冷站首步仍是自定义计划+索引扫描",
          s3["custom"]["plan_kind"] == "custom" and "Index" in s3["custom"]["scan_type"])
    c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 4})
    s5 = c.post(f"/api/rounds/{rid6}/steps", json={"step_no": 5}).get_json()["step"]
    check("续接后可一路跑完剩余步骤", s5["status"] == "ok"
          and s5["custom_generation"] == 2)

    # 默认组也失去原会话时，续接被拒绝并提示另开一轮
    rid7 = c.post("/api/rounds", json={"sites": [10, 10]}).get_json()["round"]["id"]
    rnd7 = manager.get(rid7)
    c.post(f"/api/rounds/{rid7}/steps", json={"step_no": 1})
    rnd7.force_close_custom()   # 自定义组先断
    rnd7.force_close_default()  # 默认组（快照持有者）也断
    states = c.post(f"/api/rounds/{rid7}/refresh-sessions").get_json()
    check("两组断开后刷新状态均识别为 broken",
          states["states"]["default"] == "broken"
          and states["states"]["custom"] == "broken")
    rej = c.post(f"/api/rounds/{rid7}/reconnect-custom")
    check("默认组也断时续接被 409 拒绝并提示另开一轮",
          rej.status_code == 409 and "另开一轮" in rej.get_json()["error"])
    rej_round = c.get(f"/api/rounds/{rid7}").get_json()["round"]
    check("拒绝事件已记录 reconnect_blocked",
          any(ev["kind"] == "reconnect_blocked" for ev in rej_round["session_events"]))
    rej_step = c.post(f"/api/rounds/{rid7}/steps", json={"step_no": 2})
    check("默认组断开后步骤同样被拦截", rej_step.status_code == 409)

    # 新会话准备失败：原因可提示、旧进度保留、可重试成功
    rid8 = c.post("/api/rounds", json={"sites": [10, 10, 10]}).get_json()["round"]["id"]
    rnd8 = manager.get(rid8)
    c.post(f"/api/rounds/{rid8}/steps", json={"step_no": 1})
    old_pid8 = c.get(f"/api/rounds/{rid8}").get_json()["round"]["groups"]["custom"]["backend_pid"]
    rnd8.force_close_custom()
    original_open = rnd8._open_custom_connection

    def flaky_open():
        flaky_open.calls += 1
        if flaky_open.calls == 1:
            raise RuntimeError("模拟新会话准备失败（演示）")
        return original_open()

    flaky_open.calls = 0
    rnd8._open_custom_connection = flaky_open  # type: ignore[method-assign]
    fail = c.post(f"/api/rounds/{rid8}/reconnect-custom")
    check("准备失败返回 503 且提示原因",
          fail.status_code == 503 and "准备失败" in fail.get_json()["error"])
    fail_round = c.get(f"/api/rounds/{rid8}").get_json()["round"]
    check("准备失败后状态仍 broken、历史进度保留、可重试",
          fail_round["groups"]["custom"]["connection_state"] == "broken"
          and len(fail_round["steps"]) == 1
          and any(ev["kind"] == "reconnect_failed" for ev in fail_round["session_events"]))
    check("准备失败不污染实例状态：仍显示旧会话 PID 与第 1 代",
          fail_round["groups"]["custom"]["backend_pid"] == old_pid8
          and fail_round["groups"]["custom"]["generation"] == 1)
    retry = c.post(f"/api/rounds/{rid8}/reconnect-custom")
    check("重试续接成功", retry.status_code == 200
          and retry.get_json()["round"]["groups"]["custom"]["connection_state"] == "ready")
    rnd8._open_custom_connection = original_open  # type: ignore[method-assign]
    again = c.post(f"/api/rounds/{rid8}/steps", json={"step_no": 2})
    check("重试成功后可继续下一步", again.status_code == 200)

    # 服务端渲染包含续接控件与事件面板
    sess_page = c.get(f"/rounds/{rid6}").get_data(as_text=True)
    for token in ["续接自定义组", "模拟自定义组断连", 'id="sessions"',
                  "session-events", "conn-badge", "组会话与续接"]:
        check(f"轮次页包含 {token}", token in sess_page)
    form_rec = c.post(f"/rounds/{rid8}/simulate-custom-disconnect", follow_redirects=False)
    check("表单信号模拟在受限环境给出明确跳转（302，不静默成功）",
          form_rec.status_code == 302 and "#sessions" in form_rec.headers["Location"])

    section("服务端渲染 / 表单 / 静态资源")
    check("GET / 200 且含预置按钮",
          c.get("/").status_code == 200 and "preset-fill" in c.get("/").get_data(as_text=True))
    page = c.get(f"/rounds/{rid}").get_data(as_text=True)
    for token in ["data-testid=\"step-row\"", "more-badge", "conclusion",
                  "共享块", "通用计划", "顺序扫描", "replay_default",
                  "计划类型", "扫描方式", "返回行数", "共享块访问量"]:
        check(f"轮次页包含 {token}", token in page)
    bad_page = c.get(f"/rounds/{rid5}").get_data(as_text=True)
    check("失败轮次页展示原因与 withheld 区块",
          "invalid input syntax" in bad_page and "conclusion-withheld" in bad_page
          and "整轮不给比较结论" in bad_page)
    r = c.post("/rounds", data={"sites_text": "1,1,1,1,1,10"})
    check("表单创建 -> 302 /rounds/...", r.status_code == 302 and "/rounds/" in r.headers["Location"])
    loc = r.headers["Location"]
    fs = c.post(loc + "/steps")
    check("表单执行一步 -> 302", fs.status_code == 302)
    check("跳转后的轮次页含 step-1", 'id="step-1"' in c.get(loc).get_data(as_text=True))
    fp = c.post("/packages", data={"site_no": "10", "next": "/"})
    check("表单补录 -> 302", fp.status_code == 302)
    check("GET /app.js 200", c.get("/static/app.js").status_code == 200)
    check("GET /styles.css 200", c.get("/static/styles.css").status_code == 200)
    check("未知轮次 API -> 404", c.get("/api/rounds/nope").status_code == 404)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        raise SystemExit(2)
