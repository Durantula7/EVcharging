-- Local Hive 4.1 ADS layer + cpw_app logical views (Role B, v1.2 §6.1 / §7.1)
-- Source: cpw_ods external tables over mounted /data CSV (see 01_ods.sql).
-- Full DWD/DWS are produced by the local Python ETL into MySQL cpw_app; this Hive path
-- provides real HiveServer2 verification for detail scans + city KPI + whitelisted views.

-- 1) City power by (dt, slot) from ODS all 7 days
DROP TABLE IF EXISTS cpw_ads.ads_power_slot;
CREATE TABLE cpw_ads.ads_power_slot STORED AS ORC AS
SELECT dt, slot, SUM(charge_load) AS city_charge_load, COUNT(*) AS grid_rows
FROM cpw_ods.ods_power_15min
GROUP BY dt, slot;

-- 2) City daily KPI (energy_kwh = SUM(charge_load) * 0.25; peak/slot = max simultaneous sum)
DROP TABLE IF EXISTS cpw_ads.ads_kpi;
CREATE TABLE cpw_ads.ads_kpi STORED AS ORC AS
SELECT s.dt AS dt,
       ROUND(SUM(s.city_charge_load) * 0.25, 2) AS energy_kwh,
       ROUND(MAX(s.city_charge_load), 1) AS peak_load_kw,
       MAX(CASE WHEN s.city_charge_load = p.peak THEN s.slot END) AS peak_slot
FROM cpw_ads.ads_power_slot s
JOIN (SELECT dt, MAX(city_charge_load) AS peak FROM cpw_ads.ads_power_slot GROUP BY dt) p
  ON s.dt = p.dt
GROUP BY s.dt, p.peak;

-- 3) Whitelisted logical views in cpw_app (only tables verified from Hive)
DROP VIEW IF EXISTS cpw_app.dim_grid;
CREATE VIEW cpw_app.dim_grid AS
SELECT grid_id,
       xzq_name    AS district,
       jd_name     AS street,
       centroid_x  AS lng,
       centroid_y  AS lat,
       big_grid_id AS big_grid_id
FROM cpw_dim.dim_grid;

DROP VIEW IF EXISTS cpw_app.dim_pile_info;
CREATE VIEW cpw_app.dim_pile_info AS
SELECT pile_id, station_id, grid_id, pile_type, rated_power_kw, status, operator, build_year
FROM cpw_dim.dim_pile_info;

DROP VIEW IF EXISTS cpw_app.dim_station_info;
CREATE VIEW cpw_app.dim_station_info AS
SELECT station_id, grid_id, operator, v2g_capable, pile_cnt AS pile_count, total_power_kw
FROM cpw_dim.dim_station_info;

DROP VIEW IF EXISTS cpw_app.dim_grid_pile_profile;
CREATE VIEW cpw_app.dim_grid_pile_profile AS
SELECT grid_id, pile_type, pile_cnt AS pile_count, swap_station
FROM cpw_dim.dim_grid_pile_profile;

DROP VIEW IF EXISTS cpw_app.ads_kpi;
CREATE VIEW cpw_app.ads_kpi AS
SELECT CONCAT(SUBSTR(k.dt, 1, 4), '-', SUBSTR(k.dt, 5, 2), '-', SUBSTR(k.dt, 7, 2)) AS `date`,
       k.energy_kwh,
       k.peak_load_kw,
       k.peak_slot,
       ROUND((k.energy_kwh / 24.0) / c.cap, 8) AS load_ratio,
       c.cap AS capacity_kw,
       c.pile_count AS pile_count
FROM cpw_ads.ads_kpi k
CROSS JOIN (
  SELECT SUM(rated_power_kw) AS cap, COUNT(*) AS pile_count FROM cpw_dim.dim_pile_info
) c;
