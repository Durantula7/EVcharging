-- ============================================================================
-- Hive `cpw_app` logical views corresponding to B-owned offline whitelist objects
-- (v1.2 §7.1 01-12). MySQL `cpw_app` holds the canonical tables for REST/Agent;
-- these Hive views give C's `hive_query` tool the same logical names on Hive.
-- Note: `date` is a reserved word in Hive. Views expose `data_date` + partition column `dt`
-- (YYYYMMDD) and also a backtick-quoted `date` (YYYY-MM-DD) alias so MySQL-dialect
-- SELECTs such as WHERE `date`='2026-09-07' work unchanged on Hive.
-- ============================================================================
CREATE DATABASE IF NOT EXISTS cpw_app;

DROP VIEW IF EXISTS cpw_app.dim_grid;
CREATE VIEW cpw_app.dim_grid AS
SELECT grid_id, xzq_name AS district, jd_name AS street,
       centroid_x AS lng, centroid_y AS lat, big_grid_id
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

DROP VIEW IF EXISTS cpw_app.dws_panel;
CREATE VIEW cpw_app.dws_panel AS
SELECT grid_id, slot, charge_load_kw, station_load_kw, pv_gen_kw, veh_count,
       charging_veh_count, pile_occupied, capacity_kw, missing_power, missing_vehicle,
       missing_pile, dirty, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_dws.dws_panel;

DROP VIEW IF EXISTS cpw_app.ads_kpi;
CREATE VIEW cpw_app.ads_kpi AS
SELECT energy_kwh, peak_load_kw, peak_slot, load_ratio, avg_charge_load_kw, capacity_kw,
       normal_capacity_kw, pile_count, normal_pile_count, grid_count, grid_with_pile_count,
       district_count, street_count, outage_missing_rate_all, outage_missing_rate_piled,
       outage_missing_rate_all_observed, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_kpi;

DROP VIEW IF EXISTS cpw_app.ads_district_supply;
CREATE VIEW cpw_app.ads_district_supply AS
SELECT district, energy_kwh, pile_count, capacity_kw, load_ratio, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_district_supply;

DROP VIEW IF EXISTS cpw_app.ads_street_daily;
CREATE VIEW cpw_app.ads_street_daily AS
SELECT district, street, energy_kwh, pile_count, capacity_kw, load_ratio, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_street_daily;

DROP VIEW IF EXISTS cpw_app.ads_grid_heatmap;
CREATE VIEW cpw_app.ads_grid_heatmap AS
SELECT grid_id, energy_kwh, avg_charge_load_kw, load_ratio, avg_veh_count,
       avg_charging_veh_count, pile_count, capacity_kw, valid_slots, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_grid_heatmap;

DROP VIEW IF EXISTS cpw_app.ads_grid_gap;
CREATE VIEW cpw_app.ads_grid_gap AS
SELECT grid_id, gap_score, idle_score, demand_score, supply_score, pressure_score, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_grid_gap;

DROP VIEW IF EXISTS cpw_app.ads_pile_structure;
CREATE VIEW cpw_app.ads_pile_structure AS
SELECT group_key, pile_count, capacity_kw, count_share, capacity_share, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_pile_structure;

DROP VIEW IF EXISTS cpw_app.ads_quality;
CREATE VIEW cpw_app.ads_quality AS
SELECT metric_key, numerator, denominator, metric_value, unit, source_table, note, dt,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS data_date,
       concat(substr(dt, 1, 4), '-', substr(dt, 5, 2), '-', substr(dt, 7, 2)) AS `date`
FROM cpw_ads.ads_quality;
