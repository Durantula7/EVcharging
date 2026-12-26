# 团队关键技术决策记录 (`decisions.md`)

> 唯一 HTTP API 契约（27 个操作）、内部调用接口（§7）与指标口径（§11）以根目录 **[`开发与协作指南.md`](../开发与协作指南.md)（v1.2 定稿版）** 为准。

---

## ADR-01：v1.2 三人分工与目录边界
- **决策**：严格按指南 v1.2 §3 划界——**A** 负责 `frontend/`（4 独立页 `src/pages/{history,realtime,forecast,chat}` 与 `src/components/{map,charts,layout}`）；**B** 负责公共基座、18 个公共/历史/实时 API、`data_sources/ports.py`、`sql/{warehouse,serving,realtime}`、`infra/`、`realtime/` 与 Docker Compose；**C** 负责 9 个预测/问数 API、`agents/{master,hive,hbase,realtime,forecast}`、`services/forecast/`、`sql/forecast/` 与 `scripts/forecast/`。

## ADR-02：27 个 `/api/v1` 操作与统一信封
- **决策**：总路由 `backend/app/api/router.py` 只挂一次 `/api/v1`，暴露精确 27 个业务操作（B 18 个 + C 9 个），含 v1.2 新增的 `GET /api/v1/meta/metrics`、`GET /api/v1/realtime/timeseries`、`GET /api/v1/forecast/grid/{grid_id}` 以及按规则 ID 更新的 `PUT /api/v1/forecast/rules/{rule_id}`；`POST /api/v1/chat/turn` 同时返回 `plan`（任务步骤）与 `trace`（真实执行记录）。

## ADR-03：时间时段与 18 表白名单口径锁定
- **决策**：全系统统一 `slot = 1 + floor((hour * 60 + minute) / 15)`（`18:00 -> slot 73`、`17:45 -> slot 72`）；Agent 只读白名单严格锁定指南 v1.2 §7.1 的 18 张逻辑表/视图（`01–15` 由 B 交付，`16–18` 由 C 交付）。

## ADR-04：Kafka 双 Listener 与分侧窗口输出
- **决策**：`docker-compose.yml` 采用服务名 `broker`（对外 `localhost:9092`，对容器内 `broker:19092`）与 `jobmanager`/`taskmanager`（挂载 `./infra/flink:/opt/flink/sql:ro`）；Flink SQL 采用车/网分侧独立输出至 `cpw-window-agg`，避免 `INNER JOIN` 丢弃单侧有效网格。

## ADR-05：3.54 GB 原始数据目录联接与双层路径兼容
- **决策**：`01-数据/` 经目录联接挂载至仓库根并在 `.gitignore` 同时屏蔽 `01-数据` 与 `01-数据/`；`path_resolver.py` 与 `realtime/gen_10s_stream.py` 均兼容 `ods/vehicle/dt=20260903~20260907` 双层目录。

## ADR-06：Docker 基础服务补全与 Connector/JAR 挂载（B）
- **决策**：`docker-compose.yml` 增加 `infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar` 单文件挂载到 `/opt/flink/lib/`、`infra/flink/window.sql` 单文件挂载到 `/opt/flink/sql/window.sql`、`jobmanager depends_on broker healthy`；MySQL 宿主机端口改为 `${MYSQL_HOST_PORT:-3306}:3306`（本机 3306 被本地 mysqld 占用时在 `.env` 设 `MYSQL_HOST_PORT=3307`）；JAR 被 `*.jar` 忽略不入库。
- **Flink SQL**：`infra/flink/window.sql` 的语句集改为 Flink SQL Client 合法语法 `BEGIN STATEMENT SET; ... END;`；作业已实测 `RUNNING`。
- **Docker Hub 网络**：本机直连 Docker Hub 超时，通过镜像源拉取后 `docker tag` 为 compose 镜像名；`docs/runbook.md` 记录完整启动/验证/停止命令。

