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
