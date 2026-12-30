# realtime · Flink 10 秒实时流（由 15 分钟明细按需生成）

本目录**不预存秒级数据文件**。`gen_10s_stream.py` 读取 `../01-数据/ods/` 的 15 分钟明细作为原始数据源，按时钟节拍实时展开为 **10 秒** 消息并写入 Kafka，覆盖车侧、网侧、桩侧三条流。
默认 10 秒（每 15 分钟 90 个节拍）；`--interval` 可调整节拍长度（须整除 900，如 5 / 15 / 30 / 60 秒）。7 天 10 秒全量约 18 亿条，因此按需实时生成、不随包分发。

## 文件清单

| 文件 | 说明 |
|---|---|
| `gen_10s_stream.py` | 10 秒流生成器：读 15 分钟 ODS → 展开 → 写 Kafka（支持 --dry-run 离线自检） |
| `flink_10s_aggregation.sql` | Flink SQL 参考：10 秒流 → 15 分钟滚动窗口（AVG / SUM，30 s 水位线） |
| `dim_grid_capacity_20260907.csv.gz` | Flink 维表：grid_id, capacity_kw（28,110 行；来自 ads_grid_heatmap 当日快照） |
| `rt_rule_config.csv` | 告警规则与阈值：R-OVERLOAD（p0，5%，固定）、R-CITY-PEAK（p1，230,000 kW，可调）、R-MISSING（p1，5%，可调）、R-UTIL_LOW（p2，默认关闭） |

## 三条流与消息体（10 秒节拍，event_ts 为节拍起点毫秒时间戳）

开启心跳的正常回放还会在数据消息中携带同一个 `run_id`。生成器通过 `cpw-heartbeat` 发出 `started`、每窗 `manifest`、周期 `heartbeat` 和 `finished`。清单记录原始网格键、各侧节拍与桩侧末次事件时间。Flink 完整窗带 `run_id` 和 `tick_count`。消费者核对清单后，在一次事务内发布窗口和告警，再提交对应分区中已经连续完成的偏移。回放结束还需收到末窗及全部预期窗口。

升级时须同步替换生成器、Flink SQL 与消费者。旧作业无法产生新版清单所需的字段。`-ResumeReplay` 保留旧作业时不会混启新版链路。需要换版时，待旧任务停止后，按下文说明启动新一轮，注意默认启动会清空实时快照。正常链路用 `--only vehicle,power,pile`。仅发桩侧、关闭心跳或限制节拍适用于单独调试。

| 主题 | 来源文件（`01-数据/ods/`） | 10 秒展开规则 | 消息字段 |
|---|---|---|---|
| `cpw-vehicle` | `vehicle/dt=YYYYMMDD/vehicle_15min.csv` | 6 种车型合并为“全部车型”；`num_vehicle`、`num_vehicle_c` = 15 分钟合计 ÷ 90；`avg_soc` 按车辆数加权 | event_ts, grid_id, vehicle_type, num_vehicle, num_vehicle_c, avg_soc |
| `cpw-power` | `power/dt=YYYYMMDD/power_15min.csv` | `charge_load`、`station_load`、`pv_gen` 在该时段各节拍保持不变（= 15 分钟值） | event_ts, grid_id, charge_load, station_load, pv_gen |
| `cpw-pile` | `pile/dt=YYYYMMDD/charge_15min.csv` | 12 种桩型展开为长表消息，各节拍保持该 15 分钟值；默认跳过全零桩型（`--pile-include-zero` 可全发） | event_ts, grid_id, pile_type, pile_total, pile_occupied, pile_free, pile_power, swap_orders |

```json
// cpw-power
{"event_ts":1788771600000,"grid_id":"100_119","charge_load":22.5,"station_load":2029.86,"pv_gen":0.0}
// cpw-vehicle
{"event_ts":1788771600000,"grid_id":"100_119","vehicle_type":"全部车型","num_vehicle":0.555556,"num_vehicle_c":0.022222,"avg_soc":65.1874}
// cpw-pile
{"event_ts":1788771600000,"grid_id":"100_119","pile_type":"ac","pile_total":5,"pile_occupied":5.0,"pile_free":0.0,"pile_power":22.5,"swap_orders":0}
```

- `event_ts`：节拍起点的毫秒时间戳（Asia/Shanghai）；slot k 的节拍为 `(k−1)×15 分钟 + 0, 10, 20, …, 890` 秒；
- key = `grid_id`；默认只取 5,000 个有桩网格（`dim/grid_pile_profile.csv`），`--all-grids` 可关闭过滤；
- ODS 中该时段没有记录的网格不发消息，在 15 分钟窗口内记为缺测。

## 使用方法

