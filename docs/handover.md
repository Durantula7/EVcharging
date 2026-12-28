# B 侧实现与交接文档（v1.2 课程项目）

> 面向接手 B 侧（数据工程 + 公共后端 + 实时链路）的同学。接口与口径唯一基准仍是仓库根目录 **`开发与协作指南.md`（v1.2）**；运行命令细节见 [`docs/runbook.md`](runbook.md)，关键决策见 [`docs/decisions.md`](decisions.md)。
> 本文档记录：B 侧交付了什么、代码在哪、数据在哪、怎么跑、实测结果是什么、有哪些坑和未竟事项。
> 最后核对：2026-12-26，分支 `feat/b-docker-compose`（含交接文档、`--limit-ticks`、realtime mode/stale 语义修正）。

---

## 1. 结论：B 侧完成度

对照 v1.2 §3 / §6 / §7 / §10，B 侧契约项 **已完成**：

| 交付项 | 状态 | 落地位置 / 证据 |
|---|---|---|
| 18 个 `/api/v1` 公共/历史/实时操作（health 1 + meta 1 + history 9 + realtime 7） | ✅ | `backend/app/api/router.py`、`api/v1/{health,meta,history,realtime}.py`；OpenAPI 共 27 个操作（18 B + 9 C） |
| 01–15 服务表 + 3 张内部表 DDL、规则种子、`cpw_ro` 只读账号 | ✅ | `sql/serving/01_schema_cpw_app.sql`、`02_seed_rt_rules.sql`、`infra/etl/bootstrap_db.py` |
| 本地离线 ETL（pandas，7 天）写 MySQL `cpw_app` | ✅ | `infra/etl/build_all_tables.py`；`dws_panel` 3,360,000 行，ADS 7 张表与 Hive 链路一致 |
| Hive 四层数仓（HDFS ODS → DWD → DWS → ADS，ORC+ZSTD、`dt` 分区、16 桶） | ✅ | `sql/warehouse/03_ods_hdfs.sql`~`07_cpw_app_views.sql`；Hadoop 3.4.1 + Hive 4.1 on Tez 0.10.5/YARN |
| Spark JDBC 覆盖写 MySQL `cpw_app.ads_*` | ✅ | `infra/spark/sync_hive_to_mysql.py`；7 表 395,381 行，约 22–25 秒，与 Python ETL 逐 cell 0 diff |
| 本地 HBase 2.6.6 点查链路（`street_15min` / `street_daily` / `grid_latest`） | ✅ | `infra/hbase/`（自建 `evcharging-hbase:2.6.6`）、`infra/etl/load_hbase.py`、`backend/app/data_sources/hbase_repo.py` |
| Kafka + Flink 实时链路（final + provisional、车/网/桩三侧） | ✅ | `infra/flink/window.sql`、`realtime/gen_10s_stream.py`、`infra/realtime/consume_window_agg.py`、`backend/app/services/realtime/__init__.py` |
| `LocalDataSourcePorts` 内部执行器（`select` / `grid_get` / `street_scan` / `realtime_read`） | ✅ | `backend/app/data_sources/ports.py`；`forecast_read` 按 §7.2 留给 C（抛 `NotImplementedError`） |
| Docker Compose、运行手册、决策记录、实现交接文档 | ✅ | `docker-compose.yml`、`docs/runbook.md`、`docs/decisions.md`、`docs/handover.md`（本文） |
| 自动化测试 | ✅ | 根 `tests/` 9/9 通过；`backend/tests/` 86/86 通过（共 95；含 Hive 实查、HBase 点查、实时 provisional 契约、API 告警事件发布单测、C 侧 agent/问数单测） |

**明确不属于 B 的范围**（避免误解为遗漏）：
- C 侧：16–18 预测表（`ads_forecast*`）与 9 个预测/问数接口（`forecast/*` 8 个 + `chat/turn` 1 个）、`forecast_read` 实现、预测 Agent。
- A 侧：`frontend/` 四个页面与图表。
- `LLM_*` 默认关闭（`.env` 中 `LLM_ENABLED=false`），health 如实报 `llm mode=mock`；不影响 B 侧接口。
- Kafka topic `cpw-alert`（7 topic 之一，3 分区）：消费者在 final 窗口重算告警后发布 `created/updated/deleted` 事件（`updated` 仅实际字段变化才发）；API `POST /api/v1/realtime/alerts/{alert_id}/ack` 发布 `acknowledged`，`PUT /api/v1/realtime/rules/{rule_id}` 在阈值/开关变化时发布 `rule_updated` 并重算受影响 final 窗口（产生的告警变化同样发布）。key 为 `alert_id` / `rule_id`；发布失败只记日志，不影响 MySQL 与 HTTP 200（`REALTIME_ALERT_PUBLISH_ENABLED=false` 可关闭 API 发布）。

---

## 2. 架构与数据流

```text
                       ┌────────────────────── 离线（真实大数据链路） ──────────────────────┐
01-数据/ (3.54GB CSV)  │  HDFS /cpw/{dim,ods}  (3.4GB)                                     │
   │  (本地 ETL 各 02)  │    └─ cpw_ods / cpw_dim 外部表 (03_ods_hdfs.sql)                  │
   ▼                   │         └─ DWD 4 张 (ORC+ZSTD, dt 分区, 16 桶) (04_dwd.sql)         │
MySQL cpw_app          │              └─ DWS dws_panel 5,000×96×7=3,360,000 (05_dws.sql)     │
(01–15 + 内部表,       │                   └─ ADS 7 张 + 5 staging (06_ads.sql)             │
 cpw_rw / cpw_ro)      │                        └─ cpw_app 逻辑视图 (07_cpw_app_views.sql)  │
   ▲                   │                             └─ Spark 3.5 JDBC overwrite ───────────┼──┐
   │                   └───────────────────────────────────────────────────────────────────┘  │
   │                                                                                          │
   ├──────────────────────────────── MySQL cpw_app ◄──────────────────────────────────────────┘
   │                                   ▲
   │  本地 HBase 2.6.6 (Thrift 9090)   │ load_hbase.py
   │  cpw:street_15min / street_daily / grid_latest ◄──┘ (读 MySQL ADS)
   │
   ▼
FastAPI (backend/app, /api/v1 27 ops; B 18 + C 9)
   ▲                                   ▲
   │ HTTP (A 前端 / C Agent)            │ LocalDataSourcePorts:
   │                                   │  select(hive/mysql), grid_get, street_scan, realtime_read
   │
实时链路:
realtime/gen_10s_stream.py ──Kafka──► cpw-vehicle / cpw-power / cpw-pile / cpw-heartbeat
                                             │
                                             ├─► Flink 1.20.5 job (infra/flink/window.sql)
                                             │      ├─ TUMBLE 15min → cpw-window-agg (final)
                                             │      └─ CUMULATE 30s  → cpw-window-partial (provisional)
                                             ▼
                              infra/realtime/consume_window_agg.py
                                             ├─ rt_grid_15min (final, 5,000 行/窗口)
                                             ├─ rt_grid_15min_partial (provisional)
                                             ├─ rt_pile_15min + online_pile_count (来自 cpw-pile)
                                             ├─ rt_alert (规则重算) + rt_stream_state (心跳/进度)
                                             ▼
                                       /api/v1/realtime/*
```

关键设计点：
1. **两套离线加工并存、口径一致**：本地 Python ETL 写 MySQL 全量（含 `dws_panel`），Hive/Spark 链路写 Hive DWD/DWS/ADS 并覆盖 MySQL 7 张 `ads_*`；两者逐 cell 比对 0 diff（见 §6）。MySQL `dws_panel` 仍由 Python ETL 写入，Hive `dws_panel` 在 HDFS 供 C 的 `hive_query` 与 Spark 读取。
2. **问数白名单 18 个对象**：B 提供 01–15（12 张数据表 + `rt_grid_15min`、`rt_alert`、`rt_rule_config`），C 提供 16–18；另 3 张内部表（`rt_grid_15min_partial`、`rt_stream_state`、`rt_pile_15min`）不在白名单。
3. **降级如实标注**：HBase 不可用 → 自动回退 MySQL，`source` 写 `mysql.*`；Hive 未开/不可达 → `select(engine="hive")` 503 不静默降级；health 逐源真实探测。

---

## 3. 目录与关键文件索引

