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
- **HBase**：`HBaseRepository`（happybase Thrift 9090）实现 `cpw:street_15min`（151,872=226×7×96，含无桩街道零填充）、`cpw:street_daily`（1,582）、`cpw:grid_latest`（28,110，最后一天快照）；`infra/etl/load_hbase.py` 幂等灌数；`HBASE_ENABLED=true` 时 `ports.grid_get/street_scan` 优先 HBase，异常自动降级 MySQL 并在 `source` 如实标注；本地镜像最初为 2.1.3（仅历史记录），现已按 ADR-13 替换为自建 Apache HBase 2.6.6。
- **健康检查**：`/api/v1/health` 真实探测 Kafka TCP 与 Flink REST，并如实区分 `connected` 与 `mode`（见 ADR-14：Kafka/Flink 可达时为 `replay`（真实 Kafka/Flink 处理的课程重放）、不可达时为 `mock`；MySQL/Hive/HBase 可达为 `real`）。`REALTIME_SOURCE_MODE=kafka_flink` 表示启用 live Kafka/Flink 流水线并计入 health 必需源（`.env.example` 默认 `replay`；本机 `.env` 为 `kafka_flink`），数据始终来自消费者落库的 `rt_grid_*`。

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
- **边界（已被 ADR-12 取代）**：本 ADR 仅记录最初的单节点 Hive 4.1 实查链路；完整 HDFS/YARN/Tez DWD/DWS/ADS 与 Spark JDBC 回写见 ADR-12，原 `01_ods.sql`/`02_ads.sql` 保留作历史验证脚本，新链路使用 `03_ods_hdfs.sql`~`07_cpw_app_views.sql`。

## ADR-12：Hadoop 3.4.1 + Hive 4.1.0 on Tez/YARN + 全量 DWD/DWS/ADS + Spark JDBC 回写（B）

- **动机**：ADR-11 的 Hive 只有本地文件系统 + 内嵌 Derby，且 DWD/DWS 仍由本地 Python ETL 直接写 MySQL，不是真实大数据链路。本 ADR 把 B 侧离线数仓升级为真实多容器集群，并保留 MySQL `cpw_app` 作为服务层（18 接口 + C 的 Agent 读同一套 ADS 结果）。
- **Hadoop 集群**（`docker-compose.yml` 的 `namenode/datanode/resourcemanager/nodemanager`，profile `hadoop/hive/all`）：
  - 官方 `apache/hadoop:3.4.1` 镜像只有 Java 8，而 Hive 4.1 的 hive-exec 是 Java 17 字节码并会向 Tez AM 注入 `--add-opens=...`；因此 `infra/hadoop/Dockerfile` 以 `apache/hadoop:3.4.1` 为 stage，把 `/opt/hadoop` 复制到 `eclipse-temurin:17-jre`，产出本地镜像 `evcharging-hadoop:3.4.1-java17`；`infra/hadoop/conf/hadoop-env.sh` 在 `HADOOP_OPTS` 增加多项 `--add-opens`（修复 YARN RM 在 Java 17 下的 Guice 异常）。
  - HDFS 使用命名卷 `hadoop_namenode`/`hadoop_datanode`；YARN 单节点（RM 8088、NM 同容器网络）；配置位于 `infra/hadoop/conf/{core-site,hdfs-site,yarn-site,mapred-site}.xml`。
- **Hive 集群模式**（profile `hive`）：
  - 外部 MySQL metastore 库 `cpw_meta`（root/`change_me_dev`，与业务库 `cpw_app` 同实例），`infra/hive/conf-cluster/hive-site.xml` 配置 `hive.metastore.uris=thrift://hive-metastore:9083`、`hive.metastore.warehouse.dir=hdfs://namenode:8020/cpw/warehouse`、`datanucleus.schema.autoCreateAll=false`/`validateTables=false`（规避运行期元数据锁）、`hive.execution.engine=tez`；`tez-site.xml` 配 `tez.lib.uris`（HDFS `/cpw/tez/tez-0.10.5/` + `lib/`）、`tez.use.cluster.hadoop-libs=true`、`tez.counters.max=2000`、小容器内存；`hive.server2.authentication=NOSASL`，宿主端口 10010（本机 10000 被 Sangfor 占用）。
  - Hive DDL/DML 全部在 `sql/warehouse/03_ods_hdfs.sql`~`07_cpw_app_views.sql`，由 `infra/etl/hive_bootstrap.py` 顺序执行（该脚本已改为只对 SELECT/SHOW/SET 等取结果，INSERT 不 `fetchall` 避免 PyHive 卡住）。