```bash
# 1) 离线自检（不连 Kafka，打印各样例与条数）
python gen_10s_stream.py --dry-run --slots 69 --only vehicle,power,pile

# 2) 写 Kafka：slot 69 车侧 + 网侧（81.7 万条，按 2 万条/秒约 41 秒发完）
python gen_10s_stream.py --slots 69 --only vehicle,power --rate 20000 --bootstrap localhost:9092

# 3) 含桩侧（slot 69 桩侧 176 万条）
python gen_10s_stream.py --slots 69 --only vehicle,power,pile --rate 20000

# 4) 多时段 / 多天：slot 69–72；或 7 天全部（--dt all --slots all）
python gen_10s_stream.py --slots 69-72 --only vehicle,power --rate 20000
python gen_10s_stream.py --dt all --slots all --only power --rate 50000

# 5) 按真实节拍发送（每 10 秒一批）；或改 5 秒节拍
python gen_10s_stream.py --slots 69 --only vehicle,power --realtime
python gen_10s_stream.py --interval 5 --slots 69 --only vehicle,power

# 6) 调试验证：每个时段只发前 1 个节拍（如桩侧 19,548 条，快速校验在线桩链路）
python gen_10s_stream.py --slots 69 --only pile --limit-ticks 1 --rate 50000 --bootstrap localhost:9092
```

常用参数：`--dt`（默认 20260907；all 为 7 天）、`--slots`（默认 69；支持 69,70 / 69-72 / all）、`--interval`（默认 10）、`--only`（默认 vehicle,power；可加 pile 或 all）、`--rate`（默认 10000 条/秒，0 不限速）、`--all-grids`、`--pile-include-zero`、`--realtime`、`--limit-ticks`（实际发送时每时段节拍上限，0=全部；调试可设 1）、`--max-ticks`（dry-run 每时段展开节拍数）、`--no-sentinel`（不发结束哨兵）、`--sentinel-grace-ms`（默认 31000，哨兵 event_ts=最后窗口结束+该值）、`--dry-run`。

> 新运行首窗前显示“等待数据”，最新窗口显示“实时流”，查看更早的窗口显示“回看”。运行中已收到窗口后，心跳超过 8 秒未更新才显示“断流”。正常结束且所有窗口核对完成后显示“回放已结束”。旧版无编号快照可读，但无法证明正常结束。


## 压缩回放（演示档）与真实节拍

- **真实 1x 节拍**（`start.ps1` 默认启用实时链路时的契约档；`-NoRealtime` 可关闭）：`--realtime` 每 10 秒发一批，每时段 90 个事件节拍，车侧流量 ÷90、桩侧各节拍保持；Flink 使用 `infra/flink/window.sql`（CUMULATE 30 秒）。真实 1x 启动后首窗 partial 约 2 分钟出现（启动约 45-50 秒 + 生成器加载约 15 秒 + 水位线约 60 秒）、final 约 16.5 分钟。
- **压缩回放**（显式 `-RealtimeSlotSeconds <秒>` 开启，如 10；演示扩展）：`--slot-seconds 10` 表示每 15 分钟业务时段占 10 秒墙钟（×90，全天 96 时段约 16 分钟），`--compact-ticks 6`（默认）表示每时段 6 个事件节拍（事件间隔 150 秒，车辆数按 6 份均分，窗口 SUM/AVG 与 90 节拍一致）；桩侧每时段只发 1 次快照；压缩模式默认不限发送速率（`--rate` 显式指定时生效），等待期间持续 poll 并每 2 秒发心跳。Flink 使用 `infra/flink/window-compressed.sql`（仅 CUMULATE 步长改为 5 分钟，sink schema 与 `window.sql` 一致，tests 校验两份非注释行一致）。该档是演示扩展，不替代任务书的 10 秒/90 节拍契约。
- 示例：`python gen_10s_stream.py --slots 1-96 --only vehicle,power,pile --slot-seconds 10`；`--slot-seconds 0 --realtime` 或省略 `--slot-seconds` 即真实 1x 节拍。两个 Flink SQL 均不设置 `table.exec.source.idle-timeout`（6 分区每节拍都有 keyed 消息，水位线等待全部分区，避免压缩节拍被提前判 idle 导致车侧节拍按迟到丢弃）；生成器落后时不补发积压节拍（rebase，保证相邻节拍至少间隔一个墙钟 tick），避免分区水位线倾斜。
- 全窗口口径核对：`python infra/realtime/verify_replay_parity.py --date 2026-09-07 --grid-level`（只读对比 `rt_grid_15min` 与离线 `dws_panel` 的功率/车辆/充电车合计、缺测标记与逐网格差值，差异非零退出 1）。
- 新一轮从 00:00 回放前必须重置有状态进度：`start.ps1`（默认启用实时链路）会自动取消旧 Flink 作业、清 `tmp/flink-checkpoints`、删除消费组 `cpw-live`（失败则本轮换新组名）、运行 `infra/realtime/reset_realtime.py` 清空 `rt_grid_15min / rt_grid_15min_partial / rt_pile_15min / rt_alert / rt_stream_state`；**`rt_rule_config` 默认保留**大屏调整过的 p1 阈值/开关，只有显式 `-ResetRealtimeRules` 才恢复种子默认。Kafka topic 不清空，7 天保留由 broker 默认 `KAFKA_LOG_RETENTION_HOURS=168` 控制（`kafka-init` 只负责创建/扩齐 topic 分区）。`-ResumeReplay` 可跳过重置续播。消费者支持 `--stop-file`：重置前 `start.ps1` 写入 `tmp/realtime_consumer.stop`，消费者优雅 `close()` 离开消费组。`-NoRealtime` 跳过整个实时链路，只启动 MySQL + 前后端。
- 实时页中来自 `/history/*` 的全天离线区块（日充电量/日均负载率、行政区/街道排行、桩型结构、供需匹配、数据质量、底部日内曲线）在 live 模式会明确标注“离线全天基线”，不代表回放进度；实时进度看顶部 4 个实时 KPI、地图、窗口面板、告警与时间轴当前窗口。 实时聚合口径还输出 `charge_ratio = chg_veh ÷ veh`（`cpw-window-agg`/`cpw-window-partial` 车侧行与实时概览 metrics 均提供，车流量为 0 时为空，前端充电车辆卡展示充电比例）。
依赖：写 Kafka 需 `confluent-kafka` 或 `kafka-python`；`--dry-run` 仅需 Python 标准库。生成器已配置大 producer 队列与背压重试（每拍 ~2.86 万条），rate/realtime 等待期间会持续 poll 消费回执。

