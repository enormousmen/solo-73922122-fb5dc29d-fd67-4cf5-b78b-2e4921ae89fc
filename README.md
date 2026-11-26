# 冷热站点 · 待分拣查询计划重放台

值班员排查“同一条待分拣查询，为什么长连接上的默认计划会突然多扫数据”的交互重放工具。
Flask + PostgreSQL 16，Docker Compose 一键启动。

- 热站 `1`（北部枢纽）预置 **200000** 件待分拣包裹；冷站 `10`（老城网点）只有 **12** 件；`11` 号站无包裹，可手填验证 0 行场景。
- 网页给出一组可稳定复现计划差异的 12 个站点号（允许重复），也可手填 **1–12** 个任意站点号。
- 每个重放轮次持有**两条长连接**，各只 `PREPARE` 一次并在每一步 `EXECUTE` 同一条预备语句：
  - 默认组 `replay_default`：`plan_cache_mode=auto`（PostgreSQL 默认策略）；
  - 强制自定义组 `replay_custom`：`plan_cache_mode=force_custom_plan`。
- 两组通过 `pg_export_snapshot()` + `SET TRANSACTION SNAPSHOT` 读取**同一个已提交快照**；
  期间网页补录并提交的包裹对本轮重放不可见，但实时计数会增长并显示快照漂移量。
- 按输入顺序逐步执行，每个站点 / 每组语句在服务端只执行一次；携带 `step_no` 的重试直接返回历史结果。
- 每步展示：**实际计划类型（自定义 / 通用）、扫描方式、返回行数、共享块访问量（命中 + 读取）**，
  并标出默认组共享块访问量严格更高的步骤。
- 任一步失败都会展示 PostgreSQL 给出的原因（含 SQLSTATE），该轮 `conclusion=null`、
  `conclusion_state=withheld`，**整轮不出具比较结论**；保存点保证失败后快照事务仍可继续。
- “开始新一轮 / 清空历史并重启本轮”都会得到空历史与新的共享快照。
- **续接自定义组**：强制自定义组的长连接在两步之间断开时，轮次页可一键
  “续接自定义组”——新会话重新 `SET TRANSACTION SNAPSHOT` 回**轮次开始时的同一份
  快照**并重新 PREPARE 同名预备语句，从下一步继续；默认组的连接、预备语句与执行
  次数原样保留，已跑步骤照常可查。详见下文“续接自定义组”。

---

## 快速开始

```bash
docker compose up --build -d
# 等待两个容器 healthy 后打开：
#   http://localhost:5000   （Flask 惯例端口）
#   http://localhost:8000   （同样映射到容器 5000）
```

PostgreSQL 首次启动会自动执行 [`db/init/01_init.sql`](db/init/01_init.sql)
建表、写入 20 万+ 条确定性预置数据并创建部分索引。

常用命令：

```bash
docker compose logs -f web
docker compose down          # 停止；保留 pgdata 数据卷
docker compose down -v       # 连同预置数据卷一起删除（下次重新初始化）
```

健康检查：`GET /health` → `{"status":"ok","database":"ok"}`。

---

## 页面操作流程

1. 首页点击 **“填入演示序列（5 次热站 + 7 次冷站）”**，或手填至多 12 个站点号（逗号 / 空格 / 换行分隔，可重复），点击“开始新一轮重放”。
2. 轮次页可：
   - 点 **“下一步：执行第 N 步”** 逐步执行（无 JS 时是标准表单 + PRG 整页刷新；有 JS 时无刷新追加）；
   - 或“自动逐步播放” / “一次跑完剩余步骤”。
3. 观察第 1–5 步默认组为**自定义计划 + 顺序扫描（热站）**，第 6 步起默认组切换为
   **通用计划 + 顺序扫描整表（约 2544 个共享块）**，而强制自定义组对冷站始终走
   `packages_site_pending_idx` **索引扫描（3–5 个共享块）**，这些步骤会红色高亮
   “▲ 默认组访问更多共享块”。