- **HDFS 数据与四层模型**：
  - `infra/scripts/hdfs_upload.sh`：上传 4 张 DIM CSV、7 天 ODS（power/pile/vehicle，车侧兼容双层 `dt=dt=` 源目录并拍平到 `/cpw/ods/vehicle/dt=YYYYMMDD/vehicle_15min.csv`）、Tez 0.10.5 jars 到 `/cpw/tez/tez-0.10.5/`；当前 HDFS 约 3.9GB（3.4GB ODS）。
  - ODS/DIM：`cpw_dim` 4 张外部表 + `cpw_dim.dim_slot`（1..96 实体小表，避免 Tez 无 FROM 查询）+ `cpw_ods` 3 张 TEXTFILE 外部表（7 天分区）。
  - DWD（4 张，ORC+ZSTD，`PARTITIONED BY (dt)`，`CLUSTERED BY (grid_id) INTO 16 BUCKETS`）：
    - `dwd_power_15min`：ODS power 全量（7 天 18,555,489 行），保留负值并打 `dirty`（`charge_load/station_load/pv_gen` 任一 <0）。
    - `dwd_vehicle_15min`：`SELECT DISTINCT` 去重 + join `dim_grid` 过滤非法网格；`slot` 由 `start_time_15min` 字符串的 `substr(12,2)`/`substr(15,2)` 计算（发现并规避 Hive 4.1 `CAST('yyyy-MM-dd HH:mm' AS TIMESTAMP)` 丢时间部分的问题）。
    - `dwd_pile_long`：ODS pile 55 列宽表经 `LATERAL VIEW stack(12, ...)` 转 12 种桩型长表（7 天共 39,180,300 行 = 12 × 3,265,025 个 (grid,slot)）。
    - `tri_aligned`：以桩侧 `(grid_id, slot, dt)` 为骨架 LEFT JOIN power + vehicle（先聚合每 slot 车流/充电车流/加权 avg_soc），带 `missing_power/missing_vehicle/missing_pile/dirty/diff_kw/within_tolerance` 对账字段。
  - DWS：`dws_panel`（5,000 有桩网格 × 96 × 7 = **3,360,000 行**，ORC+ZSTD、16 桶），骨架来自 `dim_grid_pile_profile`（`SUM(pile_cnt)>0`）× `dim_slot` × `dt`，左连 power/vehicle/pile 与容量；缺失标志/脏数据标志与 Python ETL `dws_panel` 同口径。
  - ADS（7 张，ORC+ZSTD，7 天分区）：`ads_kpi`（7）、`ads_district_supply`（112）、`ads_street_daily`（1,582）、`ads_grid_heatmap`（196,770）、`ads_grid_gap`（196,770）、`ads_pile_structure`（28）、`ads_quality`（112，16 指标 × 7 天）；另 5 张 staging（`stg_power_slot`/`stg_outage`/`stg_power_stats`/`stg_pile_stats`/`stg_vehicle_stats`）降低大表重复扫描。
  - `cpw_app` Hive 逻辑视图：`dim_grid/dim_pile_info/dim_station_info/dim_grid_pile_profile/dws_panel/ads_kpi/.../ads_quality` 共 12 个对象，暴露 `data_date`（`YYYY-MM-DD`）、分区列 `dt`（`YYYYMMDD`）以及反引号 `` `date` `` 别名（兼容 MySQL 方言 SQL），供 C 的 `sql_query` 工具（`engine=hive`）与 `LocalDataSourcePorts.select('hive', ...)` 使用。
- **Spark JDBC 回写**（`infra/spark/sync_hive_to_mysql.py`，profile `spark`，`apache/spark:3.5.0` 容器一次性运行）：
  - 直接用 Spark 读 HDFS 上的 Hive ORC 目录 `hdfs://namenode:8020/cpw/warehouse/cpw_ads.db/<table>/dt=*/`（不依赖 Hive metastore 兼容性），由 `dt` 生成 `date` 列，按表列顺序通过 JDBC 写 MySQL `cpw_app.ads_*`（`cpw_rw` 拥有 `cpw_app.*` ALL 权限）；7 张表共 395,381 行。
  - 幂等语义（取代 ADR 初版整表 `mode=overwrite, truncate=true`）：Spark JDBC 先写 `CREATE TABLE ... LIKE` 的 staging 表（同列类型与主键，重复主键在装载期失败），再在单个 MySQL 事务内按 staging 中出现的 `date` 删除目标对应日期、插入 staging 行，并逐日核对行数后提交；失败自动回滚并清理 staging。Hive 未包含的日期在 MySQL 中保持不变，重复执行同一快照的校验和一致。
  - 自动触发：`setup.ps1 -WithHive` 在 Hive 校验/构建通过后自动运行该脚本，并复核 MySQL 7 天 ADS 完整性；Python ETL 定位为 MySQL-only 默认模式、Hive/Spark 不可用时的兜底与口径对账基线，不再作为启用 Hive 离线链路时 7 张 ADS 的正式导入方式。`dws_panel` 与 4 张 DIM 仍由 Python ETL 写入 MySQL，HBase 表仍由 `infra/etl/load_hbase.py` 从 MySQL 投影装载。
