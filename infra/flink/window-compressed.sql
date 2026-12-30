-- ============================================================================
-- Flink 1.20 SQL 实时窗口作业 · 压缩回放档（挂载路径：/opt/flink/sql/window-compressed.sql）
-- 由 window.sql 派生：仅把两个 CUMULATE 的 partial 步长从 30s 调为 5 分钟（300s），
-- 水位线（30s）、TUMBLE 逻辑、sink schema/topic 与 window.sql 完全一致（tests 校验非注释行一致）。
-- 使用场景：显式开启压缩演示（start.ps1 -WithRealtime -RealtimeSlotSeconds 10）；默认契约档仍用 window.sql。
-- ============================================================================
-- 说明：
--   1. 容器内 Kafka 地址使用 broker:19092（宿主机生成器使用 localhost:9092）
--   2. 车侧与网侧独立做 15 分钟滚动窗口聚合，避免 INNER JOIN 丢掉单侧有效网格
--   3. 正式运行前需挂载与 Flink 1.20 匹配的 flink-sql-connector-kafka JAR（不入库）
--   4. 回放结束的哨兵事件（is_control=true）只推进水位线，进入窗口前被过滤，不参与聚合
--   5. 新提交作业从 latest-offset 起消费（作业先于生成器启动）；故障重启用 checkpoint 恢复位点
--   6. 不设置 table.exec.source.idle-timeout：6 个分区每个节拍都会收到 keyed 网格消息，
--      让水位线等待全部分区（min watermark）才能避免压缩/加速回放时把晚到的车侧节拍当迟到丢弃
--   7. charge_ratio = chg_veh / veh（车侧输出；veh=0 时 NULL），网侧行为 NULL
-- ============================================================================
SET 'table.local-time-zone' = 'Asia/Shanghai';
SET 'pipeline.name' = 'cpw_window_run_v2';

CREATE TABLE cpw_vehicle_10s (
  event_ts       BIGINT,
  run_id         STRING,
  grid_id        STRING,
  vehicle_type   STRING,
  num_vehicle    DOUBLE,
  num_vehicle_c  DOUBLE,
  avg_soc        DOUBLE,
  is_control     BOOLEAN,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-vehicle',
  'properties.bootstrap.servers' = 'broker:19092',
  'properties.group.id' = 'cpw-10s-vehicle',
  'scan.startup.mode' = 'latest-offset',
  'scan.topic-partition-discovery.interval' = '30 s',
  'format' = 'json',
  'json.ignore-parse-errors' = 'true'
);

-- Sentinel/control rows only advance the source watermark; they never enter window aggregation.
CREATE TEMPORARY VIEW cpw_vehicle_events AS
SELECT event_ts, run_id, grid_id, vehicle_type, num_vehicle, num_vehicle_c, avg_soc, rowtime
FROM cpw_vehicle_10s
WHERE is_control IS NULL OR is_control = FALSE;

CREATE TABLE cpw_power_10s (
  event_ts       BIGINT,
  run_id         STRING,
  grid_id        STRING,
  charge_load    DOUBLE,
  station_load   DOUBLE,
  pv_gen         DOUBLE,
  is_control     BOOLEAN,
  rowtime AS TO_TIMESTAMP_LTZ(event_ts, 3),
  WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-power',
  'properties.bootstrap.servers' = 'broker:19092',
  'properties.group.id' = 'cpw-10s-power',
  'scan.startup.mode' = 'latest-offset',
  'scan.topic-partition-discovery.interval' = '30 s',
  'format' = 'json',
  'json.ignore-parse-errors' = 'true'
);

CREATE TEMPORARY VIEW cpw_power_events AS
SELECT event_ts, run_id, grid_id, charge_load, station_load, pv_gen, rowtime
FROM cpw_power_10s
WHERE is_control IS NULL OR is_control = FALSE;