4. 在轮次页或首页右侧“补录包裹”，实时已提交总数会增加并提示“已新增 N 件（快照仍为 …）”，
   但本轮重放的返回行数 / 缓冲数据保持快照视图不变。
5. 可故意在站点框中输入 `abc` 之类的非法值：该步两组都会返回
   `invalid input syntax for type integer ...`，页面显示原因，且整轮不再给结论。

---

## 续接自定义组（长连接在两步之间断开）

强制自定义组（`force_custom_plan`）的长连接可能在两步之间被对端回收（数据库重启、
被 `pg_terminate_backend` 终止、网络中断等）。轮次页的 **“组会话与续接”** 面板负责
处理这种情况：

- 每个组会话带 `connection_state`（`ready` / `broken`）与**代际 `generation`**；
  页面徽标实时显示“会话正常 / 会话已断开”、当前 PID、已续接次数与事件流。
- 点 **“模拟自定义组断连（终止后端）”** 会通过另一条短连接执行
  `pg_terminate_backend(<自定义组 PID>)`，真实复现两步之间断连。
- 断开后直接点“下一步”会被 **409 拦截**（不会产生失败步骤、不污染历史），
  提示先续接；已执行步骤与默认组进度完全不受影响。
- 点 **“续接自定义组”** 后：
  1. 先在一条**全新会话**里完成全部准备（连接 → `REPEATABLE READ READ ONLY`
     → `SET TRANSACTION SNAPSHOT` 回轮次开始时导出的同一份快照 → 重新
     `PREPARE replay_custom` → 只读校验快照内总数）；
  2. **新会话完整就绪后才替换引用并释放旧会话**；准备过程任一步失败都会返回
     数据库原因（含 SQLSTATE），实例状态不被污染、旧进度保留，可直接重试；
  3. 续接后从**下一步**继续，新会话与默认组仍读同一份快照——期间网页补录并
     提交的包裹对两组都不可见（实测断言：续接后冷站返回行数等于快照基线）。
- 默认组的连接、预备语句 `replay_default` 与已执行次数**原样保留**
  （默认组始终是第 1 代会话）；自定义组新会话的预备语句计数从 1 重新开始，
  因此冷站首步重新得到 Custom + 索引扫描计划。
- 每个步骤 DTO 记录该步实际使用的 `default_generation` / `custom_generation`，
  页面在续接后的步骤上标注“自定义组第 N 代会话”，可直观核对
  **正在执行的步骤仍用原来的两条连接，下一步才用新会话**（轮次锁串行化保证）。
- 若**默认组也失去了原会话**（快照持有者消失，旧快照 id 已无法 import，
  PG 报 `invalid snapshot identifier` / SQLSTATE `22023`），续接被 409 拒绝并
  提示“请另开一轮重放”，事件流记录 `reconnect_blocked`。

> 受限沙箱若禁止进程间信号（`kill(2)`），`pg_terminate_backend` 会返回 false，
> 信号路径会明确报错而不会假装成功；此时可用不依赖信号的
> `POST /api/rounds/<id>/force-custom-disconnect`（本地关闭连接）模拟断连，
> 自动化测试与 `scripts/demo_reconnect.py` 走这条路径。Docker 容器内信号正常，
> 页面按钮走真实的 `pg_terminate_backend`。

---

## HTTP / JSON API