- **实测**（2026-12-26，7 天全量，HDFS ORC → Spark → MySQL `cpw_app`）：
- **DWD**（`04_dwd.sql`）：`dwd_power_15min` 18,555,489 行（7 天）；`dwd_vehicle_15min` 36,122,792 行（7 天，按正确 `slot` 分布）；`dwd_pile_long` 39,180,300 行（12 × 3,265,025 个 grid×slot）；`tri_aligned` 3,265,025 行（09-07 `aligned_count`=451,542）。
- **DWS**：`dws_panel` 7 天各 480,000 行，合计 **3,360,000 行**（ORC + ZSTD、`dt` 分区、`grid_id` 16 桶）。
- **ADS**（7 张，合计 **395,381 行**）：`ads_kpi` 7（每天 1 行）｜`ads_district_supply` 112（16×7）｜`ads_street_daily` 1,582（226×7）｜`ads_grid_heatmap` 196,770（28,110×7）｜`ads_grid_gap` 196,770（28,110×7）｜`ads_pile_structure` 28（4×7）｜`ads_quality` 112（16 指标×7 天）。
- **09-07 KPI（Hive → Spark → MySQL 与本地 Python ETL 一致）**：`energy_kwh=2,465,487.45`、`peak_load_kw=204,550.6`、`peak_slot=72`、`load_ratio=0.0143152985433403`（日均口径）、`avg_charge_load_kw=102,728.64375`、`capacity_kw=7,176,144`、`normal_capacity_kw=6,972,965`、`pile_count=56,708`、`normal_pile_count=54,987`、`grid_count=28,110`、`grid_with_pile_count=5,000`、`district_count=16`、`street_count=226`；峰值负载率 `peak_load_kw / capacity_kw = 0.028504`（2.8504%）；`outage_missing_rate_all = 10,519 / 337,320 = 0.0311840389`、`outage_missing_rate_piled = 10,519 / 60,000 = 0.1753166667`、`outage_missing_rate_all_observed = 56,878 / 337,320 = 0.1686173367`。
- **09-07 质量审计（`ads_quality`，16 指标/天）**：`aligned_count=451,542`、`median_diff_kw=0`、`over_1kw_count=0`、`negative_power_rows=23`、`negative_pile_rows=43`、`pile_balance_error_rows=0/458,400`、`vehicle_duplicate_rows=2,079/5,207,190`、`invalid_vehicle_grid_rows=2,082/5,207,190`、`outage_slot_start=69`、`outage_slot_end=80`（后两者仅 09-07 有值）。
- **Spark JDBC 回写**：2026-12-30 按幂等协议实测 7 张表（`ads_kpi 7 / ads_district_supply 112 / ads_street_daily 1,582 / ads_grid_heatmap 196,770 / ads_grid_gap 196,770 / ads_pile_structure 28 / ads_quality 112`），独立运行全量耗时约 **35–37 秒**（staging 写入 + 单事务按日期替换 + 逐日行数校验）；通过 `setup.ps1 -WithHive` 自动触发且 Kafka/Flink 并行运行时实测约 **69 秒**，退出码 0。连续两次全量复跑后 7 表 `CHECKSUM TABLE` 一致，无 staging 残留，`ads_kpi` 中人为加入的非 Hive 日期 `2026-09-08` 行在同步后保持不变。初版整表 `mode=overwrite, truncate=true` 的 22–25 秒数据仅作历史记录。
- **与本地 Python ETL 逐 cell 对比**：先用 `CREATE TABLE cpw_app_pyref.ads_* AS SELECT * FROM cpw_app.ads_*` 保留 Python 基线，Spark 回写后对比 7 张表：行数/主键集合完全一致，**全部数值列 cell_diffs=0**（相对容差 1e-6；`ads_grid_gap` 最大绝对差 4.0e-13、`ads_grid_heatmap.load_ratio` 最大绝对差 4.4e-16，仅为浮点表示误差）。`ads_grid_gap` 改用精确分位数前曾有 34,663 个 cell 超出 1e-4 容差（见下）。
- **耗时参考（本机 7.5GB Docker VM，7 天全量）**：`dwd_vehicle_15min` 575–611s、`dwd_pile_long` 191s、`tri_aligned` 149–317s、`dws_panel` 203–296s、ADS 全量约 7–8 分钟（463s）、`ads_grid_gap` 单表精确分位数重跑 84s、Spark 全量 22–25s。离线全量执行前建议停 Kafka/Flink 释放内存。
- **自动化测试（最终 MySQL 数据）**：`python -m unittest discover -s tests -v` 9/9 通过；`python -m unittest discover -s backend/tests -v` 20/20 通过（含 `test_hive_integration.py` 通过 `LocalDataSourcePorts.select('hive', ...)` 真实查询 `cpw_app.ads_kpi`、`dim_grid` 与 `/api/v1/health` Hive connected=true）。
- **已知差异与取舍**：
- 开发中定位并修复的 4 处口径偏差（最终 SQL 均已修正，最终 7 张 ADS 与 Python 基线 0 diff）：
  1. **Hive 4.1 TIMESTAMP 解析**：`CAST('2026-09-07 12:30' AS TIMESTAMP)` 丢弃时间部分变成 `00:00`，导致 `dwd_vehicle_15min.slot` 全落到 slot 1；`ads_grid_heatmap.avg_veh_count/avg_charging_veh_count` 与 `ads_grid_gap.demand_score` 随之失真。改为 `substr(start_time_15min, 12, 2)` / `substr(..., 15, 2)` 从定长字符串取小时/分钟。
  2. **outage all_observed 口径**：`stg_outage` 初版 INNER JOIN `dim_grid_pile_profile`（该表只覆盖有桩网格），把无桩网格的观测行全部丢掉，`outage_missing_rate_all_observed` 分子变成 287,839/337,320（0.8533）；改 LEFT JOIN 后为 56,878/337,320（0.1686），与 Python 一致。
  3. **`ads_quality` 指标字段**：`negative_power_rows` / `negative_pile_rows` 按 Python 口径 numerator、denominator 应为 NULL，仅 `metric_value` 记录行数；初版把计数同时写入 numerator，已修正。
  4. **分位数精度**：`ads_grid_gap` 用 `percentile_approx` 与 pandas `Series.quantile` 线性插值有可见差异（34,663 个 cell 超出 1e-4 容差，`gap_score` 最大相对差约 3%）；改为 Hive 窗口函数 `ROW_NUMBER + (n-1)*p` 线性插值精确分位数后 0 diff。