CREATE TABLE cpw_window_agg_sink (
  side          STRING,
  run_id        STRING,
  tick_count    BIGINT,
  window_start  TIMESTAMP_LTZ(3),
  window_end    TIMESTAMP_LTZ(3),
  grid_id       STRING,
  charge_load   DOUBLE,
  veh           DOUBLE,
  chg_veh       DOUBLE,
  charge_ratio  DOUBLE
) WITH (
  'connector' = 'kafka',
  'topic' = 'cpw-window-agg',
  'properties.bootstrap.servers' = 'broker:19092',
  'format' = 'json'
);

-- Provisional side output (compressed replay): CUMULATE emits cumulative partial aggregates every 5 minutes
-- inside the current 15-minute window (window_end < window_start + 15min).
-- Only completed TUMBLE windows go to cpw-window-agg (final alerts/compare);
-- partial rows go to cpw-window-partial (phase=provisional, no final missing judgment).
CREATE TABLE cpw_window_partial_sink (
  side          STRING,
  run_id        STRING,
  window_start  TIMESTAMP_LTZ(3),
  window_end    TIMESTAMP_LTZ(3),
  grid_id       STRING,
  charge_load   DOUBLE,
  veh           DOUBLE,
  chg_veh       DOUBLE,
  charge_ratio  DOUBLE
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
  run_id,
  COUNT(*) AS tick_count,
  window_start,
  window_end,
  grid_id,
  AVG(charge_load) AS charge_load,
  CAST(NULL AS DOUBLE) AS veh,
  CAST(NULL AS DOUBLE) AS chg_veh,
  CAST(NULL AS DOUBLE) AS charge_ratio
FROM TABLE(TUMBLE(TABLE cpw_power_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id, run_id;

INSERT INTO cpw_window_agg_sink
SELECT
  'vehicle' AS side,
  run_id,
  COUNT(*) AS tick_count,
  window_start,
  window_end,
  grid_id,
  CAST(NULL AS DOUBLE) AS charge_load,
  SUM(num_vehicle) AS veh,
  SUM(num_vehicle_c) AS chg_veh,
  CASE WHEN SUM(num_vehicle) > 0 THEN SUM(num_vehicle_c) / SUM(num_vehicle)
       ELSE CAST(NULL AS DOUBLE) END AS charge_ratio
FROM TABLE(TUMBLE(TABLE cpw_vehicle_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))
GROUP BY window_start, window_end, grid_id, run_id;

-- ---- Provisional partial aggregates (compressed replay): step=5min (2 partial updates per window), max=15min ----
INSERT INTO cpw_window_partial_sink
SELECT
  'power' AS side,
  run_id,
  window_start,
  window_end,
  grid_id,
  AVG(charge_load) AS charge_load,
  CAST(NULL AS DOUBLE) AS veh,
  CAST(NULL AS DOUBLE) AS chg_veh,
  CAST(NULL AS DOUBLE) AS charge_ratio
FROM TABLE(CUMULATE(TABLE cpw_power_events, DESCRIPTOR(rowtime), INTERVAL '5' MINUTE, INTERVAL '15' MINUTE))
WHERE window_end < window_start + INTERVAL '15' MINUTE
GROUP BY window_start, window_end, grid_id, run_id;

INSERT INTO cpw_window_partial_sink
SELECT
  'vehicle' AS side,
  run_id,
  window_start,
  window_end,
  grid_id,
  CAST(NULL AS DOUBLE) AS charge_load,
  SUM(num_vehicle) AS veh,
  SUM(num_vehicle_c) AS chg_veh,
  CASE WHEN SUM(num_vehicle) > 0 THEN SUM(num_vehicle_c) / SUM(num_vehicle)
       ELSE CAST(NULL AS DOUBLE) END AS charge_ratio
FROM TABLE(CUMULATE(TABLE cpw_vehicle_events, DESCRIPTOR(rowtime), INTERVAL '5' MINUTE, INTERVAL '15' MINUTE))
WHERE window_end < window_start + INTERVAL '15' MINUTE
GROUP BY window_start, window_end, grid_id, run_id;
END;