| 路径 | 作用 | 入口/命令 |
|---|---|---|
| `docker-compose.yml` | 全部服务与 profile：默认 `mysql`；`realtime`（`broker`/`jobmanager`/`taskmanager`）；`hbase`；`hadoop`/`hive`（`namenode`/`datanode`/`resourcemanager`/`nodemanager`/`hive-metastore`/`hive`）；`spark`（一次性） | `docker compose --profile all config -q` |
| `.env` / `.env.example` | 端口、账号、Hive/HBase/Kafka/Flink 开关与地址、连接池大小、缓存 TTL、`REALTIME_SOURCE_MODE` 等（`.env` 不入库） | 复制 `.env.example` 后按本机端口修改 |
| `backend/app/main.py` | FastAPI 工厂、统一错误体/请求头中间件、lifespan 初始化连接池与 ports | `uvicorn app.main:app --app-dir backend --reload --port 8000` |
| `backend/app/api/v1/{health,meta,history,realtime}.py` | B 的 18 个操作路由（C 的 `forecast.py`/`chat.py` 同目录） | OpenAPI `/docs` |
| `backend/app/services/history/__init__.py` | 历史 9 接口业务实现（MySQL SQL 聚合） | `HistoryService` |
| `backend/app/services/realtime/__init__.py` | 实时 7 接口 + 窗口落库 `process_window_rows` / `process_partial_rows` / `process_pile_rows` + 告警重算 `recompute_alerts` | `RealtimeService` |
| `backend/app/services/realtime/alert_publisher.py` | `cpw-alert` Kafka 发布器 `AlertPublisher`（消费者与 API 共用；key=`alert_id`/`rule_id`；API 侧 `publish_api_events` 懒加载单例，失败只记日志） | `AlertPublisher` / `publish_api_events` |
| `backend/app/data_sources/ports.py` | 公共执行器协议 `DataSourcePorts` 与实现 `LocalDataSourcePorts`；`get_default_ports()` | 供 C 的 Agent 工具调用 |
| `backend/app/data_sources/mysql_repo.py` | MySQL 连接封装（读写账号/只读 `cpw_ro`；进程内连接池 `MYSQL_POOL_SIZE`，生命周期随 FastAPI 启停） | `MySQLRepository` |
| `backend/app/data_sources/hbase_repo.py` | HBase happybase 客户端（namespace `cpw`，列族 `d`） | `HBaseRepository` |
| `backend/app/data_sources/path_resolver.py` | 解析 4 DIM + 21 ODS 文件（兼容 `vehicle` 双层 `dt=dt=` 目录） | `resolve_ods_file` / `resolve_dim_files` |
| `backend/app/db.py`、`cache.py`、`config.py` | 连接池生命周期、Pydantic Settings；`cache.py` 为进程内 TTL 缓存（历史读与已完成实时窗口已接入，`health.cache_entries` 实时反映条目数；写作接口失效 `realtime:` 命名空间） | — |
| `sql/serving/01_schema_cpw_app.sql` | 01–15 表 + 3 张内部表（18 张 `CREATE TABLE`） | `infra/etl/bootstrap_db.py` |
| `sql/serving/02_seed_rt_rules.sql` | 4 条实时规则种子（R-OVERLOAD/R-CITY-PEAK/R-MISSING/R-UTIL-LOW） | 同上 |
| `sql/warehouse/03_ods_hdfs.sql` | HDFS ODS/DIM 外部表 + 7 天分区 + `cpw_dim.dim_slot`（96 slot 小表） | `infra/etl/hive_bootstrap.py --files 03_ods_hdfs.sql` |
| `sql/warehouse/04_dwd.sql` | DWD 4 张表（power / vehicle / pile_long / tri_aligned） | 同上 `--files 04_dwd.sql` |
| `sql/warehouse/05_dws.sql` | DWS `dws_panel`（5,000×96×7） | 同上 `--files 05_dws.sql` |
| `sql/warehouse/06_ads.sql` | ADS 7 张 + 5 张 staging（含精确分位数窗口函数） | 同上 `--files 06_ads.sql` |
| `sql/warehouse/07_cpw_app_views.sql` | `cpw_app` 12 个 Hive 逻辑视图（暴露 `data_date`/`dt`/反引号 `` `date` ``） | 同上 `--files 07_cpw_app_views.sql` |
| `sql/warehouse/01_ods.sql`、`02_ads.sql` | 旧本地单节点 Hive 验证脚本（保留历史，不参与新链路） | — |
| `infra/etl/bootstrap_db.py` | 建库/建 01–15 表/种子/创建 `cpw_ro`（只读 `cpw_app.*`） | `python infra/etl/bootstrap_db.py` |
| `infra/etl/build_all_tables.py` | 本地 7 天 ETL（pandas → MySQL），按天幂等 | `--dates all` 或 `--dates 20260907` |
| `infra/etl/hive_bootstrap.py` | PyHive 执行 `sql/warehouse/*.sql` 或单条查询；只对查询类语句 `fetchall` | `--files ...` / `--query "..."` |
| `infra/etl/load_hbase.py` | MySQL ADS → HBase 三张表（幂等覆盖） | `python infra/etl/load_hbase.py` |
| `infra/realtime/consume_window_agg.py` | Kafka 消费者：final / partial / pile / heartbeat → MySQL | 见 §5.4 |
| `infra/flink/window.sql` | Flink SQL 作业：车/网分侧 TUMBLE + CUMULATE partial | `docker compose exec -T jobmanager /opt/flink/bin/sql-client.sh -f /opt/flink/sql/window.sql` |
| `realtime/gen_10s_stream.py` | 15 分钟 ODS 展开为 10 秒事件流写 Kafka（车/网/桩 + 心跳），支持 `--dry-run`、`--limit-ticks` | 见 §5.3 |
| `realtime/README.md`、`realtime/simulator.py`、`realtime/flink_10s_aggregation.sql`、`realtime/rt_rule_config.csv` | 生成器说明/辅助模拟器/参考 SQL/规则配置表 | — |
| `infra/hadoop/` | `Dockerfile`（Hadoop 3.4.1 + Java 17）、`conf/{core-site,hdfs-site,yarn-site,mapred-site}.xml`、`hadoop-env.sh`、`yarn-env.sh` | `docker compose --profile hadoop up -d --build` |
| `infra/hive/conf-cluster/` | `hive-site.xml`（MySQL `cpw_meta` + HDFS warehouse + Tez）、`tez-site.xml`（Tez on YARN、`tez.counters.max=2000`） | 挂载到 `hive-metastore` / `hive` |
| `infra/hive/conf/` | 旧单节点 `hive-site.xml`（历史保留） | — |
| `infra/hbase/` | `Dockerfile`（Apache HBase 2.6.6 + Java 11）、`entrypoint.sh`（自动建 `cpw` 命名空间 + Thrift 9090）、`conf/` | `docker compose --profile hbase up -d --build`（需 `hbase-2.6.6-bin.tar.gz`） |
| `infra/scripts/hdfs_upload.sh` | 上传 `01-数据`（DIM/7 天 ODS）+ Tez 0.10.5 到 HDFS `/cpw` | 见 `docs/runbook.md` §3.4.1 |
| `infra/spark/sync_hive_to_mysql.py` | Spark 3.5 读 HDFS ORC → JDBC overwrite 写 MySQL 7 张 `ads_*` | 见 §4.3 |
| `infra/flink/window.sql` 挂载、`infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar` | Flink SQL 与 Kafka connector（JAR 被 `.gitignore` 忽略，需下载放置） | — |
| `docs/runbook.md` | 全部启动/验证/停止/重置/FAQ 命令 | — |
| `docs/decisions.md` | ADR-01 ~ ADR-16（架构与口径决策、踩坑记录） | ✅ |
| `tests/`、`backend/tests/` | 9 + 86 个自动化测试 | ✅ §6.3 |

> 不入库但运行必需的文件（被 `.gitignore` 忽略）：`.env`、`01-数据` junction、`infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar`、`infra/hive/lib/mysql-connector-j-8.4.0.jar`、`infra/spark/jars/mysql-connector-j-8.4.0.jar`、`infra/hbase/hbase-2.6.6-bin.tar.gz`、`logs/`。新环境按 `docs/runbook.md` §0、§3.3、§3.4.1 准备。

---

## 4. 数据层实现

### 4.1 MySQL `cpw_app`（服务库）