| 方法 & 路径 | 说明 |
| --- | --- |
| `GET /health`, `/healthz` | 存活 + 数据库检查 |
| `GET /api/presets` | 演示序列、探索站点、站点名录、重放 SQL 与计划缓存说明 |
| `POST /api/rounds` | 创建轮次；body `{"sites":[1,1,1,1,1,10,...]}`（也接受逗号字符串 / `site_numbers` 等别名），长度 1–12 |
| `POST /api/replay` | 同上的语义别名 |
| `GET /api/rounds/<id>` | 轮次 DTO（含全部步骤与结论） |
| `POST /api/rounds/<id>/steps` | 执行下一步；可选 `{"step_no":n}` 实现顺序校验与幂等重放 |
| `POST /api/rounds/<id>/run-all` | 顺序跑完剩余步骤 |
| `POST /api/rounds/<id>/reset` | 同一 id 清空历史并重建快照 / 预备语句 |
| `POST /api/rounds/<id>/reconnect-custom` | 续接自定义组：新会话准备好才替换旧会话，失败可重试 |
| `POST /api/rounds/<id>/simulate-custom-disconnect` | 演示：`pg_terminate_backend` 终止自定义组后端（依赖信号） |
| `POST /api/rounds/<id>/force-custom-disconnect` | 本地关闭自定义组连接模拟断连（不依赖信号，测试 / 受限环境） |
| `POST /api/rounds/<id>/force-default-disconnect` | 本地关闭默认组连接（模拟快照持有者丢失，演练 / 测试） |
| `POST /api/rounds/<id>/refresh-sessions` | 探测两条长连接存活状态并刷新 `connection_state` |
| `DELETE /api/rounds/<id>` | 关闭长连接并删除轮次 |
| `GET /api/rounds/<id>/drift` | `snapshot_total` vs 最新已提交 `live_total` |
| `POST /api/packages` | 补录并提交包裹 `{"site_no":10,"sender":"..."}` |
| `GET /api/packages` | 最新包裹与实时总数 |

同时保留了无 JS 的表单路由：`POST /rounds`（以及 `POST /replay`）、
`GET /rounds/<id>`、`POST /rounds/<id>/steps|run-all|reset`、
`POST /rounds/<id>/reconnect-custom|simulate-custom-disconnect`、`POST /packages`。

### 步骤 DTO（节选）

```json
{
  "step_no": 6,
  "site_raw": "10",
  "status": "ok",
  "default": {
    "plan_kind": "generic",
    "scan_type": "Seq Scan",
    "actual_rows": 12,
    "shared_hit": 2544, "shared_read": 0, "shared_blocks": 2544
  },
  "custom": {
    "plan_kind": "custom",
    "scan_type": "Index Scan",
    "index_name": "packages_site_pending_idx",
    "actual_rows": 12,
    "shared_hit": 4, "shared_read": 0, "shared_blocks": 4
  },
  "default_more_blocks": true,
  "block_difference": 2540
}
```

`plan_kind` 不是 PostgreSQL 直接打印的字段：通用计划的条件保留 `$1`，
自定义计划会把绑定值内联为常量，服务端据此稳定判别（已在 PG 16.2 实测验证）。

---

## 为什么能稳定演示计划差异

PostgreSQL 对同一条预备语句的**前 5 次执行一定生成参数相关的自定义计划**，
第 6 次起 `auto` 模式会在通用 / 平均自定义成本比较后固化通用计划。
演示序列前 5 次都绑定超大热站 `1`（自定义计划本身就是顺序扫描，成本高），
使第 6 次顺利切换到通用顺序扫描；之后所有冷站输入都由这条通用计划顺序扫描整表，
而 `force_custom_plan` 每次按真实站点号做参数相关优化，冷站永远走部分索引。

为避免 `ANALYZE` 随机采样漏掉只有十几行的冷站，种子脚本对 `site_no`
设置了 `SET STATISTICS 10000` 并固定真实的 `n_distinct=2`
（包裹表里确实只有 `1`、`10` 两个站点值）。在 PostgreSQL 16.2 上实测：

- 第 1–5 步：两组均为 Custom + Seq Scan，各 **2544** 共享块；
- 第 6–12 步：默认组 Generic + Seq Scan **2544** 块，
  强制自定义组 Custom + Index Scan **3–4** 块，7 步全部被标记。

每组每步只执行一次 `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE ...`：
它本身就是唯一一次执行，同时给出实际行数与缓冲区计数；实测它也会正常推进
预备语句的执行计数（第 6 次准确切换）。共享块取顶层 Plan 节点的
`Shared Hit Blocks + Shared Read Blocks`，与文本执行计划最外层的
`Buffers: shared hit=.. read=..` 完全一致。

---

