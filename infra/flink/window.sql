-- ============================================================================
-- Flink 1.20 SQL 实时窗口作业骨架（挂载路径：/opt/flink/sql/window.sql）
-- 归属：Role B（依据《开发与协作指南.md》§6.2）
-- 说明：
--   1. 容器内 Kafka 地址使用 broker:19092（宿主机生成器使用 localhost:9092）
--   2. 车侧与网侧独立做 15 分钟滚动窗口聚合，避免 INNER JOIN 丢掉单侧有效网格
--   3. 正式运行前需挂载与 Flink 1.20 匹配的 flink-sql-connector-kafka JAR（不入库）
-- ============================================================================
SET 'table.local-time-zone' = 'Asia/Shanghai';
SET 'table.exec.source.idle-timeout' = '5 s';

CREATE TABLE cpw_vehicle_10s (
  event_ts       BIGINT,
  grid_id        STRING,
  vehicle_type   STRING,
  num_vehicle    DOUBLE,
  num_vehicle_c  DOUBLE,
  avg_soc        DOUBLE,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-vehicle',
  'properties.bootstrap.servers' = 'broker:19092',
  'properties.group.id' = 'cpw-10s-vehicle',
  'scan.startup.mode' = 'earliest-offset',
  'format' = 'json',
  'json.ignore-parse-errors' = 'true'
);

CREATE TABLE cpw_power_10s (
  event_ts       BIGINT,
  grid_id        STRING,
  charge_load    DOUBLE,
  station_load   DOUBLE,
  pv_gen         DOUBLE,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-power',
  'properties.bootstrap.servers' = 'broker:19092',
  'properties.group.id' = 'cpw-10s-power',
  'scan.startup.mode' = 'earliest-offset',
  'format' = 'json',
  'json.ignore-parse-errors' = 'true'
);

CREATE TABLE cpw_window_agg_sink (
  side          STRING,
  window_start  TIMESTAMP_LTZ(3),
  window_end    TIMESTAMP_LTZ(3),
  grid_id       STRING,
  charge_load   DOUBLE,
  veh           DOUBLE,
  chg_veh       DOUBLE
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-window-agg',
  'properties.bootstrap.servers' = 'broker:19092',
  'format' = 'json'
);

-- Provisional side output: CUMULATE emits cumulative partial aggregates every 30s
-- inside the current 15-minute window (window_end < window_start + 15min).
-- Only completed TUMBLE windows go to cpw-window-agg (final alerts/compare);
-- partial rows go to cpw-window-partial (phase=provisional, no final missing judgment).
CREATE TABLE cpw_window_partial_sink (
  side          STRING,
  window_start  TIMESTAMP_LTZ(3),
  window_end    TIMESTAMP_LTZ(3),
  grid_id       STRING,
  charge_load   DOUBLE,
  veh           DOUBLE,
  chg_veh       DOUBLE
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-window-partial',
  'properties.bootstrap.servers' = 'broker:19092',
  'format' = 'json'
);

-- 分侧独立输出至 cpw-window-agg，由独立消费进程按 (grid_id, window_start) 补齐 5,000 有桩格并幂等写入 MySQL rt_grid_15min
-- Flink SQL Client 的 STATEMENT SET 语法为 BEGIN STATEMENT SET; ... END;
BEGIN STATEMENT SET;
INSERT INTO cpw_window_agg_sink
SELECT
  'power' AS side,
  window_start,
  window_end,
  grid_id,
  AVG(charge_load) AS charge_load,
  CAST(NULL AS DOUBLE) AS veh,
  CAST(NULL AS DOUBLE) AS chg_veh
FROM TABLE(TUMBLE(TABLE cpw_power_10s, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id;

INSERT INTO cpw_window_agg_sink
SELECT
  'vehicle' AS side,
  window_start,
  window_end,
  grid_id,
  CAST(NULL AS DOUBLE) AS charge_load,
  SUM(num_vehicle) AS veh,
  SUM(num_vehicle_c) AS chg_veh
FROM TABLE(TUMBLE(TABLE cpw_vehicle_10s, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id;

-- ---- Provisional partial aggregates (v1.2 §6.2): step=30s, max window=15min ----
INSERT INTO cpw_window_partial_sink
SELECT
  'power' AS side,
  window_start,
  window_end,
  grid_id,
  AVG(charge_load) AS charge_load,
  CAST(NULL AS DOUBLE) AS veh,
  CAST(NULL AS DOUBLE) AS chg_veh
FROM TABLE(CUMULATE(TABLE cpw_power_10s, DESCRIPTOR(rowtime), INTERVAL '30' SECOND, INTERVAL '15' MINUTE))
WHERE window_end < window_start + INTERVAL '15' MINUTE
GROUP BY window_start, window_end, grid_id;

INSERT INTO cpw_window_partial_sink
SELECT
  'vehicle' AS side,
  window_start,
  window_end,
  grid_id,
  CAST(NULL AS DOUBLE) AS charge_load,
  SUM(num_vehicle) AS veh,
  SUM(num_vehicle_c) AS chg_veh
FROM TABLE(CUMULATE(TABLE cpw_vehicle_10s, DESCRIPTOR(rowtime), INTERVAL '30' SECOND, INTERVAL '15' MINUTE))
WHERE window_end < window_start + INTERVAL '15' MINUTE
GROUP BY window_start, window_end, grid_id;
END;