- 账号：`cpw_rw`（`cpw_app.*` ALL，写入 + API 读写）、`cpw_ro`（`cpw_app.*` SELECT，只读查询）。
- 01–15 表（`sql/serving/01_schema_cpw_app.sql`）：
  - DIM：`dim_grid`（28,110）、`dim_pile_info`（56,708）、`dim_station_info`（11,401）、`dim_grid_pile_profile`（24,416）
  - DWS：`dws_panel`（3,360,000 = 5,000×96×7）
  - ADS：`ads_kpi`（7）、`ads_district_supply`（112）、`ads_street_daily`（1,582）、`ads_grid_heatmap`（196,770）、`ads_grid_gap`（196,770）、`ads_pile_structure`（28）、`ads_quality`（112）
  - 实时：`rt_grid_15min`（final 窗口）、`rt_alert`、`rt_rule_config`（4 条规则）
  - 内部 3 表：`rt_grid_15min_partial`（provisional）、`rt_stream_state`（心跳与已处理窗口）、`rt_pile_15min`（桩侧在线统计明细）
- 当前本机实况（2026-12-26）：上述 18 张表都在 `cpw_app`；`cpw_app` 另有 C 侧 16–18 表时由 C 迁移创建，不归 B。

### 4.2 本地 Python ETL（口径基线）

- 命令：`python infra/etl/build_all_tables.py --dates all`（7 天约 5–6 分钟，按天幂等覆盖）；单日 `--dates 20260907` 约 45–60 秒。
- 逻辑：读 `01-数据` 4 DIM + 7 天 ODS（车侧兼容双层目录）→ 写 DIM、`dws_panel` 与 7 张 ADS。
- 口径（09-07 实测，MySQL 与 Hive/Spark 一致）：
  - 日充电量 `2,465,487.45 kWh`；峰值 `204,550.6 kW @ slot 72`；峰值负载率 `204,550.6 / 7,176,144 = 2.8504%`；`ads_kpi.load_ratio = (energy/24)/capacity = 0.0143152985`（日均口径）；`avg_charge_load_kw = 102,728.64375`。
  - 容量 `7,176,144 kW`、正常桩容量 `6,972,965 kW`、桩数 `56,708`、正常桩数 `54,987`、网格 `28,110`、有桩网格 `5,000`、区 `16`、街道 `226`。
  - 缺测率：`10,519 / 337,320 = 0.0311840389`（3.12%）、`10,519 / 60,000 = 0.1753166667`（17.53%）、`56,878 / 337,320 = 0.1686173367`（16.86%）。
  - 质量：`aligned_count=451,542`、`median_diff_kw=0`、`over_1kw_count=0`、`negative_power_rows=23`、`negative_pile_rows=43`、`pile_balance_error_rows=0`、`vehicle_duplicate_rows=2,079`、`invalid_vehicle_grid_rows=2,082`；`ads_quality` 每天 16 指标（`outage_*` 仅 09-07 有值）。
- 7 天 `ads_kpi`：01 `2,566,769.08 @ 239,976.1 slot73`；02 `2,569,595.98 @ 240,740.4 slot73`；03 `2,545,088.13 @ 245,745.9 slot74`；04 `2,565,085.60 @ 242,671.3 slot74`；05 `2,100,236.15 @ 205,379.0 slot72`；06 `2,089,761.45 @ 204,097.5 slot75`；07 `2,465,487.45 @ 204,550.6 slot72`。
- 注意：`logs/etl_all.log` 记录 1–6 日完整 DONE，09-07 在解析完 power 后日志尾部有一次 MySQL `2013 read timeout`；但当前库中 09-07 的 `dws_panel`（480,000 行）与全部 ADS 均完整，且其数值与 Hive 链路的 09-07 结果逐 cell 一致（说明 09-07 已补齐或由重跑完成）。若新环境重跑遇到 2013，可单日重跑 `--dates 20260907`（幂等）。

### 4.3 Hive 数仓（HDFS）+ Spark JDBC 回写

- 版本与部署：Hadoop 3.4.1（自建 `evcharging-hadoop:3.4.1-java17`）、Hive 4.1.0（外部 MySQL metastore 库 `cpw_meta`，HDFS warehouse `/cpw/warehouse`）、Tez 0.10.5 on YARN（`tez-site.xml` 小容器：AM/Task 512MB、heap 384MB；`tez.lib.uris` 指向 HDFS `/cpw/tez/tez-0.10.5/`）、Spark 3.5.0（一次性容器）。
- HDFS 数据：`/cpw/dim`（4 CSV）+ `/cpw/ods/{power,pile,vehicle}/dt=YYYYMMDD`（7 天约 3.4GB）+ `/cpw/tez/tez-0.10.5`。
- 四层表（全部 ORC + ZSTD、`dt` 分区；DWD/DWS `grid_id` 16 桶）：

| 层 | 表 | 7 天行数 | 说明 |
|---|---|---|---|
| DWD | `dwd_power_15min` | 18,555,489 | 负值保留并打 `dirty` |
| DWD | `dwd_vehicle_15min` | 36,122,792 | `SELECT DISTINCT` 去重 + 过滤非法 grid；`slot` 由 `substr(12,2)`/`substr(15,2)` 计算（勿用 `CAST(... AS TIMESTAMP)`，Hive 4.1 会丢时间部分） |
| DWD | `dwd_pile_long` | 39,180,300 | 12 桩型 × 3,265,025 个 grid×slot（`LATERAL VIEW stack(12,...)`） |
| DWD | `tri_aligned` | 3,265,025 | 桩侧左连电/车，`missing_*`、`diff_kw`、`within_tolerance`；09-07 `aligned_count=451,542` |
| DWS | `dws_panel` | 3,360,000 | 5,000×96×7；缺测/脏数据标记与 Python ETL 一致 |
| ADS | `ads_kpi` / `ads_district_supply` / `ads_street_daily` | 7 / 112 / 1,582 | 与 Python ETL 0 diff |
| ADS | `ads_grid_heatmap` / `ads_grid_gap` | 196,770 / 196,770 | 28,110×7；`ads_grid_gap` 用窗口函数精确线性插值分位数（非 `percentile_approx`） |
| ADS | `ads_pile_structure` / `ads_quality` | 28 / 112 | `ads_quality` 16 指标 × 7 天 |
| staging | `stg_power_slot` / `stg_outage` / `stg_power_stats` / `stg_pile_stats` / `stg_vehicle_stats` | — | 降低大表重复扫描；`stg_outage` 必须 LEFT JOIN `dim_grid_pile_profile`（该表只覆盖有桩网格） |

