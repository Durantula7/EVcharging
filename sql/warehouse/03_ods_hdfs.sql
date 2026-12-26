-- Hive cluster (HDFS 3.4.1) ODS / DIM external tables over /cpw (uploaded by infra/scripts/hdfs_upload.sh)
CREATE DATABASE IF NOT EXISTS cpw_dim;
CREATE DATABASE IF NOT EXISTS cpw_ods;
CREATE DATABASE IF NOT EXISTS cpw_dwd;
CREATE DATABASE IF NOT EXISTS cpw_dws;
CREATE DATABASE IF NOT EXISTS cpw_ads;
CREATE DATABASE IF NOT EXISTS cpw_app;

-- DIM (4 tables)
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_dim.dim_grid (
  jd_name STRING, xzq_name STRING, centroid_x DOUBLE, centroid_y DOUBLE,
  x_row INT, y_row INT, grid_id STRING,
  ln2 DOUBLE, la2 DOUBLE, ln3 DOUBLE, la3 DOUBLE, ln4 DOUBLE, la4 DOUBLE,
  ln5 DOUBLE, la5 DOUBLE, ln1 DOUBLE, la1 DOUBLE, big_grid_id STRING
) ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/dim/sh_grid_500m'
TBLPROPERTIES ('skip.header.line.count'='1');
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_dim.dim_pile_info (
  pile_id STRING, station_id STRING, grid_id STRING, pile_type STRING,
  rated_power_kw DOUBLE, operator STRING, build_year INT, status STRING
) ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/dim/pile_info'
TBLPROPERTIES ('skip.header.line.count'='1');
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_dim.dim_station_info (
  station_id STRING, station_name STRING, grid_id STRING, xzq_name STRING,
  operator STRING, pile_cnt INT, total_power_kw DOUBLE, build_year INT, v2g_capable INT
) ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/dim/station_info'
TBLPROPERTIES ('skip.header.line.count'='1');
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_dim.dim_grid_pile_profile (
  grid_id STRING, pile_type STRING, pile_cnt INT, swap_station INT
) ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/dim/grid_pile_profile'
TBLPROPERTIES ('skip.header.line.count'='1');

-- ODS power (9 cols, partitioned by dt)
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_ods.ods_power_15min (
  grid_id STRING, data_date STRING, p96 STRING, slot INT, time_idx INT, horizon INT,
  charge_load DOUBLE, pv_gen DOUBLE, station_load DOUBLE
) PARTITIONED BY (dt STRING)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/ods/power'
TBLPROPERTIES ('skip.header.line.count'='1');
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260901') LOCATION '/cpw/ods/power/dt=20260901';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260902') LOCATION '/cpw/ods/power/dt=20260902';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260903') LOCATION '/cpw/ods/power/dt=20260903';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260904') LOCATION '/cpw/ods/power/dt=20260904';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260905') LOCATION '/cpw/ods/power/dt=20260905';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260906') LOCATION '/cpw/ods/power/dt=20260906';
ALTER TABLE cpw_ods.ods_power_15min ADD IF NOT EXISTS PARTITION (dt='20260907') LOCATION '/cpw/ods/power/dt=20260907';

-- ODS vehicle (8 cols; 20260903..20260907 are double-nested directories)
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_ods.ods_vehicle_15min (
  start_time_15min STRING, grid_id STRING, vehicle_type STRING,
  num_vehicle DOUBLE, num_vehicle_d DOUBLE, num_vehicle_p DOUBLE,
  num_vehicle_c DOUBLE, avg_soc DOUBLE
) PARTITIONED BY (dt STRING)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/ods/vehicle'
TBLPROPERTIES ('skip.header.line.count'='1');
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260901') LOCATION '/cpw/ods/vehicle/dt=20260901';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260902') LOCATION '/cpw/ods/vehicle/dt=20260902';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260903') LOCATION '/cpw/ods/vehicle/dt=20260903';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260904') LOCATION '/cpw/ods/vehicle/dt=20260904';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260905') LOCATION '/cpw/ods/vehicle/dt=20260905';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260906') LOCATION '/cpw/ods/vehicle/dt=20260906';
ALTER TABLE cpw_ods.ods_vehicle_15min ADD IF NOT EXISTS PARTITION (dt='20260907') LOCATION '/cpw/ods/vehicle/dt=20260907';

