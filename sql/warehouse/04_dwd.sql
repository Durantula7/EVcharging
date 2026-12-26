-- ============================================================================
-- Hive DWD layer (Role B, local pseudo-distributed Hadoop: HDFS + YARN + Tez 0.10.5)
-- Storage: ORC + ZSTD, PARTITIONED BY dt, CLUSTERED BY (grid_id) INTO 16 BUCKETS.
-- Sources: cpw_ods.ods_power_15min / ods_vehicle_15min / ods_pile_15min (HDFS)
-- Targets: dwd_power_15min, dwd_vehicle_15min, dwd_pile_long, tri_aligned
-- Rules (v1.2 §6.1): power negative retained+dirty; vehicle DISTINCT dedupe
--   (2079 duplicate rows on 09-07) + drop invalid grid_id (join dim_grid);
--   pile 55-col wide -> 12 rows grid x slot x pile_type; tri_aligned left join from
--   pile side, missing flags, 0.5 kW tolerance check.
-- ============================================================================
SET hive.exec.dynamic.partition=true;
SET hive.exec.dynamic.partition.mode=nonstrict;
SET hive.auto.convert.join=false;
SET hive.exec.parallel=false;
SET hive.merge.tezfiles=false;

-- ---------------------------------------------------------------------------
-- 1) dwd_power_15min
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_dwd.dwd_power_15min (
  grid_id      STRING,
  data_date    STRING,
  p96          STRING,
  slot         INT,
  time_idx     INT,
  horizon      INT,
  charge_load  DOUBLE,
  pv_gen       DOUBLE,
  station_load DOUBLE,
  dirty        TINYINT
)
PARTITIONED BY (dt STRING)
CLUSTERED BY (grid_id) INTO 16 BUCKETS
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_dwd.dwd_power_15min PARTITION (dt)
SELECT
  grid_id, data_date, p96, slot, time_idx, horizon, charge_load, pv_gen, station_load,
  CAST(CASE WHEN charge_load < 0 OR station_load < 0 OR pv_gen < 0 THEN 1 ELSE 0 END AS TINYINT) AS dirty,
  dt
FROM cpw_ods.ods_power_15min;

-- ---------------------------------------------------------------------------
-- 2) dwd_vehicle_15min: dedupe (exact duplicates verified equal to key dup) + invalid grid filter
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_dwd.dwd_vehicle_15min (
  start_time_15min STRING,
  grid_id          STRING,
  vehicle_type     STRING,
  num_vehicle      DOUBLE,
  num_vehicle_d    DOUBLE,
  num_vehicle_p    DOUBLE,
  num_vehicle_c    DOUBLE,
  avg_soc          DOUBLE,
  slot             INT
)
PARTITIONED BY (dt STRING)
CLUSTERED BY (grid_id) INTO 16 BUCKETS
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_dwd.dwd_vehicle_15min PARTITION (dt)
SELECT
  v.start_time_15min, v.grid_id, v.vehicle_type,
  v.num_vehicle, v.num_vehicle_d, v.num_vehicle_p, v.num_vehicle_c, v.avg_soc,
  -- NOTE: Hive 4.1 CAST('yyyy-MM-dd HH:mm' AS TIMESTAMP) drops the time part (returns 00:00),
  -- so derive hour/minute from the fixed-width string instead of TIMESTAMP functions.
  CAST(substr(v.start_time_15min, 12, 2) AS INT) * 4
    + CAST(CAST(substr(v.start_time_15min, 15, 2) AS INT) / 15 AS INT) + 1 AS slot,
  v.dt
FROM (
  SELECT DISTINCT
    start_time_15min, grid_id, vehicle_type,
    num_vehicle, num_vehicle_d, num_vehicle_p, num_vehicle_c, avg_soc, dt
  FROM cpw_ods.ods_vehicle_15min
) v
JOIN cpw_dim.dim_grid g ON g.grid_id = v.grid_id;

-- ---------------------------------------------------------------------------
-- 3) dwd_pile_long: 55-col wide -> 12 pile types per grid x slot
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_dwd.dwd_pile_long (
  grid_id       STRING,
  p96           STRING,
  slot          INT,
  time_idx      INT,
  horizon       INT,
  pile_type     STRING,
  pile_total    BIGINT,
  pile_occupied DOUBLE,
  pile_free     DOUBLE,
  pile_power    DOUBLE,
  swap_orders   DOUBLE,
  dirty         TINYINT
)
PARTITIONED BY (dt STRING)
CLUSTERED BY (grid_id) INTO 16 BUCKETS
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_dwd.dwd_pile_long PARTITION (dt)
SELECT
  grid_id, p96, slot, time_idx, horizon, pile_type,
  pile_total, pile_occupied, pile_free, pile_power, swap_orders,
  CAST(CASE WHEN ABS(CAST(pile_total AS DOUBLE) - (pile_occupied + pile_free)) > 1e-6
              OR pile_power < 0 THEN 1 ELSE 0 END AS TINYINT) AS dirty,
  dt