- 执行顺序：`03_ods_hdfs.sql` → `04_dwd.sql` →（DWD vehicle 全量后）`tri_aligned` 已包含在 04 → `05_dws.sql` → `06_ads.sql` → `07_cpw_app_views.sql`；全部通过 `infra/etl/hive_bootstrap.py --files ...`。
- Spark 回写命令：
  ```powershell
  docker compose --profile spark run --rm spark /opt/spark/bin/spark-submit `
    --master local[2] --driver-memory 1g `
    --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar `
    /spark-sync/sync_hive_to_mysql.py
  ```
  仅覆盖 7 张 `ads_*`；可用参数只同步部分表：`... sync_hive_to_mysql.py ads_grid_gap`。`date` 列由 `dt` 推导。
- 与 Python ETL 对比结论：7 张表行数/主键完全一致，**数值列 0 diff**（容差 1e-6 相对误差；`ads_grid_gap` 最大绝对差 4e-13，`ads_grid_heatmap.load_ratio` 最大绝对差 4.4e-16）。
- 完整启动/建表/口径与踩坑（Tez counters、dummy_path、`cpw_dim.dim_slot`、Hive 保留字 `` `date` ``）见 `docs/runbook.md` §3.4 与 `docs/decisions.md` ADR-11/12。

### 4.4 HBase 2.6.6

- 镜像：`infra/hbase/Dockerfile` 自建 `evcharging-hbase:2.6.6`（Apache HBase 2.6.6 tarball + Java 11，standalone 内置 ZooKeeper，`entrypoint.sh` 自动建 `cpw` 命名空间并启动 Thrift 9090）。
- 表（列族 `d`，`HBaseRepository` 负责路由/编码）：
  - `cpw:grid_latest`：rowkey=`grid_id`，28,110 行（最后一天 09-07 网格快照）
  - `cpw:street_daily`：rowkey=`district|street|date`，1,582 行
  - `cpw:street_15min`：rowkey=`district|street|date|slot(2 位)`，151,872 = 226×7×96 行
- 灌数：`python infra/etl/load_hbase.py`（从 MySQL ADS 读取，幂等覆盖，约 60 秒）。
- 使用：`.env` `HBASE_ENABLED=true`；`ports.grid_get` / `ports.street_scan` 优先 HBase，异常回退 MySQL 并在 `source` 如实写 `mysql.*`；`/api/v1/health` 报 `hbase connected=true mode=real`。

---

## 5. 后端与实时链路实现

### 5.1 通用后端约定（B 维护，A/C 依赖）

- 统一路由前缀 `/api/v1`（`backend/app/api/router.py`），共 27 个操作：B 18、C 9。
- 成功信封 `{meta, data}`，错误信封 `{error:{code,message,request_id,retryable}}`；状态码映射（`400/403/404/422/501/503/504`）在 `main.py`；所有响应带 `X-Request-Id`、`X-Elapsed-Ms`。
- 配置来自 `backend/app/config.py`（`.env`）：MySQL 读写/只读账号、`HIVE_ENABLED/HOST/PORT/DATABASE`、`HBASE_ENABLED/THRIFT_*`、`KAFKA_BOOTSTRAP_SERVERS`（宿主机 `localhost:9092`；容器内 Flink 用 `broker:19092`）、`REALTIME_SOURCE_MODE`（`replay` / `kafka_flink`）、`REALTIME_STALE_THRESHOLD_SEC=8`、缓存 TTL 配置项（`CACHE_TTL_*` 预留，当前未接入读接口）等；`MYSQL_MAX_EXECUTION_TIME_MS` 作为 `ports.select` 的 MySQL 会话超时上限（与调用方 `timeout_s` 取较小值）。`KAFKA_TOPIC_*`、`FLINK_JOBMANAGER_RPC`、`LLM_*`、`NL2SQL_*`、`FORECAST_*` 在 B 侧代码中未被读取（属脚本/C 侧配置）。；新增 `KAFKA_TOPIC_ALERT`（默认 `cpw-alert`）、`REALTIME_ALERT_PUBLISH_ENABLED=true`、`REALTIME_ALERT_FLUSH_TIMEOUT_SEC=2.0` 控制 API ack/规则修改向 `cpw-alert` 发布事件。
- `LocalDataSourcePorts`（`data_sources/ports.py`，全部 `async`，返回 `{rows,source,data_time,mode,elapsed_ms}`）：
  - `select(engine, sql, params, timeout_s=10, limit=500)`：`engine` 仅 `mysql`/`hive`；仅允许 SELECT/WITH；MySQL 用 `cpw_ro` + `MAX_EXECUTION_TIME`；Hive 用 PyHive（`cpw_app` 库，NOSASL）；`forecast_read` 由 C 实现。
  - `grid_get(grid_id)`：HBase `cpw:grid_latest`，仅最后一天；查不到/异常回退 MySQL 历史（按日）。
  - `street_scan(district, street, date, daily=False)`：HBase `cpw:street_15min`（最多 96 行）或 `cpw:street_daily`；异常回退 MySQL。
  - `realtime_read(kind, filters)`：复用 `RealtimeService` 的只读查询（overview/timeseries/alerts），透传窗口与 stale。
- `/api/v1/health`：返回 200；逐项真实探测 MySQL 连接池、HBase、Hive TCP、Kafka TCP、Flink REST `/overview`、可选 LLM、原始数据目录；`connected` 与 `mode` 如实区分：MySQL/Hive/HBase 可达为 `real`、不可达为 `mock`；**Kafka/Flink 是课程重放流水线，可达时 `connected=true, mode=replay`（`detail` 写 `pipeline=...; data=course replay`），不可达时 `connected=false, mode=mock`**；LLM 未启用 `mock`。`data.status=ok` 要求 MySQL/原始数据就绪，`REALTIME_SOURCE_MODE=kafka_flink` 时还要求 Kafka/Flink 可达，启用 HBase/Hive 时也要求其可达；否则 `data.status=degraded`、`meta.status=partial`。

### 5.2 B 的 18 个操作清单

| # | 方法与路径 | 作用 | 主要数据来源 |
|---|---|---|---|
| 1 | `GET /api/v1/health` | 各依赖真实健康状态 | 实时探测（MySQL/HBase/Hive/Kafka/Flink/LLM/原始数据） |
| 2 | `GET /api/v1/meta/metrics` | 指标枚举与定义（供 A/C 统一口径） | 静态常量 |
| 3 | `GET /api/v1/history/overview` | 指定日期/时段总览 KPI、区/街道聚合 | `ads_kpi` + `dws_panel` + `dim_grid` |
| 4 | `GET /api/v1/history/heatmap` | 全量 28,110 网格日快照或 5,000 网格分时热力 | `ads_grid_heatmap` / `dws_panel` + `dim_grid` |
| 5 | `GET /api/v1/history/rankings` | 区/街道/网格排名 | `ads_district_supply` / `ads_street_daily` / `dim_grid` |
| 6 | `GET /api/v1/history/daily-trend` | 市/区/街道/网格日趋势 | `ads_kpi` / `ads_district_supply` / `ads_street_daily` / `ads_grid_heatmap` |
| 7 | `GET /api/v1/history/pile-structure` | 桩型结构（4 组占比） | `ads_pile_structure` |
| 8 | `GET /api/v1/history/supply` | 缺口/闲置/供需/压力排名 | `ads_grid_gap` + `ads_grid_heatmap` + `dim_grid` |
| 9 | `GET /api/v1/history/timeseries` | 96 点分时曲线（城市/区/街道/网格，多指标） | `dws_panel` + `dim_grid` |
| 10 | `GET /api/v1/history/grid/{grid_id}` | 网格详情（指标、96 点曲线、桩结构、质量） | `dim_grid` + `ads_grid_heatmap` + `dws_panel` |
| 11 | `GET /api/v1/history/quality` | 数据质量审计指标 | `ads_quality` |
| 12 | `GET /api/v1/realtime/overview` | 最新窗口总览；无参时取 final ∪ partial 最新窗口，provisional 时 `phase=provisional`、`comparison.difference=null` 且注明“窗口未结束” | `rt_grid_15min` / `rt_grid_15min_partial` / `rt_alert` / `rt_stream_state` |
| 13 | `GET /api/v1/realtime/heatmap` | 实时 5,000 网格热力（同上 provisional 语义） | 同上 |
| 14 | `GET /api/v1/realtime/timeseries` | 实时分时（只取 final 窗口） | `rt_grid_15min` |
| 15 | `GET /api/v1/realtime/alerts` | 实时告警列表（只取 final 窗口；rule/level/state 等过滤） | `rt_alert` |
| 16 | `POST /api/v1/realtime/alerts/{alert_id}/ack` | 告警确认（幂等） | 更新 `rt_alert.state=acknowledged` |
| 17 | `GET /api/v1/realtime/rules` | 规则列表（含可调/固定标记） | `rt_rule_config` |
| 18 | `PUT /api/v1/realtime/rules/{rule_id}` | 修改阈值（`R-OVERLOAD` p0 固定 → 422）；更新后重算受影响 final 窗口告警 | `rt_rule_config` + `rt_grid_15min` + `rt_alert` |

> **响应 meta 口径（v1.2 §10.1）**：history / meta / health / realtime rules → `meta.mode=real`；realtime 的 overview / heatmap / timeseries / alerts / ack → `meta.mode=replay`，`source` 为 `kafka-flink.rt_grid_15min` 或 `kafka-flink.rt_alert`（课程重放经真实 Kafka/Flink 处理，不算 real 测算基线）。

> C 侧 9 个操作（供了解边界，不在 B 实现）：`GET /forecast/{overview,series,heatmap,grid/{grid_id},alerts,rules}`、`POST /forecast/alerts/{alert_id}/ack`、`PUT /forecast/rules/{rule_id}`、`POST /chat/turn`。

### 5.3 实时生产端：`realtime/gen_10s_stream.py`

- 输入：`01-数据/ods/{vehicle,power,pile}/dt=...`；把 15 分钟快照按 `--interval`（默认 10 秒）展开为 90 个节拍；`event_ts` 为模拟业务时间（毫秒）。默认只发 5,000 个有桩网格（`--all-grids` 放开）；车辆按 15 分钟值均分到 90 节拍并保留精度，最终窗口再舍入；车侧生成器内去重与离线口径一致。
- 输出 topic：`cpw-vehicle`、`cpw-power`、`cpw-pile`（仅非零桩型，`--pile-include-zero` 可发全零）、`cpw-heartbeat`（每 `--heartbeat-interval` 2 秒一条，`--no-heartbeat` 关闭）。
- 常用命令：
  ```powershell
  # 预览（不写 Kafka）
  python realtime/gen_10s_stream.py --dry-run --slots 69 --only vehicle,power,pile
  # 发送 slot 69-70 车/网/桩（真实节拍或按速率；rate 0 不限速）
  python realtime/gen_10s_stream.py --slots 69-70 --only vehicle,power,pile --rate 20000 --bootstrap localhost:9092
  # 调试：每时段只发前 1 个节拍（如桩侧 19,548 条，约 5 秒）
  python realtime/gen_10s_stream.py --slots 69 --only pile --limit-ticks 1 --rate 50000 --bootstrap localhost:9092
  ```
- 回放哨兵：非 dry-run 且未加 `--no-sentinel` 时，生成器结束会向 `cpw-vehicle` / `cpw-power` 的**所有分区**各发一条 `is_control=true`、`event_ts = 最后选中窗口结束 + 31000ms` 的控制事件（`--sentinel-grace-ms` 可调，默认 31s > 30s 水位线宽限）。它只推进水位线、关闭最后一个 final 窗口，不参与聚合也不落库；`--only pile` 不发车/网哨兵。
- Kafka 分区（对齐任务书参考图）：`cpw-vehicle` / `cpw-power` / `cpw-window-agg` = 6 分区，`cpw-alert` = 3 分区，`cpw-pile` / `cpw-window-partial` / `cpw-heartbeat` = 1 分区。由 `infra/realtime/init_kafka_topics.sh`（compose 一次性服务 `kafka-init`；`start.ps1 -WithRealtime` 在提交 Flink 前同步执行 `docker compose run --rm -T --no-deps kafka-init`，也可手动执行）幂等创建缺失 topic、对分区不足的 topic 执行 `--alter --partitions`（Kafka 不能缩分区）。
- 生产者背压：一包可含 ~2.86 万条（桩 1.96 万 + 车/网 0.9 万），librdkafka 队列设为 `queue.buffering.max.messages=1000000`、`max.kbytes=1048576`、`message.timeout.ms=120000`；`BufferError` 时循环 `poll(0.2)` 重试，rate/realtime 等待用 `sleep_drain` 持续 poll 消化回执，避免 `BufferError: Local: Queue full` 导致生成器退出。
- 规模参考（10 秒粒度、5,000 有桩网格，slot 69）：网侧 369,720 条、车侧 447,120 条、桩侧 1,759,320 条（每节拍 19,548 条 = 4,068 个网格 × 平均 ~4.8 个非零桩型）。

### 5.4 Flink 作业：`infra/flink/window.sql`

- 版本：Flink 1.20.5-scala_2.12-java17 + `flink-sql-connector-kafka-3.3.0-1.20.jar`（单文件挂载）。
- 语义：`table.local-time-zone=Asia/Shanghai`；Kafka source 以 `event_ts` 生成 rowtime，水位线 `rowtime - 30s`；`scan.startup.mode=latest-offset`（新作业从最新位点消费，作业先于生成器启动；checkpoint 恢复时按保存位点续跑）；`table.exec.source.idle-timeout=5s`。；`scan.topic-partition-discovery.interval=30 s`（新提交作业 30 秒发现一次新分区）。
- 哨兵过滤：车/网 source 增加 `is_control BOOLEAN`；`cpw_vehicle_events` / `cpw_power_events` 临时视图过滤 `is_control=true` 的哨兵行，哨兵只推进水位线、不进入 AVG/SUM/partial。
- Checkpoint / 重启：`docker-compose.yml` 的 `FLINK_PROPERTIES` 配置 `execution.checkpointing.interval=10 s`、`EXACTLY_ONCE`、`min-pause=5 s`、`timeout=60 s`、`num-retained=3`、`state.backend.type=hashmap`、`state.checkpoints.dir=file:///opt/flink/checkpoints`、`restart-strategy.type=fixed-delay`（attempts 10、delay 10s）；`tmp/flink-checkpoints` 以 host bind 挂到 JM/TM（容器进程为 `flink` 用户，目录可写），实测 10 秒完成 `chk-1..N`。Flink 无 HA，JM 容器重建后仍需重新提交作业。
- 两个分侧流：
  - 网侧：`AVG(charge_load)` per `(window_start, window_end, grid_id)`，`side='power'`
  - 车侧：`SUM(num_vehicle)` / `SUM(num_vehicle_c)` per 窗口与网格，`side='vehicle'`
  - 不做 `INNER JOIN`，避免单侧缺失丢网格；消费端按 `(window_start, grid_id)` 合并两侧并补齐 5,000 格。