## ADR-07：本地离线 ETL 与 01–15 表落地（B）
- **决策**：`infra/etl/bootstrap_db.py` 执行 `sql/serving/01_schema_cpw_app.sql`（01–15 表 + `rt_stream_state` 内部表）与 `02_seed_rt_rules.sql`，并创建只读 `cpw_ro` 账号；`infra/etl/build_all_tables.py` 用 pandas 按天幂等加工 7 天 ODS/DIM → `dws_panel`（3,360,000 行）+ ADS 表，约 6 分钟。
- **口径核对（2026-09-07）**：日充电量 2,465,487.45 kWh、峰值 204,550.6 kW@slot72（2.8504%）、slot 69 功率 174,246.0 kW、`125_120` slot73=138.8 kW；缺测率 3.12% / 17.53% / 16.86%（10,519÷337,320、10,519÷60,000、56,878÷337,320）全部与 v1.2 §11 一致。
- **快照口径**：`ads_grid_heatmap` 保存全部 28,110 网格日快照（无桩网格电量/功率为 0、`load_ratio` 为 NULL/undefined、车辆均值来自车侧全网格 ODS）。

## ADR-08：历史 9 接口与实时 7 接口实现（B）
- **历史**：`HistoryService` 完整实现 `/history/{overview,heatmap,rankings,daily-trend,pile-structure,supply,timeseries,grid/{grid_id},quality}`，覆盖全量 28,110/分时 5,000 点热力、区划聚合、96 点曲线、网格详情与质量审计。
- **实时**：`RealtimeService` 实现 `/realtime/{overview,heatmap,timeseries,alerts,alerts/{id}/ack,rules,rules/{rule_id}}`；`infra/realtime/consume_window_agg.py` 消费 `cpw-window-agg` + `cpw-heartbeat`，幂等写 `rt_grid_15min`（5,000 格补齐）、重算 `rt_alert`（R-OVERLOAD p0 固定、R-CITY-PEAK p1、R-MISSING p1，p0 修改返回 422）、读取 `rt_stream_state` 判定 `running/stale/waiting`（读接口不刷新心跳）。
- **生成器**：`realtime/gen_10s_stream.py` 增加车侧去重（2079 行）与 `cpw-heartbeat` 活动信号（2 秒），librdkafka 强制 `broker.address.family=v4` 规避 Windows localhost IPv6 重试。
- **端口**：`LocalDataSourcePorts` 实现 `select(mysql/cpw_ro)/grid_get/street_scan(96行)/realtime_read`，Hive 未连接时显式 503 不静默降级；`forecast_read` 留给 C。

## ADR-09：桩侧在线桩统计与本地 HBase 点查（B）
- **在线桩**：`sql/serving/01_schema_cpw_app.sql` 增加内部表 `rt_pile_15min`（不在 18 白名单）；消费者订阅 `cpw-pile`，按窗口/网格/桩型取末值累加，写 `rt_pile_15min` 并更新 `rt_grid_15min.online_pile_count`；未收到桩侧消息的网格保持 NULL（`missing`），绝不用正常桩数代替；`overview` 返回 `ok/partial/missing` 质量。
- **HBase**：`HBaseRepository`（happybase Thrift 9090）实现 `cpw:street_15min`（151,872=226×7×96，含无桩街道零填充）、`cpw:street_daily`（1,582）、`cpw:grid_latest`（28,110，最后一天快照）；`infra/etl/load_hbase.py` 幂等灌数；`HBASE_ENABLED=true` 时 `ports.grid_get/street_scan` 优先 HBase，异常自动降级 MySQL 并在 `source` 如实标注；本地镜像 2.1（集群目标 2.6.6）。
- **健康检查**：`/api/v1/health` 真实探测 Kafka TCP 与 Flink REST，并如实区分 `connected` 与 `mode`（replay/kafka_flink）。