- 环境/版本如实记录：Hadoop 3.4.1 官方镜像仅 Java 8，本项目自建 `evcharging-hadoop:3.4.1-java17`（temurin:17-jre + 官方 `/opt/hadoop`）；Hive 4.1.0（非 3.x）+ Tez 0.10.5 on YARN；Spark 3.5.0；HBase 2.6.6 由 Apache 官方 tarball 自建（`evcharging-hbase:2.6.6`）；Hive 中 `date` 为保留字，`cpw_app` 视图同时提供 `data_date`、`dt` 与反引号 `` `date` `` 别名（例如 `` WHERE `date`='2026-09-07' `` 可直接在 Hive 执行，兼容 C 的 MySQL 方言 SQL）。
- 未改变任何 HTTP API 契约与 01–15 表结构；本地 Python ETL 与 `cpw_app` 表仍保留为口径基线/MySQL-only 兜底，启用 Hive/Spark 时 Spark JDBC 回写只替换 7 张 `ads_*` 中本次 Hive 快照出现的日期（`dws_panel` 的 MySQL 表仍由 Python ETL 写入；Hive `dws_panel` 已在 HDFS 落地 3,360,000 行供 `sql_query` 的 Hive 引擎与 Spark 读取）。
- **未改动**：`cpw_app` 的 01–15 表 DDL、本地 Python ETL（`infra/etl/build_all_tables.py`，作为口径基准保留）、Kafka/Flink 实时链路与 18/9 个 API 契约；本次只替换/新增离线数仓与 HBase 版本，不改变 HTTP 契约。内部统一 SQL 工具名由 `hive_query` 改为 `sql_query`（`hive_query` 仅保留为旧 trace/旧 registry 兼容别名，配置名 `hive_query_timeout_sec` 不改）。

## ADR-13：本地 HBase 升级为自建 Apache HBase 2.6.6（B）

- **背景**：集群目标 HBase 2.6.6；Docker Hub 无 Apache 官方 2.6.6 镜像（社区 `harisekhon/hbase` 仅 2.1.x，早期本地用 2.1.3）；社区 `oci.stackable.tech/sdp/hbase:2.6.6-stackable26.11.0` 虽存在但非 Apache 原版 `hbase` 发行物且不提供 happybase 所需 Thrift 9090。
- **决策**：`infra/hbase/Dockerfile` 以 `eclipse-temurin:11-jre` 为基础，从 Apache 官方 tarball `hbase-2.6.6-bin.tar.gz` 安装到 `/opt/hbase`；`entrypoint.sh` 运行 standalone HBase（内置 ZooKeeper，`HBASE_MANAGES_ZK=true`）→ 等 16010 就绪 → 自动创建 `cpw` 命名空间 → `hbase thrift start -p 9090`；数据卷 `hbase_data`（`/data/hbase`、`/data/zookeeper`）；镜像名 `evcharging-hbase:2.6.6`（compose `hbase` 服务 `build: ./infra/hbase`）。
- **实测**：HBase 2.6.6 启动 healthy（Thrift 9090 与 Master UI 16010 正常），`infra/etl/load_hbase.py` 灌入 `street_daily 1,582` / `street_15min 151,872` / `grid_latest 28,110` 行成功；`ports.grid_get`、`ports.street_scan` 走 `hbase.cpw:grid_latest` / `hbase.cpw:street_15min` 实测通过。
- **注意**：`infra/hbase/hbase-2.6.6-bin.tar.gz`（约 342MB）被 `.gitignore` 忽略，新环境需按 `docs/runbook.md` §3.3 下载后再 `docker compose --profile hbase build`。

## ADR-14：口径审计修正（realtime meta.mode/stale、配置项与统计数）（B）

- **背景**：对“配置/声明与实际链路是否一致”做专项审计，发现 v1.2 §10.1 明确规定“通过真实 Kafka/Flink 处理的课程重放标 replay、写明 kafka-flink 来源；真实测算基线属于 real”，而实时接口此前把 `meta.mode` 硬编码为 `real`；`timeseries`/`alerts` 的 `meta.stale` 也未跟随后台流状态。
- **修正**：
  - `backend/app/api/v1/realtime.py`：`_wrap` 默认 `mode="replay"`；overview/heatmap/timeseries 的 `source=kafka-flink.rt_grid_15min`，alerts/ack 的 `source=kafka-flink.rt_alert`；rules GET/PUT 为 `mode="real", source=mysql.rt_rule_config`；history/meta/health 保持 `real`。
  - `timeseries` / `alerts` 路由接入 `RealtimeService.get_connection_state()`（复用 `_connection()` 的 `rt_stream_state` 心跳判定），与 overview/heatmap 一致输出 `meta.status=stale`、`meta.stale=true`、`data_time=最后真实心跳/窗口时间`；消费者停止后实测 overview/heatmap/timeseries/alerts 均为 stale。
  - `backend/app/data_sources/ports.py`：`realtime_read` 返回 `mode="replay"`、alerts `source="kafka-flink.rt_alert"`；`select` 的 MySQL `MAX_EXECUTION_TIME` 改为读取 `MYSQL_MAX_EXECUTION_TIME_MS`（与调用方 `timeout_s` 取较小值）。
  - `backend/app/api/v1/health.py`：Kafka/Flink 可达时 `connected=true, mode=replay`（`detail` 含 `pipeline=...; data=course replay`），不可达时 `connected=false, mode=mock`；`MYSQL/HIVE/HBASE/LLM` 语义不变。`REALTIME_SOURCE_MODE=kafka_flink` 仍决定是否把 Kafka/Flink 计入 health 必需源。
