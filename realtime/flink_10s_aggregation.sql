-- ============================================================================
-- 10 秒实时流 → 15 分钟滚动窗口聚合（Flink SQL 1.20 参考写法，按实际集群修改连接参数）
--   cpw-power   : 每 10 秒一条功率采样（恒定值 = 该 15 分钟平均功率）
--                 → 窗口 AVG(charge_load) = 15 分钟平均功率（kW），与离线 charge_load 一致
--   cpw-vehicle : 每 10 秒一条车流（15 分钟车流量均分到 90 个节拍）
--                 → 窗口 SUM(num_vehicle) / SUM(num_vehicle_c) = 15 分钟车流合计，与离线一致
-- ============================================================================
SET 'table.local-time-zone' = 'Asia/Shanghai';

CREATE TABLE cpw_vehicle_10s (
  event_ts       BIGINT,
  run_id         STRING,
  is_control     BOOLEAN,
  grid_id        STRING,
  vehicle_type   STRING,
  num_vehicle    DOUBLE,
  num_vehicle_c  DOUBLE,
  avg_soc        DOUBLE,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka', 'topic' = 'cpw-vehicle',
  'properties.bootstrap.servers' = 'localhost:9092',
  'properties.group.id' = 'cpw-10s-vehicle',
  'scan.startup.mode' = 'earliest-offset',
  'format' = 'json', 'json.ignore-parse-errors' = 'true'
);

CREATE TABLE cpw_power_10s (
  event_ts       BIGINT,
  run_id         STRING,
  is_control     BOOLEAN,
  grid_id        STRING,
  charge_load    DOUBLE,
  station_load   DOUBLE,
  pv_gen         DOUBLE,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka', 'topic' = 'cpw-power',
  'properties.bootstrap.servers' = 'localhost:9092',
  'properties.group.id' = 'cpw-10s-power',
  'scan.startup.mode' = 'earliest-offset',
  'format' = 'json', 'json.ignore-parse-errors' = 'true'
);

-- 仅用于本机 print 排查。Kafka 落库运行使用 ../infra/flink/window.sql 或 window-compressed.sql。
CREATE TEMPORARY VIEW power_events AS
SELECT run_id, grid_id, charge_load, rowtime FROM cpw_power_10s
WHERE is_control IS NULL OR is_control = FALSE;
CREATE TEMPORARY VIEW vehicle_events AS
SELECT run_id, grid_id, num_vehicle, num_vehicle_c, rowtime FROM cpw_vehicle_10s
WHERE is_control IS NULL OR is_control = FALSE;

CREATE TABLE rt_grid_window_print (
  side          STRING,
  run_id        STRING,
  tick_count    BIGINT,
  window_start  TIMESTAMP_LTZ(3),
  window_end    TIMESTAMP_LTZ(3),
  grid_id       STRING,
  charge_load   DOUBLE,
  veh           DOUBLE,
  chg_veh       DOUBLE
) WITH ('connector' = 'print');

INSERT INTO rt_grid_window_print
SELECT 'power', run_id, COUNT(*), window_start, window_end, grid_id,
       AVG(charge_load), CAST(NULL AS DOUBLE), CAST(NULL AS DOUBLE)
FROM TABLE(TUMBLE(TABLE power_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id, run_id
UNION ALL
SELECT 'vehicle', run_id, COUNT(*), window_start, window_end, grid_id,
       CAST(NULL AS DOUBLE), SUM(num_vehicle), SUM(num_vehicle_c)
FROM TABLE(TUMBLE(TABLE vehicle_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id, run_id;