- 两套 sink（`BEGIN STATEMENT SET; ... END;`）：
  - `TUMBLE 15min` → `cpw-window-agg`（final，用于落库、告警、对账）
  - `CUMULATE 30s step / 15min size` + `window_end < window_start + 15min` → `cpw-window-partial`（provisional 旁路；只用于最新未关窗展示）
- 提交（JM 重启后需重新提交，Flink 未配 HA）：
  ```powershell
  docker compose exec -T jobmanager /opt/flink/bin/sql-client.sh -f /opt/flink/sql/window.sql
  Invoke-RestMethod http://localhost:8081/jobs/overview | ConvertTo-Json -Depth 5
  ```
  实测作业名 `insert-into_default_catalog.default_database.cpw_window_agg_sink_1,...,cpw_window_partial_sink_2`，状态 `RUNNING`，使用 1/2 slots。
- 注意：`cpw-window-partial` 输出量很大（每个 30s step 每网格每侧一行；一次 2 个 slot 的测试可产生约百万条），Kafka 磁盘/消费端内存需留意；调试可用 `--no-partial` 不消费部分聚合。

### 5.5 消费者：`infra/realtime/consume_window_agg.py`

- 订阅 topic（默认 4 个）：`cpw-window-agg`、`cpw-heartbeat`、`cpw-pile`、`cpw-window-partial`；`--no-pile` / `--no-partial` / `--no-heartbeat` 可关闭。`--alert-topic cpw-alert` 为告警输出 topic（`--no-alert-produce` 可关闭发布）。
- 落库规则：
  - final：`buffer[(ws,we)]` 攒齐，空闲 `--flush-idle`（默认 1.5s）后调 `service.process_window_rows`：按 `(grid_id, window_start)` 幂等 upsert 5,000 行 `rt_grid_15min`（保留已有桩数/分侧合并），并重算该窗口 `rt_alert`（按 `alert_id = rule_id:YYYYMMDDHHMM:grid_id|CITY` 幂等 upsert/删除，ack 状态保留）；同时把 `created/updated/deleted` 告警事件（含窗口、网格、value/threshold/state 等）按 key=`alert_id` 发布到 `cpw-alert`（flush 10s，失败只记日志不影响落库）。；`updated` 仅在实际字段变化时发布（规则重算不会刷屏），发布器 `AlertPublisher` 与 API 共用。
  - partial：每个 `(window_start, grid_id, side)` 只保留最新 step，写 `rt_grid_15min_partial`（4,996 行级别），不参与告警与对账；final 到来后删除该窗口 partial。
  - pile：按 `(window_start, window_end)` 汇总每个 `(grid_id, pile_type)` 的末值 `pile_total`，写 `rt_pile_15min` 并把合计 `online_pile_count` 更新到 `rt_grid_15min` / `rt_grid_15min_partial` 对应行；未收到桩侧消息的网格保持 NULL（missing），不以正常桩数代替。
  - heartbeat：`service.touch_heartbeat` 更新 `rt_stream_state` 的实际心跳/进度时间（**只有真实 Kafka 心跳或成功落库才续期**；API 轮询/健康检查/读库不刷新）。