- **遗留/如实记录**：`CACHE_TTL_HISTORY_SEC/CACHE_TTL_REALTIME_SEC` 读缓存与 `MySQLRepository` 连接池已由 ADR-17 接入（原“未接入缓存”记录作废）；`KAFKA_TOPIC_*`、`FLINK_JOBMANAGER_RPC`、`LLM_*`、`NL2SQL_*`、`FORECAST_*` 在 B 侧代码中未读取（脚本/C 侧配置）。ADS 7 张表总行数修正为 **395,381**（7+112+1,582+196,770+196,770+28+112），此前文档误写 394,371。
- **验证**：根 9/9、后端 20/20 通过；TestClient 实测 health 为 `mysql/hive/hbase connected=true mode=real`、`kafka/flink connected=true mode=replay`、`data.status=ok`；realtime overview/timeseries/alerts 为 `mode=replay, status=stale, stale=true`，rules 为 `mode=real, status=ok`，history overview 为 `mode=real, status=ok`。

## ADR-15：补齐实时链路待办（cpw-alert / Flink checkpoint / 回放哨兵）（B）

- **背景**：对齐任务书 4.2 与参考图，此前有 3 项差距：告警只写 MySQL `rt_alert` 未发布到 `cpw-alert`；Flink 未配置 checkpoint/自动重启；回放生成器结束时不发控制哨兵导致最后一个窗口停在 provisional。另外 `cpw-vehicle`/`cpw-power` 作业用 `earliest-offset`，新作业重启会重放全部历史 Kafka 积压。
- **cpw-alert**：
  - `RealtimeService.recompute_alerts` 在每条 `created/updated/deleted` 告警变更时生成事件（`event, alert_id, rule_id, level, state, grid_id, district, street, window_start, window_end, value, threshold, unit, title, message, published_at`），通过可选的 `alert_sink` 回调交给消费者；`process_window_rows` 返回的 `alerts` 统计新增 `alert_events`。
  - `consume_window_agg.py` 新增 `--alert-topic`（默认 `cpw-alert`）与 `--no-alert-produce`，用 confluent-kafka Producer（linger 20ms、lz4、key=`alert_id`）发布并在每次重算后 flush 10s；发布失败只记日志不影响落库与 offset 提交（API 的 `ack`/规则修改当时仍只写 MySQL，已由 ADR-16 补齐发布）。
- **checkpoint / restart**：
  - `docker-compose.yml` 的 `FLINK_PROPERTIES`（jobmanager 与 taskmanager）增加：`execution.checkpointing.interval: 10 s`、`mode: EXACTLY_ONCE`、`min-pause: 5 s`、`timeout: 60 s`、`num-retained: 3`、`state.backend.type: hashmap`、`state.checkpoints.dir: file:///opt/flink/checkpoints`、`restart-strategy.type: fixed-delay`（attempts 10、delay 10 s）。
  - Flink 容器进程以 `flink` 用户运行；命名卷根目录为 root 不可写，改用 host bind `./tmp/flink-checkpoints:/opt/flink/checkpoints`（`start.ps1 -WithRealtime` 会先创建目录）；实测提交后 10 秒产出 `chk-1` 于 `file:/opt/flink/checkpoints/<jid>/chk-1`，`state_backend=hashmap`。
- **回放哨兵**：
  - `realtime/gen_10s_stream.py` 新增 `--no-sentinel`、`--sentinel-grace-ms`（默认 31000）；同时修复生产者背压：队列调至 100 万条/1GB、`BufferError` poll 重试、rate 等待期间持续 `poll` 消化回执（此前按节拍突发 2.86 万条时会在约 5 拍后 `BufferError: Local: Queue full` 退出）。回放结束时（`--only` 含 vehicle/power 时）向两个 topic 的每个分区发送 `is_control=true` 的哨兵 JSON：`event_ts = 最后选中窗口结束 + 31000ms`；`cpw-pile` 不发哨兵。dry-run 不发；`DONE` 行打印 `sentinels` 数。
  - `infra/flink/window.sql`：source 表增加 `is_control BOOLEAN`，新增 `CREATE TEMPORARY VIEW cpw_vehicle_events / cpw_power_events` 过滤 `is_control=true`（保留 rowtime 属性），TUMBLE/CUMULATE 改读视图；哨兵只推进水位线、不参与 AVG/SUM/partial。`scan.startup.mode` 改为 `latest-offset`（新作业从最新位点起，避免重放历史积压；作业先于生成器启动；故障/重启由 checkpoint 恢复位点）。
- **实测（2026-12-27）**：
  - 新 `window.sql` 提交成功（Job RUNNING，1/2 slots），10s 间隔 checkpoint `chk-1..4` 完成，`tmp/flink-checkpoints/<jid>/chk-1/_metadata` 存在。
  - 哨兵关窗：请求 `gen_10s_stream.py --slots 80 --only vehicle,power --limit-ticks 1 --rate 50000` 仅发 9,089 条业务事件 + 2 条哨兵（event_ts=最后窗口结束+31s）；Flink 自动把 19:45–20:00 关成 final，`cpw-window-agg` 增 9,089 行；消费者写 `rt_grid_15min` 5,000 行（partial 19:45 被清理）、`rt_alert` 897 条（896 R-OVERLOAD + 1 R-MISSING），`cpw-alert` 同步收到 897 条 `created` 事件（offset 0→897）；`rt_grid_15min`/`rt_grid_15min_partial`/`rt_alert` 中 `__sentinel__` 均为 0 行。
  - 测试后清理 19:45 测试窗口与旧消费组，从 slot 79（19:30）恢复 `--realtime` 回放；`pytest tests backend/tests -q` 92 passed。
