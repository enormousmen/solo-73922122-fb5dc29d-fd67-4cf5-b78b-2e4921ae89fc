-- ============================================================================
-- 冷热站点 · 待分拣查询重放台 —— PostgreSQL 预置库
--
-- 数据被刻意做成严重倾斜：
--   * 1 号站（北部枢纽，热站）有 200000 件待分拣包裹；
--   * 10 号站（老城网点，冷站）只有 12 件待分拣包裹；
--   * 11 号站是新接入站点，包裹表里还没有它的包裹（可手填验证 0 行场景）。
--
-- packages.site_no 实际只有 1、10 两个不同值（n_distinct=2 是真实统计）。
-- 这让通用计划对 “site_no = $1” 做出偏大的行数估计，从而选择顺序扫描；
-- 而绑定了真实冷站点号的自定义计划会选择部分索引扫描。
--
-- 同一条预备语句：
--   * 前 5 次执行，PostgreSQL 一定生成参数相关的自定义计划；
--   * 第 6 次起，auto 计划缓存固化为通用计划（本组数据上即顺序扫描整表），
--     于是后续冷站点步骤中，默认组访问的共享块数量比强制自定义组高几个数量级。
--
-- 本脚本会被官方 postgres 镜像在首次初始化时自动执行
-- （挂载到 /docker-entrypoint-initdb.d）。手工重复执行也安全。
-- ============================================================================

DROP TABLE IF EXISTS packages CASCADE;
DROP TABLE IF EXISTS site_directory CASCADE;

CREATE TABLE packages (
    id           BIGSERIAL    PRIMARY KEY,
    package_no   TEXT         NOT NULL UNIQUE,
    site_no      INTEGER      NOT NULL,
    status       TEXT         NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'sorted', 'in_transit')),
    weight_kg    NUMERIC(8,2),
    sender       TEXT,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- 业务最常用的部分索引：只覆盖待分拣包裹，并按站点 + 主键有序
CREATE INDEX packages_site_pending_idx
    ON packages (site_no, id)
    WHERE status = 'pending';

CREATE INDEX packages_status_created_idx
    ON packages (status, created_at DESC);

-- ----------------------------------------------------------------------------
-- 预置数据（确定性生成，不使用 random()，保证演示效果可复现）
-- ----------------------------------------------------------------------------

-- 热站 1：200000 件待分拣包裹
INSERT INTO packages (package_no, site_no, status, weight_kg, sender, created_at)
SELECT
    'PKGH' || lpad(g::text, 10, '0'),
    1,
    'pending',
    round((10 + (g % 900))::numeric / 10, 2),
    'HOT-HUB-SENDER-' || lpad((g % 37)::text, 3, '0'),
    now() - (g || ' seconds')::interval
FROM generate_series(1, 200000) AS g;

-- 热站 1 的 6000 件已分拣历史包裹（状态分布更真实，占比很小）
INSERT INTO packages (package_no, site_no, status, weight_kg, sender, created_at)
SELECT
    'PKGS' || lpad(g::text, 10, '0'),
    1,
    'sorted',
    round((5 + (g % 500))::numeric / 10, 2),
    'SORTED-SENDER-' || lpad((g % 19)::text, 3, '0'),
    now() - (86400 + g || ' seconds')::interval
FROM generate_series(1, 6000) AS g;

-- 冷站 10：12 件待分拣包裹，外加 40 件已分拣历史
INSERT INTO packages (package_no, site_no, status, weight_kg, sender, created_at)
SELECT
    'PKGC10P' || lpad(g::text, 5, '0'),
    10,
    'pending',
    round((1 + g * 0.3)::numeric, 2),
    'COLD-SHOP-10',
    now() - (g * 600 || ' seconds')::interval
FROM generate_series(1, 12) AS g;

INSERT INTO packages (package_no, site_no, status, weight_kg, sender, created_at)
SELECT
    'PKGC10S' || lpad(g::text, 5, '0'),
    10,
    'sorted',
    round((1 + (g % 80) * 0.1)::numeric, 2),
    'COLD-SHOP-10',
    now() - (172800 + g * 300 || ' seconds')::interval
FROM generate_series(1, 40) AS g;

-- site_no 实际只有 1、10 两个值。提高采样目标并固定 n_distinct=2，
-- 避免 ANALYZE 随机采样漏掉只有几十行的冷站，保证不同环境计划稳定。
ALTER TABLE packages ALTER COLUMN site_no SET STATISTICS 10000;
ALTER TABLE packages ALTER COLUMN site_no SET (n_distinct = 2);

ANALYZE packages;

-- 站点名录（供页面 / 接口读取；11 号站尚无包裹，用于演示 0 行场景）
CREATE TABLE site_directory (
    site_no     INTEGER PRIMARY KEY,
    site_name   TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('hot', 'cold', 'empty')),
    note        TEXT
);

INSERT INTO site_directory (site_no, site_name, kind, note) VALUES
    (1,  '北部枢纽转运中心', 'hot',   '超大型热站，预置 200000 件待分拣包裹'),
    (10, '老城网点',         'cold',  '小型冷站，预置 12 件待分拣包裹'),
    (11, '滨河新代办点',     'empty', '新接入站点，当前无包裹，可手填验证 0 行场景');
