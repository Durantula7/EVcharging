-- ============================================================================
-- Hive DWS layer: dws_panel = 5,000 piled grids x 96 slots x 7 days = 3,360,000 rows
-- Storage: ORC + ZSTD, PARTITIONED BY dt, CLUSTERED BY (grid_id) INTO 16 BUCKETS.
-- Skeleton generated from dim_grid_pile_profile (>0 pile_cnt) x cpw_dim.dim_slot (1..96) x dt;
-- each side (power, vehicle, pile) is left joined independently with missing flags.
-- ============================================================================
SET hive.exec.dynamic.partition=true;
SET hive.exec.dynamic.partition.mode=nonstrict;
SET hive.auto.convert.join=false;
SET hive.exec.parallel=false;
SET hive.merge.tezfiles=false;

CREATE TABLE IF NOT EXISTS cpw_dws.dws_panel (
  grid_id             STRING,
  slot                INT,
  charge_load_kw      DOUBLE,
  station_load_kw     DOUBLE,
  pv_gen_kw           DOUBLE,
  veh_count           DOUBLE,
  charging_veh_count  DOUBLE,
  pile_occupied       DOUBLE,
  capacity_kw         DOUBLE,
  missing_power       TINYINT,
  missing_vehicle     TINYINT,
  missing_pile        TINYINT,
  dirty               TINYINT
)
PARTITIONED BY (dt STRING)
CLUSTERED BY (grid_id) INTO 16 BUCKETS
STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');

INSERT OVERWRITE TABLE cpw_dws.dws_panel PARTITION (dt)
SELECT
  g.grid_id,
  s.slot,
  p.charge_load,
  p.station_load,
  p.pv_gen,
  v.veh_count,
  v.charging_veh_count,
  pl.pile_occupied,
  COALESCE(cap.capacity_kw, 0.0) AS capacity_kw,
  CAST(CASE WHEN p.grid_id IS NULL THEN 1 ELSE 0 END AS TINYINT) AS missing_power,
  CAST(CASE WHEN v.grid_id IS NULL THEN 1 ELSE 0 END AS TINYINT) AS missing_vehicle,
  CAST(CASE WHEN pl.grid_id IS NULL THEN 1 ELSE 0 END AS TINYINT) AS missing_pile,
  CAST(CASE WHEN COALESCE(pl.dirty, 0) = 1 OR COALESCE(p.dirty, 0) = 1 THEN 1 ELSE 0 END AS TINYINT) AS dirty,
  d.dt
FROM (
  SELECT grid_id FROM cpw_dim.dim_grid_pile_profile
  GROUP BY grid_id HAVING SUM(pile_cnt) > 0
) g
CROSS JOIN (SELECT DISTINCT dt FROM cpw_ods.ods_power_15min) d
CROSS JOIN cpw_dim.dim_slot s
LEFT JOIN cpw_dwd.dwd_power_15min p
  ON p.grid_id = g.grid_id AND p.slot = s.slot AND p.dt = d.dt
LEFT JOIN (
  SELECT
    grid_id, slot, dt,
    SUM(num_vehicle) AS veh_count,
    SUM(num_vehicle_c) AS charging_veh_count
  FROM cpw_dwd.dwd_vehicle_15min
  GROUP BY grid_id, slot, dt
) v ON v.grid_id = g.grid_id AND v.slot = s.slot AND v.dt = d.dt
LEFT JOIN (
  SELECT
    grid_id, slot, dt,
    SUM(pile_occupied) AS pile_occupied,
    MAX(dirty) AS dirty
  FROM cpw_dwd.dwd_pile_long
  GROUP BY grid_id, slot, dt
) pl ON pl.grid_id = g.grid_id AND pl.slot = s.slot AND pl.dt = d.dt
LEFT JOIN (
  SELECT grid_id, SUM(rated_power_kw) AS capacity_kw
  FROM cpw_dim.dim_pile_info
  GROUP BY grid_id
) cap ON cap.grid_id = g.grid_id;