- **当时未改、后由 ADR-16 补齐**：Kafka topic 分区数对齐参考图（`cpw-vehicle/power/window-agg`=6、`cpw-alert`=3）；API ack/规则修改也发布到 `cpw-alert`。

## ADR-16：Kafka 分区对齐参考图 + API ack/规则修改发布 cpw-alert（B）

- **背景**：ADR-15 遗留两项与参考图/任务书不完全一致：本地 topic 仍 1 分区（参考图 `cpw-vehicle`/`cpw-power`/`cpw-window-agg` 6 分区、`cpw-alert` 3 分区）；API 的告警确认和规则修改只写 MySQL，`cpw-alert` 订阅者看不到人工确认/规则变更。
- **分区对齐**：
  - 新增 `infra/realtime/init_kafka_topics.sh`（bash，容器内以 `broker:19092` 运行）：按 `cpw-vehicle:6 cpw-power:6 cpw-window-agg:6 cpw-alert:3 cpw-pile:1 cpw-window-partial:1 cpw-heartbeat:1` 创建缺失 topic；对已存在且分区不足的 topic 调用 `kafka-topics.sh --alter --partitions`（Kafka 不支持缩分区，超出的保持不变）；幂等，可重复执行。
  - `docker-compose.yml` 新增一次性 `kafka-init` 服务（`profiles: realtime/all`，`depends_on broker: service_healthy`，只读挂载脚本，`restart: "no"`）；`start.ps1 -WithRealtime` 在 MySQL 就绪后等待 `evcharging-broker` healthy，并同步执行 `docker compose --profile realtime run --rm -T --no-deps kafka-init`，保证 Flink 提交/生成器启动前分区已到位。
  - `infra/flink/window.sql` 两个 Kafka source 增加 `scan.topic-partition-discovery.interval=30 s`；Flink Kafka connector 3.3.0 基于 FLIP-288 默认开启动态分区发现，且运行中后发现的 topic/partition 以 `earliest` 读取（实测 JM 日志 `Discovered new partitions: [cpw-vehicle-1..5]` / `[cpw-power-1..5]`，`StartingOffset: -2` 即 earliest），因此对运行中的作业在线扩分区不丢消息。
  - 消费者在 `--offset-reset latest` 下对新增分区的首次消费从 latest 开始：已有消费组在线扩容时需重启消费者，让它在 Flink sink 写入新分区前完成分区分配（新分区 end offset=0 时从 0 开始）；本次实测停旧消费者→`kafka-init` 扩容→启动新消费者，新分区随后从 offset 0 正常消费，group lag=0。
  - `kafka-init` 只作用于 7 个业务 topic，不影响 `__consumer_offsets` 等内部 topic。
- **API 写入发布 `cpw-alert`**：
  - 新增 `backend/app/services/realtime/alert_publisher.py`：`AlertPublisher(bootstrap_servers, topic, flush_timeout)` 封装 confluent-kafka Producer（`linger.ms=20`、`lz4`、`queue.buffering.max.messages=200000`，线程锁串行化、`BufferError` 时 `poll(0.1)` 重试、`flush` 后报告超时/投递失败）；`publish(events)` 以 `alert_id`（无则 `rule_id`）为 key，同一告警的事件落在同一分区。
  - 消费者 `consume_window_agg.py` 改用 `AlertPublisher(args.bootstrap, args.alert_topic, flush_timeout=10)`，删除重复 Producer 代码；`--no-alert-produce` 保留。
  - `RealtimeService`：抽出 `_build_alert_event(...)`；`ack_alert` 仅在状态真正从非 acknowledged 变为 acknowledged 时更新 MySQL 并发布 `acknowledged`（`acknowledged_by`、`acknowledged_at`，key=`alert_id`）；幂等重复 ack 不重复发；`update_rule` 在阈值/开关实际变化时发布 `rule_updated`（`previous_threshold`、`previous_enabled`、`level`、`unit`、`comparison`、受影响窗口，key=`rule_id`），随后重算受影响 final 窗口；`recompute_alerts` 改为只有字段实际变化才 `UPDATE`+发 `updated`（`value`/`threshold` 用 1e-12 容差），避免规则重算刷屏；发布统一走 `_emit_events`，异常只打印不影响 MySQL。
  - `backend/app/api/v1/realtime.py`：ack / rules 端点用 `_write_service()` 注入 `publish_api_events`（懒加载进程级 `AlertPublisher`，`KAFKA_TOPIC_ALERT`、`REALTIME_ALERT_PUBLISH_ENABLED`、`REALTIME_ALERT_FLUSH_TIMEOUT_SEC=2.0`）。测试中通过 mock 捕获发布事件，不污染真实 topic。
- **事件 schema 补充**：
  - `created` / `updated` / `deleted`（窗口告警重算）：原字段不变，`updated` 仅实际变化时产生。
  - `acknowledged`：`event=acknowledged, alert_id, rule_id, level, state=acknowledged, grid_id, district, street, window_start, window_end, value, threshold, unit, title, message, acknowledged_by, acknowledged_at, published_at`。
  - `rule_updated`：`event=rule_updated, rule_id, level, enabled, threshold, previous_enabled, previous_threshold, unit, comparison, window_start, window_end, published_at`（无 final 窗口时窗口字段为 null）。