- API 写入与 `cpw-alert`：`POST /api/v1/realtime/alerts/{alert_id}/ack` 在状态真正变为 acknowledged 时发布 `acknowledged` 事件（含 `acknowledged_by` / `acknowledged_at`，key=`alert_id`）；`PUT /api/v1/realtime/rules/{rule_id}` 在阈值或开关实际变化时发布 `rule_updated`（含 `previous_threshold` / `previous_enabled`、受影响 `window_start`/`window_end`，key=`rule_id`），随后重算受影响 final 窗口并发布告警变化。API 侧 `alert_sink` 懒加载 `AlertPublisher`（`KAFKA_TOPIC_ALERT`，flush 2s），任何 Kafka 超时/失败只打印 `[realtime] alert sink failed` / `[alert-publisher]`，不影响 MySQL 写入和 HTTP 200。
- 消费者自动提交 offset 仅在无待落库缓冲时（成功落库后提交）；`--idle-exit N` 用于测试：连续 N 秒无消息且无缓冲自动退出。
- 实测（2026-12-26）：
  - 窗口 17:00–17:15（slot 69，final）：5,000 行，网侧 4,108 行有效、车侧 4,968 行有效；API overview 返回 `charge_load_kw=174,246.0`（partial，4,108/5,000）、`veh_count=362,295.99756`（partial）、`charging_veh_count=14,494.95873`（partial）。
  - provisional 窗口 17:15–17:30（slot 70）：`rt_grid_15min_partial` 4,996 行；无参 overview `phase=provisional`、`charge_load_kw=194,712.4` / `veh_count=361,124.4`、`comparison.difference=null`。
  - 桩侧补验：`--slots 69 --only pile --limit-ticks 1` 发 19,548 条 → 消费者 `pile window 17:00 rows=19548 pile_grids=4068 total=45481`；`rt_pile_15min` 4,068 行合计 45,481，`rt_grid_15min` 17:00 窗口 4,068 个网格 `online_pile_count` 非空合计 45,481（其余 932 个网格保持 NULL=missing）；API slot 69 overview 的 `online_pile_count=45,481`、quality=`partial`。
  - 告警：`rt_alert` 996 行（R-OVERLOAD p0：990 open + 5 acknowledged；R-MISSING p1：1 open；`alert_count` 指标=991 条 open/kept）。
  - 哨兵 / checkpoint / cpw-alert 实测（2026-12-27）：提交新版 `window.sql` 后 10 秒内完成 `chk-1`（`file:/opt/flink/checkpoints/<jid>/chk-1`，`state.backend=hashmap`）；用仅 1 个节拍 + 哨兵的 slot 80（19:45–20:00）回放，无后续 slot 事件，`cpw-window-agg` 增 9,089 行、Flink 自动关窗输出 final（5,000 行 `rt_grid_15min`、partial 被清理），消费者生成 `rt_alert` 897 条（896 R-OVERLOAD + 1 R-MISSING），`cpw-alert` 同步收到 897 条 `created` 事件；`__sentinel__` 未写入 `rt_grid_*`/`rt_alert`。
  - 分区对齐 + API 事件实测（2026-12-27）：`kafka-init` 将 `cpw-vehicle/power/window-agg` 1→6、`cpw-alert` 1→3（`cpw-pile/partial/heartbeat` 保持 1）；运行中的 Flink 作业在下一个发现周期记录 `Discovered new partitions: [cpw-vehicle-1..5]`、`[cpw-power-1..5]`（`StartingOffset: -2` 即 earliest），随后 slot 81（20:00–20:15）正常关窗：9,901 行聚合结果分布到 `cpw-window-agg` 6 分区（p0 +2,940 / p1 1,093 / p2 1,671 / p3 2,021 / p4 921 / p5 1,255 = 网侧 4,940 + 车侧 4,961），消费者写 `rt_grid_15min` 5,000 行（桩侧 4,862 网格合计 54,227）、`rt_alert` 1,006 条并分布到 `cpw-alert` 3 分区（p0 +349 / p1 333 / p2 324 = 1,006），`cpw-live` 各分区 lag=0；用 `broadcast_sentinels` 在 6 分区临时 topic 实测 2 流 × 6 分区 = 12 条控制消息，每个分区均收到 2 条 `is_control=true` 记录（临时 topic 已删）。API 实测：`POST /alerts/R-OVERLOAD:202609071945:100_134/ack` 返回 200，`cpw-alert` p0 offset 2737 收到 `acknowledged`（`acknowledged_by=ops-verify`，window 19:45–20:00）；`PUT /rules/R-UTIL-LOW` 0.0143→0.015→0.0143 各产生 1 条 `rule_updated`（窗口 19:45–20:00），未产生多余告警事件，规则已还原；`pytest tests backend/tests -q` → **95 passed**。

### 5.6 实时规则与断流语义

| rule_id | level | 默认阈值 | 可调 | 说明 |
|---|---|---|---|---|
| `R-OVERLOAD` | p0 | 0.05（ratio，5%） | ❌ 固定（PUT 返回 422） | 网格 `charge_load_kw / capacity_kw > threshold` |
| `R-CITY-PEAK` | p1 | 230,000 kW | ✅ | 全市窗口总负荷超阈值 |
| `R-MISSING` | p1 | 0.05（5%） | ✅ | 窗口单侧缺测网格占比超阈值 |
| `R-UTIL-LOW` | p2 | 0.0143 | ✅ | 默认关闭（`enabled=0`） |

- stale：`rt_stream_state.updated_at` 超过 `REALTIME_STALE_THRESHOLD_SEC=8s` 或 Flink 不可达/两侧进度停止 → API 标明 `meta.status=stale`、`meta.stale=true`、`data_time=上一条真实心跳/窗口时间` 并保留最后值；stale 判定在 `RealtimeService._connection()` 读取 `rt_stream_state` 与设置项。**overview / heatmap / timeseries / alerts 均已统一接入该判定**（实测消费者停止后四者均返回 stale）；`rules` 是配置接口不受影响。
- `PUT /api/v1/realtime/rules/{rule_id}` 修改阈值后，会重算受影响 final 窗口的告警（保留已 ack 状态），`R-OVERLOAD` 固定不可改。；阈值/开关实际变化时同时发布 `rule_updated` 与重算后的告警变化到 `cpw-alert`。
- `.env` 已设 `REALTIME_SOURCE_MODE=kafka_flink`（模板 `.env.example` 与 `config.py` 默认 `replay`，表示离线开发时不以 live Kafka/Flink 作为必需源）。该开关影响 `/api/v1/health`：`kafka_flink` 时 health 要求 Kafka/Flink 可达，且 `sources` 中 Kafka/Flink 的 `mode` 按 v1.2 §10.1 标为 `replay`（真实 Kafka/Flink 处理的课程重放，`detail` 写 `pipeline=kafka_flink; data=course replay`），停掉后为 `connected=false, mode=mock`。**按 v1.2 §10.1，实时接口响应 `meta.mode=replay`、`source=kafka-flink.rt_grid_15min`（告警/确认为 `kafka-flink.rt_alert`），规则配置读写为 `mode=real, source=mysql.rt_rule_config`；历史/元数据等真实测算基线为 `mode=real`。** 修改 `.env` 后需重启 uvicorn。

---

## 6. 实测证据台账（2026-12-26）

### 6.1 服务与端口（本机）

| 服务 | 版本/镜像 | 宿主端口 | 备注 |
|---|---|---|---|
| MySQL | mysql:8.0.36 | 3307（本机 3306 被本地 mysqld 占用，`.env` 设 `MYSQL_HOST_PORT=3307`、`MYSQL_PORT=3307`） | `cpw_app` + `cpw_meta`；root 密码本机 `change_me_dev`（`MYSQL_PASSWORD` 本机系统环境变量会覆盖 `.env`） |
| Kafka | apache/kafka:4.1.0（KRaft） | 9092（容器内 Flink 用 `broker:19092`） | 7 topics：`cpw-vehicle/power/pile/window-agg/window-partial/alert/heartbeat` |
| Flink | flink:1.20.5-scala_2.12-java17 | 8081（RPC 6123） | 1 JM + 1 TM（2 slots） |
| HBase | `evcharging-hbase:2.6.6`（自建；Apache HBase 2.6.6 + Java 11） | 9090（Thrift）、16010（Master UI） | 需 `infra/hbase/hbase-2.6.6-bin.tar.gz` 构建 |
| Hadoop | `evcharging-hadoop:3.4.1-java17`（自建） | namenode 9870/8020、datanode 9864、RM 8088 | Java 17 + `--add-opens` |
| Hive | apache/hive:4.1.0 | hive 10010→10000（本机 10000 被 Sangfor 占用）、10002；metastore 9083 | 外部 MySQL `cpw_meta`；warehouse `hdfs://namenode:8020/cpw/warehouse` |
| Spark | apache/spark:3.5.0 | 无（一次性 `run --rm`） | 读 HDFS ORC 写 MySQL |
| FastAPI | 本地 `.venv`（Python 3.13） | 8000 | `--app-dir backend` |

> Compose 不包含 `redis`；本机 `docker ps` 里的 `redis` 容器不是本项目的一部分。读接口使用 `backend/app/cache.py` 的进程内 TTL 缓存：历史读按 `CACHE_TTL_HISTORY_SEC`（默认 60s），仅显式 `date+slot` 且窗口为 `final` 的实时 overview/heatmap 按 `CACHE_TTL_REALTIME_SEC`（默认 5s）；缓存只存数据，连接/`stale` 元数据每次实时重算，告警确认与规则更新会失效 `realtime:` 命名空间。

### 6.2 数据/接口实测