## ADR-10：Flink provisional 未关窗部分聚合（B）
- **决策**：`infra/flink/window.sql` 在同一作业内增加两组 `CUMULATE(TABLE ..., INTERVAL '30' SECOND, INTERVAL '15' MINUTE)` 旁路输出（filter `window_end < window_start + INTERVAL '15' MINUTE`）到新 topic `cpw-window-partial`；final 仍由 TUMBLE 写 `cpw-window-agg`。
- **存储**：新增内部表 `rt_grid_15min_partial`（不在 18 白名单）；消费者把 CUMULATE 累积快照按 (grid_id, side) 取最新 step 合并写入，网格/桩/车分侧保留；final 窗口落库后删除该窗口 partial，迟到的 partial 若发现 final 已存在则跳过（不覆盖 final）。
- **API**：`overview`/`heatmap` 不传 date/slot 时在 final ∪ partial 中取最新窗口；provisional 时 `window.phase=provisional`、metrics `quality=partial`（有值）或 `missing`、`alert_count=0/quality=undefined`、离线同窗值仍并排但 `comparison.difference=null` 且 `comparison_note="窗口未结束"`；`timeseries`/`alerts`/规则重算只用 final。
- **合并保护**：final 的网侧与车侧输出可能分批到达，`process_window_rows` 会与已有 final 行按侧合并，避免后一批覆盖另一侧；实测 slot 69 final 5,000 行功率 174,246 / 车辆 362,296，slot 70 provisional 4,996 行 194,712.4 kW / 361,124.4 辆。

## ADR-11：本地 Docker Hive 4.1.0 实查链路（B）
- **服务**：`docker-compose.yml` 新增 `hive`（profile `hive/all`，`apache/hive:4.1.0`，单节点、内嵌 Derby metastore、本地文件系统 warehouse、Tez/MR local，无 HDFS/YARN）。宿主端口 `${HIVE_HOST_PORT:-10000}:10000`（本机 10000 被 Sangfor 占用，本地 `.env` 用 10010）；`user: "0:0"` 解决命名卷权限；单文件挂载 `infra/hive/conf/hive-site.xml` 覆盖镜像配置（镜像缺 `find`，`HIVE_CUSTOM_CONF_DIR` 软链不可用）；`hive.server2.authentication=NOSASL` 供 PyHive/beeline 直连。
- **SQL**：`sql/warehouse/01_ods.sql` 建 cpw_dim 4 张外部表 + cpw_ods power/vehicle/pile 分区外部表（7 天，车侧 09-03~09-07 分区指向双层目录）；`02_ads.sql` 扫描 7 天 power ODS 建 `cpw_ads.ads_power_slot` 与 `cpw_ads.ads_kpi`，并在 `cpw_app` 建白名单逻辑视图 `dim_grid/dim_pile_info/dim_station_info/dim_grid_pile_profile/ads_kpi`。
- **适配**：`LocalDataSourcePorts.select(engine='hive', ...)` 走 PyHive（HiveServer2 NOSASL，当前库 cpw_app），返回真实表名作为 `source`、`mode=real`；`HIVE_ENABLED=false` 或不可达时返回 503 不静默降级；`/api/v1/health` 真实探测 Hive TCP 并计入必备源。
- **实测**：Hive 查询 `cpw_ods.ods_power_15min WHERE dt='20260907'` 返回 2,606,433 行 / 2,465,487.45 kWh；`cpw_app.ads_kpi WHERE date='2026-09-07'` 返回 2,465,487.45 kWh、204,550.6 kW@slot72、load_ratio 0.0143153、capacity 7,176,144、pile_count 56,708，与 MySQL ETL 完全一致；`dim_grid` 28,110 行（杨浦区 238 行）。
- **边界**：Hive DWD/DWS 完整分层（vehicle/pile 宽转长 5,000×96×7 骨架）仍以本地 Python ETL 落 MySQL `cpw_app` 为准；Spark JDBC 回写未在本地安装（Hive ADS 仅作实查证据与 hive_query 数据源）。