- **验证**（2026-12-27）：
  - `kafka-init`：`cpw-vehicle/power/window-agg increased partitions 1 -> 6`、`cpw-alert 1 -> 3`，其余 3 个 topic 保持 1；重跑幂等（`kafka-init` 服务已并入 compose）。
  - 运行中作业：JM 14:10:34 日志 `Discovered new partitions: [cpw-vehicle-1..5]` / `[cpw-power-1..5]`，`StartingOffset: -2`（earliest）；旧作业按默认 5 分钟周期发现（新 `window.sql` 改为 30s，下次提交生效）。之后 `cpw-vehicle`/`cpw-power` 各 6 分区均持续写入（分区 1..5 每分区约 5 万+/时段），`cpw-window-agg` 聚合结果也分布到 6 分区。
  - 6 分区关窗：slot 81（20:00–20:15）经 6 分区 `cpw-window-agg` 输出 9,901 行（p0 +2,940 / p1 1,093 / p2 1,671 / p3 2,021 / p4 921 / p5 1,255 = 网侧 4,940 + 车侧 4,961），`rt_grid_15min` 20:00 共 5,000 行（桩侧 4,862 网格合计 54,227），`rt_alert` 新增 1,006 条；`cpw-alert` 3 分区增量 p0 +349 / p1 333 / p2 324 = 1,006，与告警条数一致；`cpw-live` 9 个分区 offset 全部追平（lag=0）。
  - 哨兵多分区：`broadcast_sentinels` 在 6 分区临时 topic 上发送 2 流 × 6 分区 = 12 条，按分区消费每个分区均收到 vehicle/power 两条 `is_control=true`、`event_ts=...`、`grid_id=__sentinel__`（临时 topic 已删除）。
  - API 发布：`POST /api/v1/realtime/alerts/R-OVERLOAD:202609071945:100_134/ack`（`acknowledged_by=ops-verify`）HTTP 200 → `cpw-alert` p0 offset 2737 新增 1 条 `acknowledged`（key=alert_id，window 19:45–20:00，含 `acknowledged_at`）；`PUT /api/v1/realtime/rules/R-UTIL-LOW` 0.0143→0.015→0.0143（enabled=false）两次均 HTTP 200，分别产生 1 条 `rule_updated`（p0 offset 2738/2739，previous_threshold 0.0143/0.015，threshold 0.015/0.0143，window 19:45–20:00），重算未产生多余告警事件（`updated` 仅在字段实际变化时发布），规则已恢复原值。
  - 测试：新增 `backend/tests/realtime/test_realtime_alert_events.py`（ack 事件字段/幂等/404/发布异常不影响 MySQL、`rule_updated` 仅变更时发、p0 固定），`test_realtime_api.py` 对 API 发布器打桩并断言 `acknowledged` 事件；`pytest tests backend/tests -q` → 95 passed（根 9 + 后端 86）。
- **限制/约定**：API 发布与消费者一样是 best-effort（Kafka 不可用/超时只记日志，HTTP 仍 200/MySQL 为准）；`cpw-alert` 分区数扩容后，同一 `rule_id`/`alert_id` 的旧消息仍在旧分区，新事件按新分区数哈希；`REALTIME_ALERT_PUBLISH_ENABLED=false` 可完全关闭 API 发布（窗口告警仍由消费者发布）。


## ADR-17：历史实时回看提速（连接池 / 读缓存 / GZip / 前端渐进渲染）（Shared Base + A + B）

- **背景**：实时监测页回看旧窗口时，前端先清空当前数据再等 overview/heatmap/timeseries/alerts 四个接口全部返回才渲染；后端每个请求新建 MySQL 连接（无池），热力图每次重查 5000 网格并返回约 720KB JSON，且旧窗口不缓存；实时页还会同时发出离线历史接口。历史总览首屏的 `history/timeseries` 在 480k 行 `dws_panel` 上 city scope 也做 `dim_grid` join，单接口约 0.5–1.1 秒。
- **后端**：
  - `backend/app/data_sources/mysql_repo.py`：新增进程内线程安全连接池（`MYSQL_POOL_SIZE` 默认 16，按 rw/ro 账号隔离；每次事务后归还，异常丢弃重连；启动预热 rw 4 + ro 2 条），`DatabaseManager.close_pools` 优雅关闭；不再每请求握手。
  - `backend/app/cache.py` + `backend/app/api/v1/{history,realtime}.py`：历史读按参数缓存 `CACHE_TTL_HISTORY_SEC`（默认 60s）；实时仅缓存显式 `date+slot` 且 `window.phase=final` 的 overview/heatmap（`CACHE_TTL_REALTIME_SEC` 默认 5s），latest/provisional/告警/时序不缓存；命中时用 `RealtimeService.get_connection_state()` 重新计算 `connection/meta.stale`，缓存对象不被改写；`ack`/`PUT rules` 失效 `realtime:` 命名空间；`health.cache_entries` 实时反映条目数。
  - `history/timeseries` 在 city/grid scope 去掉无用的 `dim_grid` join；`realtime/timeseries` 在 city scope 去掉 `dim_grid` join 且非 `load_ratio` 跳过容量子查询；`realtime/overview` city scope 去掉 `dim_grid` join、heatmap 非 `load_ratio` 跳过容量子查询。
  - `backend/app/main.py`：加入 `GZipMiddleware`（>=1KB JSON，热力图 720KB/日快照 4MB 压缩传输；不改变响应 schema）。