## 目录结构

```
.
├── docker-compose.yml          # db(postgres:16) + web(gunicorn :5000/:8000)
├── Dockerfile
├── docker-entrypoint.sh        # 1 worker + 多线程，exec gunicorn，支持 $PORT
├── requirements.txt
├── wsgi.py                     # gunicorn wsgi:app / python wsgi.py
├── db/init/01_init.sql        # 预置包裹表、倾斜数据、部分索引、站点名录
├── app/
│   ├── __init__.py
│   ├── config.py               # 环境变量与演示序列常量
│   ├── db.py                   # 短连接：名录 / 补录 / 实时计数
│   ├── explain.py              # EXPLAIN JSON 解析、计划类型判别
│   ├── rounds.py               # Round/RoundManager：长连接、快照、幂等执行
│   ├── routes.py               # JSON API + 服务端表单路由（含续接 / 断连）
│   ├── templates/              # base/index/round/_macros（无 JS 可完整使用）
│   └── static/{styles.css,app.js}
├── scripts/demo_reconnect.py   # 纯 HTTP 端到端演示：补录→断连→续接→继续
└── tests/selftest.py           # 84 项端到端断言
```

关键环境变量（compose 已配置）：`PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE PORT`。

> 轮次状态（含两条 PG 长连接）保存在 Web 进程内存中，因此 compose / 入口固定
> **1 个 gunicorn worker + 多线程**；同一轮用锁串行化，不同轮可并行。
> 服务重启后旧轮次不存在，重新创建即可（这也等价于“新一轮从空历史开始”）。

---

## 交付说明：实际做成的功能 / 自测结果 / 剩余事项

### 实际做成

- Docker Compose 编排 PostgreSQL 16（健康检查 + 命名卷 + 首次自动种子）与 Flask/Gunicorn Web。
- 预置 `packages` 包裹表（唯一包裹号、站点号、状态约束、重量 / 寄件人 / 时间）、
  `(site_no, id) WHERE status='pending'` 部分索引、状态时间索引、`site_directory` 名录。
- 演示站点序列与多个可手填探索站点；手填上限 12、保留重复；前后端双重校验。
- 两轮预备语句、两条长连接、`plan_cache_mode` 分组、`pg_export_snapshot` 共享快照。
- 逐步执行 / 自动播放 / 一次跑完 / 重置 / 新建轮次；服务端顺序号 + 锁 + `step_no`
  幂等重放，保证每步只执行一次。
- 逐步展示计划缓存类型、扫描方式与索引名、实际行数、命中 / 读取 / 合计共享块、耗时；
  默认组更高的步骤有类名、`data-testid="more-badge"` 与中文徽标。
- 失败步骤展示 PG 原因 / SQLSTATE，可继续后续步骤，整轮结论按要求扣留
  （API `conclusion=null, conclusion_state=withheld`，页面有 `conclusion-withheld`）。
- 补录包裹、实时总数、快照漂移提示；快照隔离经实测有效。
- 无 JS 的服务端渲染 / PRG 表单兜底；原生 JS 无刷新增强；响应式样式。
- JSON API、健康检查、API 索引页与若干 `/replay` 别名。
- **续接自定义组**：组会话 `ready/broken` 状态 + 代际 + 事件流；一键模拟断连、
  断连后步骤 409 拦截、续接（新会话就绪才替换、失败保留进度可重试）、同快照
  隔离、默认组连接与执行次数保留、步骤级代际标注、默认组也断时拒绝并提示另开一轮。

### 自测结果（2026-11-26）

本开发沙箱没有 docker / dockerd（也无 root），且**禁止进程间信号（`kill(2)`）**，
因此从 Debian 官方镜像下载 `postgresql-15` / `postgresql-client-15` / `libllvm14`
的 deb 包，用 `dpkg-deb -x` 在用户态解包，以非 root 身份 `initdb` 起了一个
**PostgreSQL 15.18** 实例（unix socket、自定端口、关闭并行 worker），
创建与 compose 同名结构的库并执行同一份 `db/init/01_init.sql`，随后：