FROM (
  SELECT
    o.grid_id, o.p96, o.slot, o.time_idx, o.horizon, o.swap_orders, o.dt,
    st.pile_type, CAST(st.pile_total AS BIGINT) AS pile_total,
    CAST(st.pile_occupied AS DOUBLE) AS pile_occupied,
    CAST(st.pile_free AS DOUBLE) AS pile_free,
    CAST(st.pile_power AS DOUBLE) AS pile_power
  FROM cpw_ods.ods_pile_15min o
  LATERAL VIEW stack(12,
    'v2g_30',  v2g_30_t,  v2g_30_o,  v2g_30_f,  v2g_30_p,
    'v2g_60',  v2g_60_t,  v2g_60_o,  v2g_60_f,  v2g_60_p,
    'v2g_120', v2g_120_t, v2g_120_o, v2g_120_f, v2g_120_p,
    'v2g_inf', v2g_inf_t, v2g_inf_o, v2g_inf_f, v2g_inf_p,
    'ac',      ac_t,      ac_o,      ac_f,      ac_p,
    'dc_30',   dc_30_t,   dc_30_o,   dc_30_f,   dc_30_p,
    'dc_60',   dc_60_t,   dc_60_o,   dc_60_f,   dc_60_p,
    'dc_120',  dc_120_t,  dc_120_o,  dc_120_f,  dc_120_p,
    'dc_250',  dc_250_t,  dc_250_o,  dc_250_f,  dc_250_p,
    'dc_480',  dc_480_t,  dc_480_o,  dc_480_f,  dc_480_p,
    'dc_1k',   dc_1k_t,   dc_1k_o,   dc_1k_f,   dc_1k_p,
    'dc_inf',  dc_inf_t,  dc_inf_o,  dc_inf_f,  dc_inf_p
  ) st AS pile_type, pile_total, pile_occupied, pile_free, pile_power
) x;

-- ---------------------------------------------------------------------------
-- 4) tri_aligned: pile side backbone left join power + vehicle; tolerance audit
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_dwd.tri_aligned (
  grid_id             STRING,
  slot                INT,
  pile_power_sum      DOUBLE,
  pile_total          BIGINT,
  pile_occupied       DOUBLE,
  pile_free           DOUBLE,
  charge_load         DOUBLE,
  station_load        DOUBLE,
  pv_gen              DOUBLE,
  veh_count           DOUBLE,
  charging_veh_count  DOUBLE,
  avg_soc             DOUBLE,
  missing_power       TINYINT,
  missing_vehicle     TINYINT,
  missing_pile        TINYINT,
  dirty               TINYINT,
  diff_kw             DOUBLE,
  within_tolerance    TINYINT
)
PARTITIONED BY (dt STRING)
CLUSTERED BY (grid_id) INTO 16 BUCKETS
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_dwd.tri_aligned PARTITION (dt)
SELECT
  pl.grid_id, pl.slot, pl.pile_power_sum, pl.pile_total, pl.pile_occupied, pl.pile_free,
  p.charge_load, p.station_load, p.pv_gen,
  v.veh_count, v.charging_veh_count, v.avg_soc,
  CAST(CASE WHEN p.grid_id IS NULL THEN 1 ELSE 0 END AS TINYINT) AS missing_power,
  CAST(CASE WHEN v.grid_id IS NULL THEN 1 ELSE 0 END AS TINYINT) AS missing_vehicle,
  CAST(0 AS TINYINT) AS missing_pile,
  CAST(CASE WHEN pl.dirty = 1 OR COALESCE(p.dirty, 0) = 1 THEN 1 ELSE 0 END AS TINYINT) AS dirty,
  CASE WHEN p.charge_load IS NULL THEN NULL
       ELSE ABS(pl.pile_power_sum - p.charge_load) END AS diff_kw,
  CAST(CASE WHEN p.charge_load IS NOT NULL
             AND ABS(pl.pile_power_sum - p.charge_load) <= 0.5 THEN 1 ELSE 0 END AS TINYINT) AS within_tolerance,
  pl.dt
FROM (
  SELECT
    grid_id, slot, dt,
    SUM(pile_power) AS pile_power_sum,
    CAST(SUM(pile_total) AS BIGINT) AS pile_total,
    SUM(pile_occupied) AS pile_occupied,
    SUM(pile_free) AS pile_free,
    MAX(dirty) AS dirty
  FROM cpw_dwd.dwd_pile_long
  GROUP BY grid_id, slot, dt
) pl
LEFT JOIN cpw_dwd.dwd_power_15min p
  ON p.grid_id = pl.grid_id AND p.slot = pl.slot AND p.dt = pl.dt
LEFT JOIN (
  SELECT
    grid_id, slot, dt,
    SUM(num_vehicle) AS veh_count,
    SUM(num_vehicle_c) AS charging_veh_count,
    SUM(COALESCE(avg_soc, 0) * COALESCE(num_vehicle, 0)) / NULLIF(SUM(num_vehicle), 0) AS avg_soc
  FROM cpw_dwd.dwd_vehicle_15min
  GROUP BY grid_id, slot, dt
) v ON v.grid_id = pl.grid_id AND v.slot = pl.slot AND v.dt = pl.dt;