- **前端**：
  - `frontend/src/pages/realtime/useLive.ts`：切换旧窗口时不再清空上一窗口的 overview/告警/热力图；四个资源各自返回即更新各自切片（先 KPI 后地图，不再被最慢接口阻塞）；slot 切换不重复请求与 slot 无关的 `/realtime/timeseries`；完成过的旧窗口热力图按 `date+slot+metric+mode` 做实例内 LRU 缓存（8 条）即时显示并后台重验；保留轮询/取消/错误语义与 `meta.stale` 透传。
  - `frontend/src/pages/history/useHistory.ts`：实时页首帧完成后再激活离线日级基线资源（9 个历史/元数据请求），避免与实时首屏争抢连接；历史页不受影响。
- **验证（本地，2026-12-28）**：实时旧窗口 4 并发由约 0.5–0.8s 降到约 0.19s（单 overview ~30–50ms、heatmap ~47–183ms），缓存命中约 30ms；`history/timeseries` 热数据约 0.1–0.25s、冷页约 0.7s（原约 0.5–1.1s），历史总览 10 并发首屏约 0.7–1.0s（冷）或缓存命中约 42ms；热力图 GZip 后实时窗口约 0.74MB→48KB、全天快照约 3.97MB→227KB（实际随内容变化）；`pytest tests backend/tests -q` → 139 passed, 10 skipped；`npm test` → 68 passed；`npm run typecheck`/`npm run build` 通过。
- **边界/约定**：缓存为进程内、非跨 worker 共享；实时 `stale` 永远以当次心跳查询为准，不被缓存延迟；回放重置/重跑最多在 TTL 内看到旧缓存后自动更新；批量写入/ETL 后如页面仍看到旧值，等待 TTL 或重启后端清空缓存。

## ADR-18：Hive 查询提速（持久会话池 + 默认 Tez Session 预热 + ORC 向量化）（Shared Base + B）

- **背景**：Hive 查询 10–20 秒级，`dws_panel` 7 天压缩后仅约 30MB/单日 4.3MB。HiveServer2 日志显示每次 `read_hive()` 新建连接并在查询结束后关闭，非默认 Tez Session 随之销毁（`Closing tez session if not default ... isDefault=false`），下一条查询重新 `Opening new Tez Session` 并启动 YARN AM/容器；`hive-site.xml` 同时关闭了 `hive.vectorized.execution.enabled`。`EXPLAIN FORMATTED` 验证视图 `date` 过滤已裁到单日分区（480,000 行），分区裁剪不是瓶颈。
- **后端**：
  - `backend/app/agents/hive/warehouse.py`：新增 `HiveSessionPool`（每个 `AgentPorts` 一个，默认保留 1 条空闲连接，可按 `HIVE_SESSION_POOL_SIZE` 0–4、`HIVE_SESSION_IDLE_SEC` 配置）；成功查询归还连接以复用 HiveServer2 Session 与 Tez Session，超时/取消/异常丢弃并重建；复用连接遇到会话失效等传输错误自动换新连接重试一次；记录底层 socket 以便按每次查询剩余预算设置超时；`close_all_hive_pools()` 在 FastAPI 退出时清理。
  - `backend/app/agents/hive/mysql_ro.py`：`AgentPorts.select(engine='hive')` 传入 `self._hive_pool`；不改变 SQL 护栏、超时返回、显式 Hive 失败 clarify、自动 Hive 回退 MySQL 等契约。
  - `backend/app/agents/settings.py`、`.env.example`：新增 `HIVE_SESSION_POOL_SIZE=1`、`HIVE_SESSION_IDLE_SEC=600`；`backend/app/main.py` lifespan 关闭连接池。
- **Hive 配置**（`infra/hive/conf-cluster/hive-site.xml`）：`hive.server2.tez.initialize.default.sessions=true` + `hive.server2.tez.default.queues=default` + 既有 `sessions.per.default.queue=1`（HS2 启动即预热默认 Tez Session）；`hive.vectorized.execution.enabled=true`、`hive.vectorized.execution.reduce.enabled=true`。修改后需 `docker compose restart hive`。
- **验证（2026-12-30，真实 Hive/Tez/YARN）**：对比同一组查询（`dim_grid` 总数、9/1 单日 `veh_count` 合计、9/1–9/7 七天合计）：
  - 优化前（每次新建连接）：10.72s / 15.17s / 19.03s；
  - 优化后（同一连接池热身 1 次，连续 3 轮中位数）：4.41s / 1.42s / 3.14s；结果分别为 28,110 / 20,832,904 / 139,209,436，均一致；
  - HiveServer2 日志确认 6 条连续查询共用同一默认 Tez Session（`application_...0015` 的 `dag_..._1..6`），不再逐查询关闭；冷启动首条查询约 8.2s；
  - 编排器端到端（规则/降级路径）：显式 Hive 单日全市车流 5.71s；自动 Hive 多日同期街道负荷对比 9.28s；结果口径正常。
- **测试**：新增 `backend/tests/agents/test_hive_session_pool.py`（复用、陈旧连接重试、超时丢弃、禁用池、`AgentPorts` 集成与关闭）；全量 `pytest backend/tests -q` 通过（见最终记录）。
- **边界/取舍**：池按 `AgentPorts` 实例隔离，不跨进程共享；连接空闲超过 TTL 后回收（重新查询会重新预热 Tez Session）；默认预热 1 个 Tez AM 常驻约 512MB，若并发增大可调大 `HIVE_SESSION_POOL_SIZE` 与 `sessions.per.default.queue`，但需评估 7.5GB Docker VM 内存；超时/取消后的连接不复用，避免半取消状态污染后续查询。