-- ODS pile (55 cols, partitioned by dt)
CREATE EXTERNAL TABLE IF NOT EXISTS cpw_ods.ods_pile_15min (
  grid_id STRING,
  d STRING,
  p96 STRING,
  slot INT,
  time_idx INT,
  horizon INT,
  v2g_30_t BIGINT,
  v2g_30_o DOUBLE,
  v2g_30_f DOUBLE,
  v2g_30_p DOUBLE,
  v2g_60_t BIGINT,
  v2g_60_o DOUBLE,
  v2g_60_f DOUBLE,
  v2g_60_p DOUBLE,
  v2g_120_t BIGINT,
  v2g_120_o DOUBLE,
  v2g_120_f DOUBLE,
  v2g_120_p DOUBLE,
  v2g_inf_t BIGINT,
  v2g_inf_o DOUBLE,
  v2g_inf_f DOUBLE,
  v2g_inf_p DOUBLE,
  ac_t BIGINT,
  ac_o DOUBLE,
  ac_f DOUBLE,
  ac_p DOUBLE,
  dc_30_t BIGINT,
  dc_30_o DOUBLE,
  dc_30_f DOUBLE,
  dc_30_p DOUBLE,
  dc_60_t BIGINT,
  dc_60_o DOUBLE,
  dc_60_f DOUBLE,
  dc_60_p DOUBLE,
  dc_120_t BIGINT,
  dc_120_o DOUBLE,
  dc_120_f DOUBLE,
  dc_120_p DOUBLE,
  dc_250_t BIGINT,
  dc_250_o DOUBLE,
  dc_250_f DOUBLE,
  dc_250_p DOUBLE,
  dc_480_t BIGINT,
  dc_480_o DOUBLE,
  dc_480_f DOUBLE,
  dc_480_p DOUBLE,
  dc_1k_t BIGINT,
  dc_1k_o DOUBLE,
  dc_1k_f DOUBLE,
  dc_1k_p DOUBLE,
  dc_inf_t BIGINT,
  dc_inf_o DOUBLE,
  dc_inf_f DOUBLE,
  dc_inf_p DOUBLE,
  swap_orders DOUBLE
) PARTITIONED BY (dt STRING)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' STORED AS TEXTFILE
LOCATION '/cpw/ods/pile'
TBLPROPERTIES ('skip.header.line.count'='1');
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260901') LOCATION '/cpw/ods/pile/dt=20260901';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260902') LOCATION '/cpw/ods/pile/dt=20260902';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260903') LOCATION '/cpw/ods/pile/dt=20260903';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260904') LOCATION '/cpw/ods/pile/dt=20260904';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260905') LOCATION '/cpw/ods/pile/dt=20260905';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260906') LOCATION '/cpw/ods/pile/dt=20260906';
ALTER TABLE cpw_ods.ods_pile_15min ADD IF NOT EXISTS PARTITION (dt='20260907') LOCATION '/cpw/ods/pile/dt=20260907';

-- 96-slot helper table (slot codes 1..96). Built from the first ODS power day so
-- Tez never needs a FROM-less SELECT (which fails on the local dummy_path).
CREATE TABLE IF NOT EXISTS cpw_dim.dim_slot (
  slot INT
) STORED AS ORC
TBLPROPERTIES ('orc.compress' = 'ZSTD');
INSERT OVERWRITE TABLE cpw_dim.dim_slot
SELECT DISTINCT slot FROM cpw_ods.ods_power_15min WHERE dt = '20260901' ORDER BY slot;