- Hive DWD/DWS/ADS 行数与 09-07 KPI：见 §4.2、§4.3。
- MySQL `ads_kpi` 反查（Hive 回写后）：09-07 `2,465,487.45 / 204,550.6 / slot 72 / load_ratio 0.014315298543340274`，其余 6 天见 §4.2。
- HBase 2.6.6：`street_daily 1,582 / street_15min 151,872 / grid_latest 28,110`；`ports.grid_get`、`ports.street_scan` 走 `hbase.cpw:*` 通过。
- 当前 `/api/v1/health`（2026-12-26 实测，`.env` 已设 `kafka_flink`）：MySQL/Hive/HBase `connected=true, mode=real`；Kafka/Flink `connected=true, mode=replay`（课程重放流水线）；LLM `connected=false, mode=mock`；`data.status=ok, meta.status=ok`。停掉 Kafka/Flink 后，它们会如实显示 `connected=false, mode=mock`，`data.status=degraded, meta.status=partial`。
- 当前实时表：`rt_grid_15min` 5,000 行（17:00 窗口，含 partial 质量标记；`online_pile_count` 4,068 非空=45,481）；`rt_grid_15min_partial` 4,996 行（17:15 窗口）；`rt_alert` 996 行；`rt_pile_15min` 4,068 行；`rt_rule_config` 4 行；`rt_stream_state` 1 行。
- 当前运行容器（19:xx 启动实时栈后）：MySQL、Hadoop 4 件套、Hive Metastore、HiveServer2、HBase 2.6.6、Kafka、Flink JM/TM，合计约 4.3GB / 7.5GB Docker VM 内存。

### 6.3 自动化测试

```powershell
# 根：9 个测试（含 27 操作契约、路径解析、双层车侧目录、Docker Compose 服务名）
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
# 实测: Ran 9 tests in ~6s, OK

# 后端：20 个测试（history 9 接口、realtime 7 接口、agents/forecast 契约、Hive 集成实查）
.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v
  # 实测: 根 9 + 后端 86 = 95 passed（含 test_hive_integration：select(hive) 查 cpw_app.ads_kpi / dim_grid，health hive connected=true；C 侧 agent/问数 63 个测试；新增 API 告警事件单测 3 个）
```
> 注意：`.venv` 没有安装 `pytest`，用 `unittest discover`；`backend/tests/common/test_hive_integration.py` 在 Hive 不可达时自动 skip，Hive 可达时真实查询 Hive。

### 6.4 日志位置（本机 `logs/`，不入库）

| 文件 | 内容 |
|---|---|
| `etl_all.log` | Python 7 天 ETL 日志（1–6 日 DONE；尾部 09-07 一次 read timeout，见 §4.2 说明） |
| `consumer.log` | 早期实时窗口消费日志（窗口 17:00，rows=9076 → 5,000 落库） |
| `consumer_pile.log` | 本次桩侧补验：`pile window 2026-09-07 17:00 rows=19548 → pile_grids=4068 total=45481` |
| `gen_pile.log` | 本次桩侧发送：`sent=19548 elapsed=4.7s` |
| `flink_submit.log` | `window.sql` 提交日志与 Job ID |
| `hive_dwd_vehicle.log`、`hive_dws.log`、`hive_ads.log`、`spark_sync.log`、`hive_gap_fix.log`、`spark_sync_gap.log`、`hive_views.log` 等 | Hive/Spark 全链路实测日志（含最终 0 diff 版本） |
| `compare_ads.py` | 与 Python ETL 基线对比脚本（`cpw_app_pyref` 为临时库，对账后已 drop；需要复跑时按 §3.4.3 重建基线） |

---

## 7. 从零到可演示：命令速查

```powershell
# 0) 一次性准备（详见 runbook §0 / §3.3 / §3.4.1）
#   - .env（复制 .env.example；本机 3307/10010/9090 等）
#   - 01-数据 junction
#   - Kafka connector JAR、MySQL JDBC JAR、hbase-2.6.6-bin.tar.gz
#   - docker compose --profile hadoop build ; docker compose --profile hbase build
#   - HDFS 上传 hdfs_upload.sh（Tez 0.10.5 + 01-数据）

# 1) 基础服务 + 实时栈
docker compose up -d mysql
docker compose --profile realtime up -d        # broker + jobmanager + taskmanager
# 2) HBase 2.6.6 + 灌数
docker compose --profile hbase up -d --build hbase
.\.venv\Scripts\python.exe infra\etl\load_hbase.py
# 3) 初始化服务库（01–15 + 规则 + cpw_ro）
.\.venv\Scripts\python.exe infra\etl\bootstrap_db.py
# 4) 本地离线 ETL 7 天（口径基线）
.\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates all

# 5) 实时链路（先建 topic，runbook §3 有循环命令；已存在则跳过）
docker compose exec -T jobmanager /opt/flink/bin/sql-client.sh -f /opt/flink/sql/window.sql
# 另开终端启动消费者（常驻；测试可加 --idle-exit 30）
.\.venv\Scripts\python.exe infra\realtime\consume_window_agg.py --bootstrap localhost:9092 --group-id cpw-window-agg-consumer
# 再开终端发送窗口（或先 --limit-ticks 1 验证桩侧）
.\.venv\Scripts\python.exe realtime\gen_10s_stream.py --slots 69-70 --only vehicle,power,pile --rate 20000 --bootstrap localhost:9092

# 6) 后端
uvicorn app.main:app --app-dir backend --reload --port 8000     # /docs & /api/v1/health

# 7) 大数据离线链路（内存不足时先 docker compose --profile realtime stop）
docker compose --profile hive up -d
# 依次: 03_ods_hdfs.sql -> 04_dwd.sql -> 05_dws.sql -> 06_ads.sql -> 07_cpw_app_views.sql
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 03_ods_hdfs.sql
# ... 其余文件同理；最后 Spark 回写：
docker compose --profile spark run --rm spark /opt/spark/bin/spark-submit --master local[2] --driver-memory 1g --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar /spark-sync/sync_hive_to_mysql.py

# 8) 验证测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v
```

Hive 全量耗时参考（7 天，7.5GB Docker VM）：DWD vehicle 575–611s、pile_long 191s、tri_aligned 149–317s、DWS 203–296s、ADS 8 分钟级（463s）、Spark 22–25s。**离线全量前先停 Kafka/Flink** 腾内存。

---

## 8. 已知限制、踩坑与注意事项（接手必读）

1. **内存**：Docker VM 仅 ~7.5GB；Hadoop/Hive 全量任务与 Kafka/Flink 同时运行会紧张。跑 Hive 前 `docker compose --profile realtime stop`。当前全栈运行约 4.3GB，仍建议不要在跑大查询时并发重放实时流。
2. **Flink 无 HA**：JM 容器重启后作业丢失，必须重新 `sql-client.sh -f /opt/flink/sql/window.sql`；Kafka topics 也存放在容器内（如果 `down` 删除容器后重建，需重新建 topic，见 runbook §3）。
3. **实时消费者不是容器服务**：`consume_window_agg.py` 需要在宿主机/后台手动运行（本项目一直如此）；不运行消费者则 Flink 输出不会落 MySQL，`/realtime/*` 会停在旧窗口直到 stale。建议交接后如需演示，用独立终端或进程管理器常驻（可选项见 §10）。
4. **确定性/幂等**：`process_window_rows` 以 `(grid_id, window_start)` 幂等覆盖；重复消费同一窗口不会重复累计（缺测网格补齐 5,000）；`rt_alert` 以确定性 `alert_id` upsert 并保留 ack。
5. **实时模式/meta 语义**：`.env.example`/`config.py` 默认 `REALTIME_SOURCE_MODE=replay`；本机 `.env` 为 `kafka_flink`（health 要求 Kafka/Flink 可达；可达时 health 的 Kafka/Flink 来源 `mode=replay`，因为输入是课程重放而非线上实测）。按 v1.2 §10.1，`/realtime/*` 的 `meta.mode=replay`、`source=kafka-flink.*`；`rules` 为 `mode=real`；历史/元数据为 `mode=real`。不要再把实时接口改回 `meta.mode=real`。
6. **Hive 4.1 坑**（均已在 SQL 中修复，改 SQL 时勿回退）：
   - `CAST('yyyy-MM-dd HH:mm' AS TIMESTAMP)` 丢时间部分 → 车侧 `slot` 用 `substr` 解析；
   - `date` 是保留字 → `cpw_app` 视图暴露 `data_date`、`dt` 与反引号 `` `date` `` 别名（MySQL 方言 SQL 在 Hive 视图上可直接跑）；
   - Tez 默认 `tez.counters.max=120` 不足 → `tez-site.xml` 设 2000/500，改后 `docker compose restart hive`；
   - Tez 上无 FROM 的 `SELECT explode(array(...))` 会报 `dummy_path` → 96 slot 用实体表 `cpw_dim.dim_slot`；
   - `dim_grid_pile_profile` 只有 5,000 个有桩网格的 24,416 行 → 统计全量 28,110 网格时不能 INNER JOIN 它（`stg_outage` 曾因此把 `all_observed` 算错，已改 LEFT JOIN）；
   - 分位数：`ads_grid_gap` 必须用精确线性插值（窗口函数），`percentile_approx` 与 pandas 有可见差异（曾 34,663 cell 超差）。
