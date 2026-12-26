-- ============================================================================
-- Hive ADS layer (Role B, v1.2 §7.1 06-12) from DWD/DWS/dims on HDFS.
-- All tables: ORC + ZSTD, PARTITIONED BY dt (7 days: 20260901..20260907).
-- Spark JDBC (infra/spark/sync_hive_to_mysql.py) reads these ORC tables and
-- overwrites cpw_app.ads_* in MySQL.
-- Formulas match infra/etl/build_all_tables.py (local Python ETL).
-- ============================================================================
SET hive.exec.dynamic.partition=true;
SET hive.exec.dynamic.partition.mode=nonstrict;
SET hive.auto.convert.join=false;
SET hive.exec.parallel=false;
SET hive.merge.tezfiles=false;

-- 1) staging: city power sum per (dt, slot)
CREATE TABLE IF NOT EXISTS cpw_ads.stg_power_slot (
  slot INT,
  city_charge_load DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.stg_power_slot PARTITION (dt)
SELECT slot, SUM(charge_load) AS city_charge_load, dt
FROM cpw_dwd.dwd_power_15min
GROUP BY slot, dt;

-- 1b) staging: outage-window (slot 69-80) observed cells per dt, used by ads_kpi + ads_quality
CREATE TABLE IF NOT EXISTS cpw_ads.stg_outage (
  all_observed   BIGINT,
  piled_observed BIGINT
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.stg_outage PARTITION (dt)
SELECT COUNT(*) AS all_observed,
       SUM(CASE WHEN g.piled = 1 THEN 1 ELSE 0 END) AS piled_observed,
       p.dt
FROM cpw_dwd.dwd_power_15min p
LEFT JOIN (SELECT grid_id, CASE WHEN SUM(pile_cnt) > 0 THEN 1 ELSE 0 END AS piled
           FROM cpw_dim.dim_grid_pile_profile GROUP BY grid_id) g
  ON g.grid_id = p.grid_id
WHERE p.slot BETWEEN 69 AND 80
GROUP BY p.dt;

-- 1c) staging: power audit counters per dt (negative charge/station/pv rows)
CREATE TABLE IF NOT EXISTS cpw_ads.stg_power_stats (
  raw_rows      BIGINT,
  negative_rows BIGINT
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.stg_power_stats PARTITION (dt)
SELECT COUNT(*) AS raw_rows,
       SUM(CASE WHEN charge_load < 0 OR station_load < 0 OR pv_gen < 0 THEN 1 ELSE 0 END) AS negative_rows,
       dt
FROM cpw_dwd.dwd_power_15min
GROUP BY dt;

-- 1d) staging: pile audit counters per dt (negative _p rows, _t != _o + _f rows)
CREATE TABLE IF NOT EXISTS cpw_ads.stg_pile_stats (
  raw_rows            BIGINT,
  negative_rows       BIGINT,
  balance_error_rows  BIGINT
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.stg_pile_stats PARTITION (dt)
SELECT COUNT(*) AS raw_rows,
       SUM(CASE WHEN COALESCE(v2g_30_p, 0) < 0 OR COALESCE(v2g_60_p, 0) < 0 OR COALESCE(v2g_120_p, 0) < 0
                  OR COALESCE(v2g_inf_p, 0) < 0 OR COALESCE(ac_p, 0) < 0 OR COALESCE(dc_30_p, 0) < 0
                  OR COALESCE(dc_60_p, 0) < 0 OR COALESCE(dc_120_p, 0) < 0 OR COALESCE(dc_250_p, 0) < 0
                  OR COALESCE(dc_480_p, 0) < 0 OR COALESCE(dc_1k_p, 0) < 0 OR COALESCE(dc_inf_p, 0) < 0
                THEN 1 ELSE 0 END) AS negative_rows,
       SUM(CASE WHEN ABS(COALESCE(v2g_30_t, 0) - (COALESCE(v2g_30_o, 0) + COALESCE(v2g_30_f, 0))) > 1e-6
                  OR ABS(COALESCE(v2g_60_t, 0) - (COALESCE(v2g_60_o, 0) + COALESCE(v2g_60_f, 0))) > 1e-6
                  OR ABS(COALESCE(v2g_120_t, 0) - (COALESCE(v2g_120_o, 0) + COALESCE(v2g_120_f, 0))) > 1e-6
                  OR ABS(COALESCE(v2g_inf_t, 0) - (COALESCE(v2g_inf_o, 0) + COALESCE(v2g_inf_f, 0))) > 1e-6
                  OR ABS(COALESCE(ac_t, 0) - (COALESCE(ac_o, 0) + COALESCE(ac_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_30_t, 0) - (COALESCE(dc_30_o, 0) + COALESCE(dc_30_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_60_t, 0) - (COALESCE(dc_60_o, 0) + COALESCE(dc_60_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_120_t, 0) - (COALESCE(dc_120_o, 0) + COALESCE(dc_120_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_250_t, 0) - (COALESCE(dc_250_o, 0) + COALESCE(dc_250_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_480_t, 0) - (COALESCE(dc_480_o, 0) + COALESCE(dc_480_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_1k_t, 0) - (COALESCE(dc_1k_o, 0) + COALESCE(dc_1k_f, 0))) > 1e-6
                  OR ABS(COALESCE(dc_inf_t, 0) - (COALESCE(dc_inf_o, 0) + COALESCE(dc_inf_f, 0))) > 1e-6
                THEN 1 ELSE 0 END) AS balance_error_rows,
       dt
FROM cpw_ods.ods_pile_15min
GROUP BY dt;

-- 1e) staging: vehicle audit counters per dt
--     dedup_rows = distinct (start_time_15min, grid_id, vehicle_type) keys (keep-first semantics);
--     valid_rows = rows kept in cpw_dwd.dwd_vehicle_15min after grid validation.
CREATE TABLE IF NOT EXISTS cpw_ads.stg_vehicle_stats (
  raw_rows   BIGINT,
  dedup_rows BIGINT,
  valid_rows BIGINT
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.stg_vehicle_stats PARTITION (dt)
SELECT r.raw_rows, r.dedup_rows, COALESCE(v.valid_rows, 0) AS valid_rows, r.dt
FROM (
  SELECT dt,
         COUNT(*) AS raw_rows,
         COUNT(DISTINCT concat_ws('|', start_time_15min, grid_id, vehicle_type)) AS dedup_rows
  FROM cpw_ods.ods_vehicle_15min
  GROUP BY dt
) r
LEFT JOIN (
  SELECT dt, COUNT(*) AS valid_rows
  FROM cpw_dwd.dwd_vehicle_15min
  GROUP BY dt
) v ON v.dt = r.dt;

-- ---------------------------------------------------------------------------
-- 06 ads_kpi
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_kpi (
  energy_kwh DOUBLE,
  peak_load_kw DOUBLE,
  peak_slot INT,
  load_ratio DOUBLE,
  avg_charge_load_kw DOUBLE,
  capacity_kw DOUBLE,
  normal_capacity_kw DOUBLE,
  pile_count INT,
  normal_pile_count INT,
  grid_count INT,
  grid_with_pile_count INT,
  district_count INT,
  street_count INT,
  outage_missing_rate_all DOUBLE,
  outage_missing_rate_piled DOUBLE,
  outage_missing_rate_all_observed DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_kpi PARTITION (dt)
SELECT
  k.energy_kwh,
  k.peak_load_kw,
  k.peak_slot,
  CASE WHEN dims.capacity_kw > 0 THEN (k.energy_kwh / 24.0) / dims.capacity_kw ELSE NULL END AS load_ratio,
  k.energy_kwh / 24.0 AS avg_charge_load_kw,
  dims.capacity_kw,
  dims.normal_capacity_kw,
  dims.pile_count,
  dims.normal_pile_count,
  dims.grid_count,
  dims.grid_with_pile_count,
  dims.district_count,
  dims.street_count,
  CASE WHEN k.dt = '20260907' THEN CAST(5000 * 12 - COALESCE(obs.piled_observed, 0) AS DOUBLE) / (28110 * 12) ELSE NULL END,
  CASE WHEN k.dt = '20260907' THEN CAST(5000 * 12 - COALESCE(obs.piled_observed, 0) AS DOUBLE) / (5000 * 12) ELSE NULL END,
  CASE WHEN k.dt = '20260907' THEN CAST(28110 * 12 - COALESCE(obs.all_observed, 0) AS DOUBLE) / (28110 * 12) ELSE NULL END,
  k.dt
FROM (
  SELECT dt,
         SUM(city_charge_load) * 0.25 AS energy_kwh,
         MAX(city_charge_load) AS peak_load_kw,
         CAST(MAX(CASE WHEN city_charge_load = peak_load THEN slot END) AS INT) AS peak_slot
  FROM (
    SELECT s.dt, s.slot, s.city_charge_load, m.peak_load
    FROM cpw_ads.stg_power_slot s
    JOIN (SELECT dt, MAX(city_charge_load) AS peak_load FROM cpw_ads.stg_power_slot GROUP BY dt) m
      ON m.dt = s.dt
  ) x
  GROUP BY dt
) k
CROSS JOIN (
  SELECT
    cap.capacity_kw, ncap.normal_capacity_kw, cap.pile_count, ncap.normal_pile_count,
    gd.grid_count, gd.district_count, gd.street_count, gp.grid_with_pile_count
  FROM (SELECT SUM(rated_power_kw) AS capacity_kw, COUNT(*) AS pile_count FROM cpw_dim.dim_pile_info) cap
  CROSS JOIN (SELECT SUM(CASE WHEN status = '正常' THEN rated_power_kw ELSE 0 END) AS normal_capacity_kw,
                     SUM(CASE WHEN status = '正常' THEN 1 ELSE 0 END) AS normal_pile_count
              FROM cpw_dim.dim_pile_info) ncap
  CROSS JOIN (SELECT COUNT(*) AS grid_count, COUNT(DISTINCT xzq_name) AS district_count,
                     COUNT(DISTINCT jd_name) AS street_count FROM cpw_dim.dim_grid) gd
  CROSS JOIN (SELECT COUNT(*) AS grid_with_pile_count FROM (
                SELECT grid_id FROM cpw_dim.dim_grid_pile_profile GROUP BY grid_id HAVING SUM(pile_cnt) > 0
              ) t) gp
) dims
LEFT JOIN cpw_ads.stg_outage obs ON obs.dt = k.dt;

-- ---------------------------------------------------------------------------
-- 07 ads_district_supply
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_district_supply (
  district STRING,
  energy_kwh DOUBLE,
  pile_count INT,
  capacity_kw DOUBLE,
  load_ratio DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_district_supply PARTITION (dt)
SELECT
  ds.district,
  COALESCE(e.energy_kwh, 0.0) AS energy_kwh,
  CAST(COALESCE(pl.pile_count, 0) AS INT) AS pile_count,
  COALESCE(pl.capacity_kw, 0.0) AS capacity_kw,
  CASE WHEN COALESCE(pl.capacity_kw, 0.0) > 0 THEN (COALESCE(e.energy_kwh, 0.0) / 24.0) / pl.capacity_kw ELSE NULL END AS load_ratio,
  d.dt
FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
CROSS JOIN (SELECT DISTINCT xzq_name AS district FROM cpw_dim.dim_grid) ds
LEFT JOIN (
  SELECT p.dt, g.xzq_name AS district, SUM(p.charge_load) * 0.25 AS energy_kwh
  FROM cpw_dwd.dwd_power_15min p
  JOIN cpw_dim.dim_grid g ON g.grid_id = p.grid_id
  GROUP BY p.dt, g.xzq_name
) e ON e.dt = d.dt AND e.district = ds.district
LEFT JOIN (
  SELECT g.xzq_name AS district, COUNT(*) AS pile_count, SUM(pi.rated_power_kw) AS capacity_kw
  FROM cpw_dim.dim_pile_info pi
  JOIN cpw_dim.dim_grid g ON g.grid_id = pi.grid_id
  GROUP BY g.xzq_name
) pl ON pl.district = ds.district;

-- ---------------------------------------------------------------------------
-- 08 ads_street_daily
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_street_daily (
  district STRING,
  street STRING,
  energy_kwh DOUBLE,
  pile_count INT,
  capacity_kw DOUBLE,
  load_ratio DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_street_daily PARTITION (dt)
SELECT
  gs.district,
  gs.street,
  COALESCE(e.energy_kwh, 0.0) AS energy_kwh,
  CAST(COALESCE(pl.pile_count, 0) AS INT) AS pile_count,
  COALESCE(pl.capacity_kw, 0.0) AS capacity_kw,
  CASE WHEN COALESCE(pl.capacity_kw, 0.0) > 0 THEN (COALESCE(e.energy_kwh, 0.0) / 24.0) / pl.capacity_kw ELSE NULL END AS load_ratio,
  d.dt
FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
CROSS JOIN (SELECT DISTINCT xzq_name AS district, jd_name AS street FROM cpw_dim.dim_grid) gs
LEFT JOIN (
  SELECT p.dt, g.xzq_name AS district, g.jd_name AS street, SUM(p.charge_load) * 0.25 AS energy_kwh
  FROM cpw_dwd.dwd_power_15min p
  JOIN cpw_dim.dim_grid g ON g.grid_id = p.grid_id
  GROUP BY p.dt, g.xzq_name, g.jd_name
) e ON e.dt = d.dt AND e.district = gs.district AND e.street = gs.street
LEFT JOIN (
  SELECT g.xzq_name AS district, g.jd_name AS street, COUNT(*) AS pile_count, SUM(pi.rated_power_kw) AS capacity_kw
  FROM cpw_dim.dim_pile_info pi
  JOIN cpw_dim.dim_grid g ON g.grid_id = pi.grid_id
  GROUP BY g.xzq_name, g.jd_name
) pl ON pl.district = gs.district AND pl.street = gs.street;

-- ---------------------------------------------------------------------------
-- 09 ads_grid_heatmap (all 28,110 grids x 7 days = 196,770 rows)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_grid_heatmap (
  grid_id STRING,
  energy_kwh DOUBLE,
  avg_charge_load_kw DOUBLE,
  load_ratio DOUBLE,
  avg_veh_count DOUBLE,
  avg_charging_veh_count DOUBLE,
  pile_count INT,
  capacity_kw DOUBLE,
  valid_slots INT
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_grid_heatmap PARTITION (dt)
SELECT
  g.grid_id,
  COALESCE(pw.sum_charge, 0.0) * 0.25 AS energy_kwh,
  COALESCE(pw.sum_charge, 0.0) / 96.0 AS avg_charge_load_kw,
  CASE WHEN prof.piled = 1 AND COALESCE(cap.capacity_kw, 0.0) > 0 AND COALESCE(pw.valid_slots, 0) > 0
       THEN (COALESCE(pw.sum_charge, 0.0) / 96.0) / cap.capacity_kw ELSE NULL END AS load_ratio,
  v.avg_veh_count,
  v.avg_chg_count AS avg_charging_veh_count,
  CAST(COALESCE(cap.pile_count, 0) AS INT) AS pile_count,
  COALESCE(cap.capacity_kw, 0.0) AS capacity_kw,
  CAST(COALESCE(pw.valid_slots, 0) AS INT) AS valid_slots,
  d.dt
FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
CROSS JOIN cpw_dim.dim_grid g
LEFT JOIN (
  SELECT dt, grid_id, SUM(charge_load) AS sum_charge, COUNT(charge_load) AS valid_slots
  FROM cpw_dwd.dwd_power_15min
  GROUP BY dt, grid_id
) pw ON pw.dt = d.dt AND pw.grid_id = g.grid_id
LEFT JOIN (
  SELECT dt, grid_id, AVG(veh_count) AS avg_veh_count, AVG(chg_veh) AS avg_chg_count
  FROM (
    SELECT dt, grid_id, slot, SUM(num_vehicle) AS veh_count, SUM(num_vehicle_c) AS chg_veh
    FROM cpw_dwd.dwd_vehicle_15min
    GROUP BY dt, grid_id, slot
  ) t
  GROUP BY dt, grid_id
) v ON v.dt = d.dt AND v.grid_id = g.grid_id
LEFT JOIN (
  SELECT grid_id, COUNT(*) AS pile_count, SUM(rated_power_kw) AS capacity_kw
  FROM cpw_dim.dim_pile_info
  GROUP BY grid_id
) cap ON cap.grid_id = g.grid_id
LEFT JOIN (
  SELECT grid_id, 1 AS piled
  FROM cpw_dim.dim_grid_pile_profile
  GROUP BY grid_id HAVING SUM(pile_cnt) > 0
) prof ON prof.grid_id = g.grid_id;

-- ---------------------------------------------------------------------------
-- 10 ads_grid_gap (all 28,110 grids x 7 days)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_grid_gap (
  grid_id STRING,
  gap_score DOUBLE,
  idle_score DOUBLE,
  demand_score DOUBLE,
  supply_score DOUBLE,
  pressure_score DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_grid_gap PARTITION (dt)
SELECT
  h.grid_id,
  LEAST(100.0, GREATEST(0.0,
    0.45 * s.demand_score + 0.25 * (100.0 - s.supply_score) + 0.30 * s.pressure_score)) AS gap_score,
  CASE WHEN h.pile_count > 0 AND h.load_ratio IS NOT NULL THEN 100.0 - s.pressure_score ELSE NULL END AS idle_score,
  s.demand_score,
  s.supply_score,
  s.pressure_score,
  h.dt
FROM cpw_ads.ads_grid_heatmap h
JOIN (
  SELECT
    h.dt, h.grid_id,
    LEAST(100.0, GREATEST(0.0, COALESCE(h.avg_veh_count, 0.0) / vp.p99_veh * 100.0)) AS demand_score,
    LEAST(100.0, GREATEST(0.0,
      CASE WHEN h.pile_count > 0 AND mp.median_pile > 0 THEN h.pile_count / mp.median_pile * 100.0 ELSE 0.0 END)) AS supply_score,
    LEAST(100.0, GREATEST(0.0,
      CASE WHEN h.pile_count > 0 AND h.load_ratio IS NOT NULL AND lp.p99_lr > 0
           THEN h.load_ratio / lp.p99_lr * 100.0 ELSE 0.0 END)) AS pressure_score
  FROM cpw_ads.ads_grid_heatmap h
  -- Exact linear-interpolation quantiles (same as pandas/numpy Series.quantile):
  -- sorted 1..n values at rank pos=(n-1)*p: x[floor(pos)+1] + frac*(x[floor(pos)+2]-x[floor(pos)+1]).
  JOIN (
    SELECT dt,
      MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
      + (pos - FLOOR(pos)) * (
          COALESCE(MAX(CASE WHEN rn = FLOOR(pos) + 2 THEN val END), MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END))
          - MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
        ) AS p99_veh
    FROM (
      SELECT dt, val,
             ROW_NUMBER() OVER (PARTITION BY dt ORDER BY val) AS rn,
             (cnt - 1) * 0.99 AS pos
      FROM (
        SELECT dt, avg_veh_count AS val, COUNT(*) OVER (PARTITION BY dt) AS cnt
        FROM cpw_ads.ads_grid_heatmap
        WHERE avg_veh_count IS NOT NULL
      ) vp0
    ) vp1
    WHERE rn IN (FLOOR(pos) + 1, FLOOR(pos) + 2)
    GROUP BY dt, pos
  ) vp ON vp.dt = h.dt
  JOIN (
    SELECT dt,
      MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
      + (pos - FLOOR(pos)) * (
          COALESCE(MAX(CASE WHEN rn = FLOOR(pos) + 2 THEN val END), MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END))
          - MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
        ) AS median_pile
    FROM (
      SELECT dt, val,
             ROW_NUMBER() OVER (PARTITION BY dt ORDER BY val) AS rn,
             (cnt - 1) * 0.5 AS pos
      FROM (
        SELECT dt, CAST(pile_count AS DOUBLE) AS val, COUNT(*) OVER (PARTITION BY dt) AS cnt
        FROM cpw_ads.ads_grid_heatmap
        WHERE pile_count > 0
      ) mp0
    ) mp1
    WHERE rn IN (FLOOR(pos) + 1, FLOOR(pos) + 2)
    GROUP BY dt, pos
  ) mp ON mp.dt = h.dt
  JOIN (
    SELECT dt,
      MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
      + (pos - FLOOR(pos)) * (
          COALESCE(MAX(CASE WHEN rn = FLOOR(pos) + 2 THEN val END), MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END))
          - MAX(CASE WHEN rn = FLOOR(pos) + 1 THEN val END)
        ) AS p99_lr
    FROM (
      SELECT dt, val,
             ROW_NUMBER() OVER (PARTITION BY dt ORDER BY val) AS rn,
             (cnt - 1) * 0.99 AS pos
      FROM (
        SELECT dt, load_ratio AS val, COUNT(*) OVER (PARTITION BY dt) AS cnt
        FROM cpw_ads.ads_grid_heatmap
        WHERE pile_count > 0 AND load_ratio IS NOT NULL
      ) lp0
    ) lp1
    WHERE rn IN (FLOOR(pos) + 1, FLOOR(pos) + 2)
    GROUP BY dt, pos
  ) lp ON lp.dt = h.dt
) s ON s.dt = h.dt AND s.grid_id = h.grid_id;

-- ---------------------------------------------------------------------------
-- 11 ads_pile_structure (4 groups x 7 days)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_pile_structure (
  group_key STRING,
  pile_count INT,
  capacity_kw DOUBLE,
  count_share DOUBLE,
  capacity_share DOUBLE
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_pile_structure PARTITION (dt)
SELECT
  g.group_key,
  CAST(g.pile_count AS INT) AS pile_count,
  g.capacity_kw,
  g.pile_count / tot.total_count AS count_share,
  g.capacity_kw / tot.total_capacity AS capacity_share,
  d.dt
FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
CROSS JOIN (
  SELECT group_key, COUNT(*) AS pile_count, SUM(rated_power_kw) AS capacity_kw
  FROM (
    SELECT rated_power_kw,
      CASE WHEN pile_type = 'ac' THEN 'ac'
           WHEN pile_type IN ('dc_30', 'dc_60', 'dc_120', 'dc_250', 'dc_480', 'dc_1k') THEN 'dc'
           WHEN pile_type IN ('v2g_30', 'v2g_60', 'v2g_120') THEN 'v2g'
           ELSE 'unlimited' END AS group_key
    FROM cpw_dim.dim_pile_info
  ) t
  GROUP BY group_key
) g
CROSS JOIN (
  SELECT COUNT(*) AS total_count, SUM(rated_power_kw) AS total_capacity FROM cpw_dim.dim_pile_info
) tot;

-- ---------------------------------------------------------------------------
-- 12 ads_quality (16 audit metrics per dt; fault-window metrics only for 20260907)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpw_ads.ads_quality (
  metric_key STRING,
  numerator DOUBLE,
  denominator DOUBLE,
  metric_value DOUBLE,
  unit STRING,
  source_table STRING,
  note STRING
)
PARTITIONED BY (dt STRING)
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_ads.ads_quality PARTITION (dt)
SELECT metric_key, numerator, denominator, metric_value, unit, source_table, note, dt
FROM (
  -- capacity metrics (all 7 days)
  SELECT 'capacity_kw' AS metric_key, CAST(NULL AS DOUBLE) AS numerator, CAST(NULL AS DOUBLE) AS denominator,
         c.cap AS metric_value, 'kW' AS unit, 'dim_pile_info' AS source_table,
         'rated_power_kw 全量求和' AS note, d.dt AS dt
  FROM (SELECT SUM(rated_power_kw) AS cap FROM cpw_dim.dim_pile_info) c
  CROSS JOIN (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  UNION ALL
  SELECT 'normal_capacity_kw', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
         n.ncap, 'kW', 'dim_pile_info', 'status=正常 的额定功率求和', d.dt
  FROM (SELECT SUM(CASE WHEN status = '正常' THEN rated_power_kw ELSE 0 END) AS ncap FROM cpw_dim.dim_pile_info) n
  CROSS JOIN (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  UNION ALL
  SELECT 'capacity_diff_ratio', c.cap - n.ncap, c.cap, (c.cap - n.ncap) / c.cap, 'ratio', 'dim_pile_info',
         '（全量容量 - 正常容量）÷ 全量容量', d.dt
  FROM (SELECT SUM(rated_power_kw) AS cap FROM cpw_dim.dim_pile_info) c
  CROSS JOIN (SELECT SUM(CASE WHEN status = '正常' THEN rated_power_kw ELSE 0 END) AS ncap FROM cpw_dim.dim_pile_info) n
  CROSS JOIN (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  UNION ALL
  -- outage window slot 69-80 (20260907 only; NULL on other days), from stg_outage
  SELECT 'outage_slot_start', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN 69.0 ELSE NULL END AS DOUBLE), 'slot', '01-数据/ods/power',
         '2026-09-07 故障窗口起始 slot', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  UNION ALL
  SELECT 'outage_slot_end', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN 80.0 ELSE NULL END AS DOUBLE), 'slot', '01-数据/ods/power',
         '2026-09-07 故障窗口结束 slot', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  UNION ALL
  SELECT 'outage_missing_rate_all',
         CAST(CASE WHEN d.dt = '20260907' THEN 5000 * 12 - COALESCE(o.piled_observed, 0) ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN 28110 * 12 ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN (5000 * 12 - COALESCE(o.piled_observed, 0)) / (28110 * 12) ELSE NULL END AS DOUBLE),
         'ratio', '01-数据/ods/power', '有桩缺测格数 ÷ (28,110 × 12)，任务书全量口径', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_outage o ON o.dt = d.dt
  UNION ALL
  SELECT 'outage_missing_rate_piled',
         CAST(CASE WHEN d.dt = '20260907' THEN 5000 * 12 - COALESCE(o.piled_observed, 0) ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN 5000 * 12 ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN (5000 * 12 - COALESCE(o.piled_observed, 0)) / (5000 * 12) ELSE NULL END AS DOUBLE),
         'ratio', '01-数据/ods/power', '有桩缺测格数 ÷ (5,000 × 12)', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_outage o ON o.dt = d.dt
  UNION ALL
  SELECT 'outage_missing_rate_all_observed',
         CAST(CASE WHEN d.dt = '20260907' THEN 28110 * 12 - COALESCE(o.all_observed, 0) ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN 28110 * 12 ELSE NULL END AS DOUBLE),
         CAST(CASE WHEN d.dt = '20260907' THEN (28110 * 12 - COALESCE(o.all_observed, 0)) / (28110 * 12) ELSE NULL END AS DOUBLE),
         'ratio', '01-数据/ods/power', '全网格实际缺测格数 ÷ (28,110 × 12)', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_outage o ON o.dt = d.dt
  UNION ALL
  -- dirty/duplicate audit counters from staging tables (all 7 days)
  SELECT 'negative_pile_rows', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
         CAST(COALESCE(ps.negative_rows, 0) AS DOUBLE), 'rows', '01-数据/ods/pile',
         '任一桩型 _p < 0 的行数（保留并标记 dirty）', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_pile_stats ps ON ps.dt = d.dt
  UNION ALL
  SELECT 'negative_power_rows', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE),
         CAST(COALESCE(pw.negative_rows, 0) AS DOUBLE), 'rows', '01-数据/ods/power',
         'charge_load/station_load/pv_gen 任一 < 0 的行数（保留并标记 dirty）', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_power_stats pw ON pw.dt = d.dt
  UNION ALL
  SELECT 'vehicle_duplicate_rows',
         CAST(COALESCE(vs.raw_rows, 0) - COALESCE(vs.dedup_rows, 0) AS DOUBLE),
         CAST(COALESCE(vs.raw_rows, 0) AS DOUBLE),
         CAST(COALESCE(vs.raw_rows, 0) - COALESCE(vs.dedup_rows, 0) AS DOUBLE),
         'rows', '01-数据/ods/vehicle', '按 (时间戳, grid_id, vehicle_type) 重复行数（保留首行）', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_vehicle_stats vs ON vs.dt = d.dt
  UNION ALL
  SELECT 'invalid_vehicle_grid_rows',
         CAST(COALESCE(vs.dedup_rows, 0) - COALESCE(vs.valid_rows, 0) AS DOUBLE),
         CAST(COALESCE(vs.raw_rows, 0) AS DOUBLE),
         CAST(COALESCE(vs.dedup_rows, 0) - COALESCE(vs.valid_rows, 0) AS DOUBLE),
         'rows', '01-数据/ods/vehicle', 'grid_id 不在 dim_grid 的全量行数（去重后，已过滤）', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_vehicle_stats vs ON vs.dt = d.dt
  UNION ALL
  SELECT 'pile_balance_error_rows',
         CAST(COALESCE(ps.balance_error_rows, 0) AS DOUBLE), CAST(COALESCE(ps.raw_rows, 0) AS DOUBLE),
         CAST(COALESCE(ps.balance_error_rows, 0) AS DOUBLE), 'rows', '01-数据/ods/pile',
         '任一桩型 _t != _o + _f 的行数', d.dt
  FROM (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
  LEFT JOIN cpw_ads.stg_pile_stats ps ON ps.dt = d.dt
  UNION ALL
  -- pile vs power reconciliation from tri_aligned
  SELECT 'aligned_count', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE), CAST(ta.aligned_count AS DOUBLE),
         'cells', 'pile vs power', '桩侧与网侧同 (grid_id, slot) 均存在记录的对账格数', ta.dt
  FROM (
    SELECT dt, SUM(CASE WHEN missing_power = 0 THEN 1 ELSE 0 END) AS aligned_count
    FROM cpw_dwd.tri_aligned GROUP BY dt
  ) ta
  UNION ALL
  SELECT 'median_diff_kw', CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE), ta.median_diff_kw,
         'kW', 'pile vs power', '|Σ_pile(_p) - charge_load| 中位数', ta.dt
  FROM (
    SELECT dt, percentile_approx(CASE WHEN missing_power = 0 THEN diff_kw ELSE NULL END, 0.5) AS median_diff_kw
    FROM cpw_dwd.tri_aligned GROUP BY dt
  ) ta
  UNION ALL
  SELECT 'over_1kw_count', CAST(NULL AS DOUBLE), CAST(ta.aligned_count AS DOUBLE), CAST(ta.over_1kw_count AS DOUBLE),
         'cells', 'pile vs power', '|Σ_pile(_p) - charge_load| > 1 kW 的格数', ta.dt
  FROM (
    SELECT dt, SUM(CASE WHEN missing_power = 0 THEN 1 ELSE 0 END) AS aligned_count,
           SUM(CASE WHEN missing_power = 0 AND diff_kw > 1.0 THEN 1 ELSE 0 END) AS over_1kw_count
    FROM cpw_dwd.tri_aligned GROUP BY dt
  ) ta
) q;