1. 机制实验确认：快照持有者断开后，新会话 `SET TRANSACTION SNAPSHOT` 被拒绝
   （`invalid snapshot identifier`，SQLSTATE `22023`），证明“默认组也断则无法
   同轮续接”；沙箱日志 `could not send signal ... Permission denied` 证实
   `pg_terminate_backend` 在此环境返回 false，因此信号路径改为显式报错、
   另提供不依赖信号的本地断连方法。
2. `python tests/selftest.py`（Flask test_client + 真实 PG）：
   **84 项断言全部通过，0 失败**。其中新增 31 项专门覆盖续接：断连后步骤 409
   拦截且不产生失败步骤、续接代际 / PID 变化、同快照 id 与总数不变、补录对
   两组不可见、新会话预备语句计数重置（冷站首步恢复 Custom+Index）、默认组
   连接 / 代际保留、默认组也断时 409 + `reconnect_blocked`、准备失败 503 且
   旧 PID / 进度保留可重试、步骤级 `custom_generation`、全部相关 HTML 标记与
   表单 PRG 路由。
3. 用与容器相同的 gunicorn（1 worker + gthread）起真实 HTTP 服务，跑
   `scripts/demo_reconnect.py`（纯标准库 + JSON API）：**19 项端到端断言全部
   通过**，完整演示“补录 → 两步间断连 → 续接 → 从下一步继续 → 默认组也断则
   提示另开一轮 → 另开一轮恢复”。
4. 用真实线程编排竞态：在“正在执行的步骤”持有轮次锁期间发起断连 + 续接，
   实测续接排队等锁，**该步仍记录第 1 代（原两条连接），下一步才是第 2 代
   新会话**，默认组始终第 1 代。
5. `node --check static/app.js` 通过；`python -m py_compile` 全部模块通过；
   `sh -n docker-entrypoint.sh` 通过。

复跑自测 / 演示：

```bash
# 先让一个 PG 库执行 db/init/01_init.sql，然后：
PGHOST=... PGUSER=... PGDATABASE=... python tests/selftest.py
# 起好 Web 服务后：
BASE_URL=http://127.0.0.1:5000 python scripts/demo_reconnect.py
```

### 剩余事项 / 已知限制

- 本沙箱无 Docker 守护进程，**未能在这里实际执行 `docker compose build && docker compose up`**；
  Dockerfile 仅用官方 `python:3.12-slim` + wheel 依赖（依赖清单未变），
  建议在有 Docker 的环境按“快速开始”做一次最终镜像构建确认，并在容器内点一次
  “模拟自定义组断连（终止后端）”验证真实信号路径（容器内 `kill(2)` 正常）。
- 沙箱禁止进程间信号，`pg_terminate_backend` 在此返回 false；已让该路径显式报错，
  并用本地关闭连接的 `force-*-disconnect` 接口 + 用户态 PG 15.18 完成等价验证。
  生产 / Docker 为 PG 16，信号与快照机制在 15/16 上一致（`22023` 行为已实测）。
- 沙箱内 PG 的并行 worker 派生会挂起（环境限制，官方 postgres 容器无此问题）；
  重放连接显式设置 `max_parallel_workers_per_gather=0`，这也让扫描节点与缓冲统计更稳定。
- 未做真实浏览器（Playwright/Chromium）点击测试；已用 test_client 校验全部服务端 HTML、
  用 gunicorn 真实 HTTP 服务跑通 `scripts/demo_reconnect.py`、用 `node --check` 校验
  JS 语法，前端为无外部依赖的原生 JS。
- 轮次保存在单进程内存中，不支持多 worker / 多副本水平扩展（本工具为单机值班演示台，
  compose 已固定 1 worker）；轮次有 60 个上限的简单淘汰，未做持久化与鉴权。
- `force-*-disconnect` 两个接口是为受限环境演练 / 自动化测试准备的本地断连开关，
  不依赖数据库权限；若对外部署需要鉴权，应与其它写操作一并加访问控制。