7. **HDFS 车侧目录**：原始数据 09-03~09-07 为 `vehicle/dt=YYYYMMDD/dt=YYYYMMDD/vehicle_15min.csv` 双层；`hdfs_upload.sh` 上传为扁平 `/cpw/ods/vehicle/dt=YYYYMMDD/vehicle_15min.csv`，`03_ods_hdfs.sql` 的分区 LOCATION 也是扁平路径。若用旧脚本上传过，重跑脚本或 `ALTER TABLE ... SET LOCATION`（否则 ODS vehicle 只读到 2 天）。
8. **Hive/Spark/Tez/HBase 依赖文件不入库**：`hive/lib`、`spark/jars` 的 JDBC 驱动、`hbase-2.6.6-bin.tar.gz`（~342MB）、Flink Kafka connector、Tez 0.10.5 二进制（上传到 HDFS；本地临时解压目录即可）。新环境必须按 runbook 准备，否则 build/提交/回写会失败。
9. **端口冲突**：本机 10000 被 Sangfor 占用 → `.env` `HIVE_HOST_PORT=10010`/`HIVE_PORT=10010`；3306 被本地 mysqld 占用 → `MYSQL_HOST_PORT=3307`/`MYSQL_PORT=3307`。换机器时按实际改 `.env`，不要改 compose 默认契约。
10. **MySQL 密码双来源**：本机 Windows 系统环境变量 `MYSQL_PASSWORD` 会覆盖 `.env`，Docker MySQL 的 `cpw_rw` 实际密码以容器为准（本机为系统环境变量值）；`cpw_meta`/root 为 `change_me_dev`。若后端/Spark 报 Access denied，先核对 `docker exec evcharging-mysql mysql -uroot -p... -e "SELECT user,host FROM mysql.user"` 与 `SHOW GRANTS`。
11. **Python ETL 09-07 日志超时**：`build_all_tables.py --dates all` 在本机日志末尾出现过一次 pymysql 2013 read timeout；库中数据完整且与 Hive 一致。新环境若遇到，单日重跑（幂等）或分天跑。
12. **性能坑（已修复）**：`process_pile_rows` 原对 4,000+ 网格逐个 `UPDATE rt_grid_15min`，一次桩窗口落库约 25 秒并阻塞心跳；现已改为 `UPDATE rt_grid_15min JOIN rt_pile_15min` + `UPDATE rt_grid_15min_partial JOIN ...` 两条批量语句，实测 0.49 秒。
13. **实时测试流量规模**：`cpw-window-partial` 每 30s step 每网格每侧一行，2 个 slot 可产出 ~100 万条；调试时尽量 `--no-partial` 或只发 `--limit-ticks 1` 的桩/单侧。
14. **HBase 版本说明**：早期用社区 `harisekhon/hbase:2.1` 仅作演示，现已替换为自建 Apache HBase 2.6.6（ADR-13）；`hbase_repo.py`/`load_hbase.py` 注释已同步更新。
15. **`logs/`、`01-数据`、`.env`、`cpw_app_pyref`**：均属本地运行物，不入库；`cpw_app_pyref` 是本次对账临时库，已删除（重建方法见 runbook §3.4.3 说明）。
16. **读缓存与连接池（ADR-17 已接入）**：历史读与显式 `date+slot` 的 `final` 实时窗口使用 `backend/app/cache.py` 的 TTL 缓存，连接/`stale` 元数据每次实时重算，`ack`/`PUT rules` 失效 `realtime:` 命名空间；`MySQLRepository` 通过进程内连接池复用连接（`MYSQL_POOL_SIZE`，默认 16），健康检查的 `cache_entries` 实时反映缓存条目数。
17. **参考图分区数（已对齐）**：任务书 PPT 标注 `cpw-vehicle/power/window-agg` 6 分区、`cpw-alert` 3 分区；本地已由 `kafka-init`（`infra/realtime/init_kafka_topics.sh`）对齐为 6/6/6/3（另 3 个 topic 1 分区），`start.ps1 -WithRealtime` 自动执行，可重复运行但只增不减。单机单 broker 下多分区仍由 1 个 Flink source subtask / 1 个消费者实例处理，但 key 分布与并行扩展已和参考图一致；哨兵按 topic 元数据向每个分区各发一条。

---

## 9. 交接清单（接手时逐项确认）

- [ ] 能启动 MySQL + backend，`GET /api/v1/health` 返回 200，`mysql/hive/hbase` `connected=true`（Kafka/Flink 视是否启动）。
- [ ] 能跑 `bootstrap_db.py` 与 `build_all_tables.py --dates 20260907`（会重建当日 MySQL 数据，幂等）。
- [ ] 能跑 `python -m unittest discover -s tests`（9）与 `backend/tests`（86，共 95；或 `pytest tests backend/tests -q`）。
- [ ] 能跑实时链路：`docker compose --profile realtime up -d` → 提交 `window.sql` → 启动消费者 → `gen_10s_stream.py --slots 69-70 --only vehicle,power,pile`（或先用 `--limit-ticks 1` 发桩侧）→ 查 `/api/v1/realtime/overview`。
- [ ] 如需改数仓 SQL：知道 `hive_bootstrap.py` 的执行方式、Tez counters/`dim_slot`/`substr` 三处坑，改完用 `cpw_app_pyref` 对账流程验证 0 diff。
- [ ] 知道 `forecast_read` 是 C 的接口，B 侧不实现；C 的 Agent 通过 `LocalDataSourcePorts` 调 `select`/`grid_get`/`street_scan`/`realtime_read`。
- [ ] 知道需要手工准备的不入库文件（.env / junction / 3 个 JAR / HBase tarball / Tez 解压目录）。

---

## 10. 后续可选优化（非契约缺口，按时间取舍）

1. **常驻消费者**：把 `infra/realtime/consume_window_agg.py` 做成 compose 服务或 Windows 计划任务/进程守护，避免演示时忘记启动；并在 `PUT rules` 后按需重启或发控制消息。
2. **桩侧批量更新（已完成 2026-12-27）**：`process_pile_rows` 已改成 JOIN `rt_pile_15min` 的两条 UPDATE，0.49s 完成。
3. **partial 主题减量**：把 `CUMULATE` 输出频次降低（如 60s step）或改成只在 API 层从 final 聚合 provisional，减少 Kafka 流量与消费者内存。
4. **Hive 结果完全替代 Python ETL 的 ADS**：目前 MySQL `ads_*` 可由 Spark 覆盖，但 `dws_panel` 的 MySQL 表仍由 Python ETL 写入；若要统一，可再增加 `dws_panel` 的 Spark 回写（需处理 3,360,000 行写入耗时）。
5. **LLM/预测集成**：`FORECAST_MODE=placeholder`、`LLM_ENABLED=false` 是 C 侧配置；B 侧无需改动，但 health 会如实显示 `llm mock`。
6. **`cpw-alert` 主题（已完成 2026-12-27，ADR-16 扩展）**：消费者在 final 窗口重算后发布 `created/updated/deleted`；API ack 发布 `acknowledged`、PUT rules 发布 `rule_updated`（并重算受影响窗口），API 发布失败只记日志。

---

## 11. 相关文档索引

- 契约与口径：`开发与协作指南.md`（v1.2）
- 运行手册：[`docs/runbook.md`](runbook.md)（§3.1 ETL、§3.2 实时消费者、§3.3 HBase 2.6.6、§3.4 Hadoop/Hive/Spark 全链路、§5 FAQ）
- 决策记录：[`docs/decisions.md`](decisions.md)（ADR-07 本地 ETL、ADR-08 历史/实时接口、ADR-09 在线桩与 HBase、ADR-10 provisional、ADR-11/12 Hive 与全量数仓、ADR-13 HBase 2.6.6）
- 实时生成器说明：[`realtime/README.md`](../realtime/README.md)
- 根说明：[`README.md`](../README.md)（§2.4 / §2.5 快速入口）
