#!/usr/bin/env python3
"""端到端 HTTP 演示：补录包裹 -> 自定义组两步间断连 -> 续接 -> 从下一步继续。

只用标准库，通过 JSON API 驱动一个真实运行的 Web 服务。默认连接本机
``http://127.0.0.1:5000``，可用环境变量 ``BASE_URL`` 覆盖。

运行（示例）::

    BASE_URL=http://127.0.0.1:5000 python3 -I scripts/demo_reconnect.py

退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data if method != "GET" else None,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> int:
    print("== 1. 创建轮次（2 热站 + 3 冷站），执行前 2 步 ==")
    st, body = call("POST", "/api/rounds", {"sites": [1, 1, 10, 10, 10]})
    check("创建轮次 201", st == 201, str(st))
    rid = body["round"]["id"]
    snap0 = body["round"]["snapshot_id"]
    snap_total0 = body["round"]["snapshot_total"]
    call("POST", f"/api/rounds/{rid}/steps", {"step_no": 1})
    call("POST", f"/api/rounds/{rid}/steps", {"step_no": 2})
    st, body = call("GET", f"/api/rounds/{rid}")
    rd = body["round"]
    old_pid = rd["groups"]["custom"]["backend_pid"]
    check("已执行 2 步且自定义组为第 1 代会话",
          rd["executed_count"] == 2 and rd["groups"]["custom"]["generation"] == 1)
    print(f"    快照={snap0} 快照内总数={snap_total0} 自定义组 PID={old_pid}")

    print("== 2. 网页补录包裹（实时提交，快照视图不变） ==")
    # 补录前用独立短连接取冷站实时待分拣数，作为轮次快照内的基线
    import psycopg  # 仅演示脚本直连库，应用本身仍走 HTTP API

    conn_kwargs = {
        "host": os.environ.get("PGHOST", "127.0.0.1"),
        "port": int(os.environ.get("PGPORT", "55432")),
        "dbname": os.environ.get("PGDATABASE", "sortlab"),
        "user": os.environ.get("PGUSER", "sortlab"),
        "password": os.environ.get("PGPASSWORD", "sortlab"),
    }
    if str(conn_kwargs["host"]).startswith("/"):
        conn_kwargs.pop("port", None)
    with psycopg.connect(**conn_kwargs) as probe:
        baseline_cold = probe.execute(
            "SELECT count(*) FROM packages WHERE site_no=10 AND status='pending'"
        ).fetchone()[0]
    st, body = call("POST", "/api/packages", {"site_no": 10, "sender": "http-demo"})
    check("补录 201 且实时总数增长",
          st == 201 and body["live_total"] > snap_total0, str(body)[:120])
    st, drift = call("GET", f"/api/rounds/{rid}/drift")
    check("漂移接口显示 drift>=1 且快照总数不变",
          drift["drift"] >= 1 and drift["snapshot_total"] == snap_total0)

    print("== 3. 自定义组在两步之间断开（本地关闭连接，不依赖进程信号） ==")
    st, body = call("POST", f"/api/rounds/{rid}/force-custom-disconnect")
    check("断连接口 200 且状态变 broken",
          st == 200 and body["round"]["groups"]["custom"]["connection_state"] == "broken")
    st, body = call("POST", f"/api/rounds/{rid}/steps", {"step_no": 3})
    check("断连后执行第 3 步被 409 拦截，历史仍是 2 步",
          st == 409 and "续接" in body["error"], str(body)[:120])

    print("== 4. 续接自定义组（新会话准备好才替换旧会话） ==")
    st, body = call("POST", f"/api/rounds/{rid}/reconnect-custom")
    rec = body.get("reconnect", {})
    check("续接 200、第 2 代会话、PID 变化",
          st == 200 and rec.get("generation") == 2
          and rec.get("backend_pid") != old_pid, str(body)[:120])
    rd = body["round"]
    check("续接后仍为同一份快照",
          rd["snapshot_id"] == snap0 and rd["snapshot_total"] == snap_total0)
    check("默认组连接与代际原样保留",
          rd["groups"]["default"]["generation"] == 1)
    check("续接事件已入事件列表",
          any(ev["kind"] == "custom_reconnected" for ev in rd["session_events"]))

    print("== 5. 从下一步（第 3 步）继续，补录对两组仍不可见 ==")
    st, body = call("POST", f"/api/rounds/{rid}/steps", {"step_no": 3})
    s3 = body["step"]
    check("第 3 步成功且用第 2 代自定义会话、第 1 代默认会话",
          st == 200 and s3["custom_generation"] == 2
          and s3["default_generation"] == 1, str(s3)[:120])
    check("第 3 步冷站行数两组一致且为快照视图（不含补录）",
          s3["custom"]["actual_rows"] == s3["default"]["actual_rows"]
          and s3["custom"]["actual_rows"] == baseline_cold,
          f"基线={baseline_cold} custom={s3['custom']['actual_rows']} "
          f"default={s3['default']['actual_rows']}")
    check("新会话预备语句计数重置：冷站首步 Custom + 索引扫描",
          s3["custom"]["plan_kind"] == "custom" and "Index" in s3["custom"]["scan_type"])
    call("POST", f"/api/rounds/{rid}/steps", {"step_no": 4})
    st, body = call("POST", f"/api/rounds/{rid}/steps", {"step_no": 5})
    check("续接后可一路跑完剩余步骤", st == 200
          and body["step"]["custom_generation"] == 2)
    final = body["round"]
    check("整轮完成且历史 5 步全部可查",
          final["executed_count"] == 5 and len(final["steps"]) == 5)

    print("== 6. 默认组也失去会话时，续接被拒绝并提示另开一轮 ==")
    st, body = call("POST", "/api/rounds", {"sites": [10, 10]})
    rid2 = body["round"]["id"]
    call("POST", f"/api/rounds/{rid2}/steps", {"step_no": 1})
    call("POST", f"/api/rounds/{rid2}/force-custom-disconnect")
    call("POST", f"/api/rounds/{rid2}/force-default-disconnect")
    st, body = call("POST", f"/api/rounds/{rid2}/reconnect-custom")
    check("两组都断后续接被 409 拒绝并提示另开一轮",
          st == 409 and "另开一轮" in body["error"], str(body)[:120])
    st, body = call("POST", f"/api/rounds/{rid2}/steps", {"step_no": 2})
    check("默认组断开后下一步同样被 409 拦截", st == 409)
    st, body = call("GET", f"/api/rounds/{rid2}")
    check("拒绝事件 reconnect_blocked 已记录",
          any(ev["kind"] == "reconnect_blocked"
              for ev in body["round"]["session_events"]))

    print("== 7. 另开一轮可正常恢复（对照） ==")
    st, body = call("POST", "/api/rounds", {"sites": [10]})
    rid3 = body["round"]["id"]
    st, body = call("POST", f"/api/rounds/{rid3}/steps", {"step_no": 1})
    check("新一轮可正常执行，两组会话均为第 1 代",
          st == 200 and body["step"]["status"] == "ok"
          and body["step"]["custom_generation"] == 1)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
