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
| `DELETE /api/rounds/<id>` | 关闭长连接并删除轮次 |
| `GET /api/rounds/<id>/drift` | `snapshot_total` vs 最新已提交 `live_total` |
| `POST /api/packages` | 补录并提交包裹 `{"site_no":10,"sender":"..."}` |
| `GET /api/packages` | 最新包裹与实时总数 |

同时保留了无 JS 的表单路由：`POST /rounds`（以及 `POST /replay`）、
`GET /rounds/<id>`、`POST /rounds/<id>/steps|run-all|reset`、`POST /packages`。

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
│   ├── routes.py               # JSON API + 服务端表单路由
│   ├── templates/              # base/index/round/_macros（无 JS 可完整使用）
│   └── static/{styles.css,app.js}
└── tests/selftest.py           # 53 项端到端断言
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

### 自测结果（2026-11-26）

本开发沙箱没有 docker / dockerd（也无 root），因此使用 `pgserver` 提供的
**PostgreSQL 16.2** 二进制在用户态起库，创建与 compose 同名结构的库并执行同一份
`db/init/01_init.sql`，随后：

1. 先做了 6 组机制实验，确认：`EXPLAIN ANALYZE EXECUTE` 会推进预备语句计数并在第 6 次
   切换；可用 `$1` vs 内联常量判别 Generic/Custom；顶层 Plan 缓冲数等于权威 Buffers 行；
   `pg_export_snapshot` + `SET TRANSACTION SNAPSHOT` 下并发提交的插入对两组不可见；
   非法输入 / 运行时错误可经 SAVEPOINT 恢复且不计入预热次数。
2. `python tests/selftest.py`（Flask test_client + 真实 PG）：
   **53 项断言全部通过，0 失败**，覆盖健康检查 / 预置 / 输入校验 / 完整 12 步计划切换与
   7 个标记步 / 行数与缓冲阈值 / 结论 / 幂等重放 / 乱序 409 / reset 空历史 /
   快照漂移与补录隔离 / 失败原因与扣留结论 / 全部服务端 HTML 标记（含“计划类型 /
   扫描方式 / 返回行数 / 共享块访问量”文案）/ 表单 PRG / 静态资源。
3. 用与容器相同的 gunicorn（1 worker + gthread）起真实 HTTP 服务复测通过；
   两个相同 `step_no=1` 的并发 POST 结果为 `[executed once, replayed]`、历史只有 1 步，
   验证了竞态下的恰好一次。
4. `node --check static/app.js` 通过；`sh -n docker-entrypoint.sh` 通过；
   `docker-compose.yml` 通过 YAML 解析；最终代码再次跑全套自测仍为 53/53。

复跑自测：

```bash
# 先让一个 PG16 库执行 db/init/01_init.sql，然后：
PGHOST=... PGUSER=... PGDATABASE=... python tests/selftest.py
```

### 剩余事项 / 已知限制

- 本沙箱无 Docker 守护进程，**未能在这里实际执行 `docker compose build && docker compose up`**；
  Dockerfile 仅用官方 `python:3.12-slim` + wheel 依赖，compose 已通过 YAML 校验，
  建议在有 Docker 的环境按“快速开始”做一次最终镜像构建确认。
- 沙箱内 PG 的并行 worker 派生会挂起（环境限制，官方 postgres 容器无此问题）；
  重放连接显式设置 `max_parallel_workers_per_gather=0`，这也让扫描节点与缓冲统计更稳定。
- 未做真实浏览器（Playwright/Chromium）点击测试；已用 test_client 校验全部服务端 HTML、
  用 `node --check` 校验 JS 语法，前端为无外部依赖的原生 JS。
- 轮次保存在单进程内存中，不支持多 worker / 多副本水平扩展（本工具为单机值班演示台，
  compose 已固定 1 worker）；轮次有 60 个上限的简单淘汰，未做持久化与鉴权。