## 规模参考（10 秒粒度，5,000 个有桩网格）

| 流 | slot 69 网格数 | 条/节拍（10 秒） | 条/时段（15 分钟） | 7 天全部时段（估算） |
|---|---|---|---|---|
| cpw-vehicle | 4,968 | 4,968 | 447,120 | 约 3.0 亿条 |
| cpw-power | 4,108 | 4,108 | 369,720 | 约 3.0 亿条 |
| cpw-pile | 4,069 | 19,548（平均每网格约 4.8 个非零桩型） | 1,759,320 | 约 11.8 亿条 |

实际使用请用 `--slots` / `--dt` / `--only` 控制范围；`--rate` 控制发送速率。

## 与 Flink 的对接

- `cpw-vehicle`、`cpw-power`：进入 15 分钟滚动窗口（`TUMBLE`，事件时间 + 30 s 水位线）——`charge_load = AVG(10 秒采样)`（kW），`veh = SUM(num_vehicle)`，`chg_veh = SUM(num_vehicle_c)`；参考 `flink_10s_aggregation.sql`；
- `cpw-pile`：15 分钟窗口内按 `grid_id, pile_type` 取窗口末值或均值（`pile_total / pile_occupied / pile_free / pile_power`），用于桩型结构与桩状态展示，不参与三条告警规则；
- 聚合结果写入 `rt_grid_15min` / `rt_alert`，与离线时间汇总（DWD 步骤 02 的 AVG / SUM）同一口径；
- Kafka 分区（对齐任务书参考图）：`cpw-vehicle` / `cpw-power` / `cpw-window-agg` = 6，`cpw-alert` = 3，`cpw-pile` / `cpw-window-partial` / `cpw-heartbeat` = 1；由 `infra/realtime/init_kafka_topics.sh`（compose `kafka-init` 服务，`..\start.ps1 -WithRealtime` 会自动同步执行）幂等创建/扩容，Kafka 不支持缩分区；
- `cpw-alert` 事件：消费者在 final 窗口重算告警后发 `created/updated/deleted`（`updated` 仅实际变化才发）；API 的 `POST /api/v1/realtime/alerts/{alert_id}/ack` 发 `acknowledged`、`PUT /api/v1/realtime/rules/{rule_id}` 发 `rule_updated` 并重算受影响窗口；key 分别为 `alert_id` / `rule_id`，发布失败只记日志不影响 MySQL 与 HTTP 响应；
- 回放结束时（默认，`--no-sentinel` 可关）向 `cpw-vehicle` / `cpw-power` 的**每个分区**发送 `is_control=true` 的哨兵事件：`event_ts = 最后选中窗口结束 + 31000ms`，只推进水位线、关闭最后一个 final 窗口，不进 AVG/SUM；Flink `window.sql` 用 `is_control` 过滤哨兵。

## 与 01-数据 的关系

- `01-数据/ods/`：7 天 15 分钟明细（车侧 / 桩侧 / 网侧，21 个文件，3.45 GB），是本目录生成 10 秒流的原始数据源；
- `01-数据/dim/`：4 张维表（sh_grid_500m、pile_info、station_info、grid_pile_profile）；
- 10 秒流不预先生成、不随包分发，统一由 `gen_10s_stream.py` 按需实时生成。
