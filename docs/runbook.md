# Docker 基础服务运行手册（B / v1.2）

> 所有命令都在项目根目录 `C:\school\electric\EVcharging` 的 PowerShell 执行。
> 前提：Docker Desktop 已启动（`docker info` 有输出）。
> 本手册偏运行命令；B 侧交付清单、实现结构与实测证据总览见 [`docs/handover.md`](handover.md)。

## 0. 一次性准备

```powershell
# 挂载原始数据（本机路径按实际调整；已在仓库根生成 01-数据 junction 可跳过）
cmd /c mklink /J "C:\school\electric\EVcharging\01-数据" "C:\school\electric\电力系统数据分析综合实践\01-数据"

# 环境变量（.env 已被 .gitignore 忽略）
Copy-Item .env.example .env
# 编辑 .env：本地 Docker 默认使用 change_me_dev（与 compose 默认一致），也可改成自定义密码
# 若本机 3306 已被本地 MySQL 占用：在 .env 设置 MYSQL_HOST_PORT=3307 与 MYSQL_PORT=3307
# （compose 端口映射为 "${MYSQL_HOST_PORT:-3306}:3306"；当前本机 .env 已设为 3307）

# Flink 1.20 Kafka SQL Connector JAR（*.jar 被 .gitignore 忽略，新环境需下载一次）
# 已放置：infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar
New-Item -ItemType Directory -Force -Path infra/flink/lib | Out-Null
curl.exe --ssl-no-revoke -L -o infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar `
  "https://repo1.maven.org/maven2/org/apache/flink/flink-sql-connector-kafka/3.3.0-1.20/flink-sql-connector-kafka-3.3.0-1.20.jar"
```

## 1. 服务清单（docker-compose.yml）

| 服务名 | 镜像 | profile | 端口 | 作用 |
|---|---|---|---|---|
| `mysql` | mysql:8.0.36 | 默认 | `${MYSQL_HOST_PORT:-3306}`→3306 | 服务库 `cpw_app`、`cpw_rw` 账号；同时承载 Hive metastore 库 `cpw_meta` |
| `broker` | apache/kafka:4.1.0 | `realtime` | 9092 | KRaft 单节点；宿主机 `localhost:9092`，容器内 `broker:19092` |
| `jobmanager` | flink:1.20.5-scala_2.12-java17 | `realtime` | 8081、6123 | Flink 主节点 / Web UI |
| `taskmanager` | flink:1.20.5-scala_2.12-java17 | `realtime` | — | Flink 从节点（2 slots） |
| `hbase` | `evcharging-hbase:2.6.6`（`infra/hbase` 自建：Apache HBase 2.6.6 官方 tarball + Java 11，standalone 内置 ZooKeeper） | `hbase` | 9090、16010 | 可选，本地 HBase 点查（Thrift 9090 供 happybase；16010 为 Master UI） |
| `namenode` | `evcharging-hadoop:3.4.1-java17`（`infra/hadoop` 自建：Hadoop 3.4.1 二进制 + Java 17） | `hadoop` / `hive` | 9870、8020 | HDFS NameNode；Web UI 9870，RPC 8020 |
| `datanode` | 同上 | `hadoop` / `hive` | 9864 | HDFS DataNode（数据卷 `hadoop_datanode`） |
| `resourcemanager` | 同上 | `hadoop` / `hive` | 8088 | YARN ResourceManager / Web UI |
| `nodemanager` | 同上 | `hadoop` / `hive` | — | YARN NodeManager（执行 Tez AM/Task 容器） |
| `hive-metastore` | apache/hive:4.1.0 | `hive` | 9083 | Hive Metastore（MySQL `cpw_meta` 后端） |
| `hive` | apache/hive:4.1.0 | `hive` | `${HIVE_HOST_PORT:-10000}`→10000、10002 | HiveServer2 on Tez 0.10.5 / YARN；warehouse `hdfs://namenode:8020/cpw/warehouse` |
| `spark` | apache/spark:3.5.0 | `spark`（一次性 `run --rm`） | — | PySpark 读 HDFS ORC（`infra/spark/sync_hive_to_mysql.py`）经 JDBC 覆盖写 MySQL `cpw_app.ads_*` |

Flink 容器挂载：
- `./infra/flink/window.sql -> /opt/flink/sql/window.sql:ro`
- `./infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar -> /opt/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar:ro`
- `jobmanager` 等 `broker` 健康后再启动；`taskmanager` 等 `jobmanager`。

## 2. 启动 / 停止命令

```powershell
# 启动：只起 MySQL
docker compose up -d mysql

# 启动：MySQL + Kafka + Flink（推荐开发栈）
docker compose --profile realtime up -d

# 启动：再加可选 HBase
docker compose --profile realtime --profile hbase up -d

# 状态 / 日志
docker compose --profile realtime ps
docker compose logs -f broker
docker compose logs -f jobmanager
docker compose logs -f taskmanager
docker compose logs -f mysql
```

大数据离线链路（Hadoop/Hive on Tez/HBase 2.6.6/Spark，详见 3.3、3.4）：

```powershell
# 首次：构建自建镜像（Hadoop 3.4.1 + Java 17；HBase 2.6.6 需先准备 tarball，见 3.3）
docker compose --profile hadoop build
docker compose --profile hbase build

# 启动 HBase 2.6.6（约 20-30s healthy；自动建 cpw 命名空间并开 Thrift 9090）
docker compose --profile hbase up -d hbase

# 启动 Hadoop 四件套 + Hive Metastore + HiveServer2（约 1 分钟；首次自动建 cpw_meta）
docker compose --profile hive up -d

# 验证
docker compose ps
Invoke-RestMethod http://localhost:8088/ws/v1/cluster/info | ConvertTo-Json -Depth 3   # YARN state=RUNNING
Invoke-WebRequest http://localhost:9870 -UseBasicParsing | Select-Object -Expand StatusCode  # 200

# 仅离线数仓验证时建议先释放内存：不启动 realtime profile，或先停掉 Kafka/Flink
# docker compose --profile realtime stop
```


停止与清理：

```powershell
# 只停止（保留容器与数据，下次 start 秒起）
docker compose --profile realtime --profile hbase stop
docker compose --profile realtime --profile hbase start

# 删除容器（保留 mysql_data 数据卷）
docker compose --profile realtime --profile hbase down

# 删除容器 + MySQL 数据卷（彻底重置，慎用）
docker compose --profile realtime --profile hbase down -v
```

## 3. 验证基础服务

```powershell
# 校验 compose 配置
docker compose --profile all config -q

# MySQL
docker compose exec mysql mysql -uroot -pchange_me_dev -e "SHOW DATABASES; SELECT VERSION();"

# Kafka：创建/对齐 7 个 topic（参考分区：cpw-vehicle/cpw-power/cpw-window-agg=6，cpw-alert=3，其余=1）
# docker compose --profile realtime up -d 会自动跑 kafka-init；也可手动同步执行（幂等，只增不减）
docker compose --profile realtime run --rm -T --no-deps kafka-init
docker compose exec -T broker /opt/kafka/bin/kafka-topics.sh --bootstrap-server broker:19092 --list
docker compose exec -T broker /opt/kafka/bin/kafka-topics.sh --bootstrap-server broker:19092 --describe | Select-String -Pattern '^Topic:'

# Flink：Web/REST + Connector JAR + SQL 文件
Invoke-RestMethod http://localhost:8081/overview
docker compose exec -T jobmanager sh -c "ls /opt/flink/lib | grep -E 'kafka|flink-dist'"
docker compose exec -T jobmanager ls /opt/flink/sql

# 提交窗口聚合作业（Kafka source/sink + 车辆/网侧两个分侧窗口聚合）
# 注意：Flink SQL Client 语法必须是 "BEGIN STATEMENT SET; ... END;"（window.sql 已修正）
docker compose exec -T jobmanager /opt/flink/bin/sql-client.sh -f /opt/flink/sql/window.sql
Invoke-RestMethod http://localhost:8081/jobs/overview | ConvertTo-Json -Depth 5
```

实测参考（本机）：
- `window.sql` 提交后作业状态 `RUNNING`，名称含 `cpw_window_agg_sink_1` / `_2`；
- 发送 slot 69 后 `cpw-window-agg` offset = **9,076**（网侧 4,108 + 车侧 4,968），slot 70 窗口需再发 slot 71 才会关窗；
- `cpw-window-agg` 中 `window_start/window_end` 以 UTC ISO 字符串输出（如 `2026-09-07 09:00:00Z` = 北京时间 17:00），后续消费写 MySQL 时需转换为 `Asia/Shanghai`。

> 系统环境变量优先级提示：Docker Compose 与 Pydantic 均优先读取系统环境变量而不是 `.env`。若本机存在系统级 `MYSQL_PASSWORD`（本机实测存在），`cpw_rw` 的密码会以系统变量为准；要使用 `.env` 中的密码，请先在当前终端清掉同名系统变量再启动 compose/uvicorn。

## 3.1 离线 ETL 与账户初始化（B）

```powershell
# 1) 初始化服务库：01-15 表 DDL + 规则种子 + cpw_ro 只读账号
.\.venv\Scripts\python.exe infra\etl\bootstrap_db.py

# 2) 本地 ETL：演示日 2026-09-07（约 45~60 秒）
.\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates 20260907

# 3) 7 天全量（约 5~6 分钟；按天幂等覆盖，可随时重跑）
.\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates all
```

产出表：`dim_*`、`dws_panel`（5,000×96×7=3,360,000 行）、`ads_kpi`、`ads_district_supply`、`ads_street_daily`、`ads_grid_heatmap`（28,110×7 快照）、`ads_grid_gap`、`ads_pile_structure`、`ads_quality`。

## 3.2 实时消费者（Flink 输出 → MySQL）

```powershell
# topics（含 cpw-heartbeat=1 分区）由 compose 的 kafka-init 创建/对齐；可随时重跑：
docker compose --profile realtime run --rm -T --no-deps kafka-init

# 启动消费者（常驻守护进程，Ctrl+C 停止；默认订阅 cpw-window-agg / cpw-window-partial / cpw-heartbeat / cpw-pile）
# 新消费组做现场实时演示时加 --offset-reset latest，跳过历史积压消息（默认 earliest 用于完整回放）
# 消费者在 final 窗口重算后把告警事件发布到 cpw-alert（--alert-topic；--no-alert-produce 可关闭）
# API 的 POST /realtime/alerts/{id}/ack 与 PUT /realtime/rules/{rule_id} 也会发布 acknowledged / rule_updated
# 及重算产生的告警变化到 cpw-alert（失败只记日志，不影响 MySQL 与 HTTP 200；REALTIME_ALERT_PUBLISH_ENABLED=false 可关闭 API 发布）
.\.venv\Scripts\python.exe infra\realtime\consume_window_agg.py --bootstrap 127.0.0.1:9092 --group-id cpw-live --offset-reset latest

# 一键启动完整实时链路（推荐现场演示）：Kafka/Flink 容器 + window.sql + 消费者 + 真实节拍回放
.\start.ps1 -WithRealtime

# 测试 / 一次性回放：消费到无新消息后自动退出（避免 shell 一直挂着）
.\.venv\Scripts\python.exe infra\realtime\consume_window_agg.py --bootstrap 127.0.0.1:9092 --group-id cpw-window-agg-test --idle-exit 5

# 临时不消费 provisional 部分聚合 / 桩侧（可选）
.\.venv\Scripts\python.exe infra\realtime\consume_window_agg.py --bootstrap 127.0.0.1:9092 --no-partial --no-pile

# Flink window.sql 现在包含两组输出：
#   1) TUMBLE 15min -> cpw-window-agg（final，告警/对账只用它 -> rt_grid_15min）
#   2) CUMULATE 30s step / 15min size，过滤 window_end < window_start+15min
#      -> cpw-window-partial（provisional，-> rt_grid_15min_partial）
# API 行为：不传 date/slot 的实时概览/热力跟随最新窗口；窗口未关时返回 phase=provisional、
# metrics quality=partial、comparison.difference=null、comparison_note="窗口未结束"；
# 同窗口 final 到达后自动切回 phase=final，并清理该窗口 provisional 表；timeseries/alerts 只用 final。

# 生成器发送 slot 69-70（同时每 2s 发 cpw-heartbeat 心跳；默认结束时向 cpw-vehicle/cpw-power 所有分区发控制哨兵关闭最后窗口）
.\.venv\Scripts\python.exe realtime\gen_10s_stream.py --dt 20260907 --slots 69-70 --only vehicle,power --rate 20000 --bootstrap 127.0.0.1:9092
# Flink checkpoint：compose 已配 10s 一次 checkpoint（hashmap + file:///opt/flink/checkpoints，挂载到 ./tmp/flink-checkpoints）；
# 作业提交后可用 docker compose exec -T jobmanager /opt/flink/bin/flink list 查看作业，重启容器后需重新提交 window.sql。
# 回放可选参数：--no-sentinel 不发哨兵；--sentinel-grace-ms 31000（默认，哨兵 event_ts=最后窗口结束+31s）
# 分区：cpw-vehicle/cpw-power/cpw-window-agg=6 分区、cpw-alert=3 分区、cpw-pile/cpw-window-partial/cpw-heartbeat=1 分区；
# window.sql 的 Kafka source 每 30s 发现新分区（运行中的 connector 3.3 对新发现分区按 earliest 读取，在线扩容不丢消息）；
# 注意：已有消费组在 topic 扩分区后新增分区没有已提交 offset，新现场组 --offset-reset latest 会从末尾开始；
# 给运行中的 topic 在线扩分区时先停消费者再启动（本次实测：停旧消费者→扩分区→启新消费者，新分区从 0 消费）。

# 保持页面“流处理正常”不显示断流：生成器需持续发送（--realtime 按真实节拍，每 15 分钟一个窗口）
# 页面“断流”= rt_stream_state 超过 8 秒没有新的真实心跳/窗口落库；停止消费者或生成器后 8 秒会如实标 stale。
.\.venv\Scripts\python.exe realtime\gen_10s_stream.py --slots 71-96 --only vehicle,power,pile --realtime --bootstrap 127.0.0.1:9092

# 仅补某窗口的在线桩数：桩侧每个 15 分钟窗口发 1 个节拍即可（pile_total 在窗口内不变）
.\.venv\Scripts\python.exe realtime\gen_10s_stream.py --slots 70 --only pile --limit-ticks 1 --rate 50000 --bootstrap 127.0.0.1:9092
```

## 3.3 可选 HBase 本地点查链路（B，HBase 2.6.6）

> 镜像由 `infra/hbase/Dockerfile` 自建：Apache HBase 2.6.6 官方二进制 tarball + Java 11（`eclipse-temurin:11-jre`），standalone 模式内置 ZooKeeper，入口脚本自动确保 `cpw` 命名空间并启动 Thrift 9090 供 happybase 使用。Docker Hub 无 Apache 官方 2.6.6 镜像，社区 `harisekhon/hbase` 只有 2.1.x；本仓库已从早期 2.1.3 替换为真正的 2.6.6（早期记录保留在 ADR-09/ADR-13）。

```powershell
# 0) 准备 HBase 2.6.6 官方 tarball（约 342MB，被 .gitignore 忽略，新环境需下载一次；已存在可跳过）
New-Item -ItemType Directory -Force -Path infra/hbase | Out-Null
curl.exe --ssl-no-revoke -L -o infra/hbase/hbase-2.6.6-bin.tar.gz `
  "https://archive.apache.org/dist/hbase/2.6.6/hbase-2.6.6-bin.tar.gz"

# 1) 构建并启动（首次 build 约 1-2 分钟；等待 healthy）
docker compose --profile hbase up -d --build hbase
docker compose ps hbase
docker compose logs --tail 30 hbase
# 期望日志包含: [hbase] starting standalone HBase 2.6.6 ... / master UI is up / starting Thrift server on 0.0.0.0:9090

# 2) Python 客户端（可选依赖）
.\.venv\Scripts\python.exe -m pip install happybase thrift

# 3) 灌入 HBase 服务表（约 2 分钟，幂等）：street_daily 1,582 / street_15min 151,872 / grid_latest 28,110 /
#    city_15min 672 / city_daily 7 / district_15min 10,752 / district_daily 112
.\.venv\Scripts\python.exe infra\etl\load_hbase.py

# 4) 开启 HBase 模式（.env 中 HBASE_ENABLED=true），重启 uvicorn 后：
#    /api/v1/health 中 hbase connected=true
#    ports.grid_get / street_scan 走 hbase.cpw:grid_latest / hbase.cpw:street_15min（异常自动降级 MySQL）
```

> 未开启 `HBASE_ENABLED` 或 HBase 不可用时，`LocalDataSourcePorts` 自动回退 MySQL 并在 `source` 中如实写 `mysql.*`。
> 端口：Thrift `localhost:9090`、Master UI `http://localhost:16010`；数据在命名卷 `hbase_data`（`/data/hbase`、`/data/zookeeper`）。

## 3.4 全链路离线数仓（Hadoop 3.4.1 + Hive 4.1.0 on Tez 0.10.5/YARN + Spark 3.5.0 JDBC）

目标分层（全部真实运行在 Docker 集群，不用 replay/mock）：

```text
HDFS /cpw/ods (CSV 外部表) + /cpw/dim
  └─ 03_ods_hdfs.sql   ODS/DIM 外部表 + 7 天分区 + cpw_dim.dim_slot(96 slot)
  └─ 04_dwd.sql        DWD 4 张（ORC+ZSTD、dt 分区、grid_id 16 桶）:
                       dwd_power_15min / dwd_vehicle_15min / dwd_pile_long / tri_aligned
  └─ 05_dws.sql        DWS dws_panel（5,000 有桩网格 × 96 slot × 7 天 = 3,360,000 行；ORC+ZSTD、16 桶）
  └─ 06_ads.sql        ADS 7 张（ads_kpi / district_supply / street_daily / grid_heatmap /
                       grid_gap / pile_structure / quality）+ 4 张 staging
  └─ 07_cpw_app_views.sql   cpw_app 逻辑视图（dim_* / dws_panel / ads_*；Hive 侧用 data_date + dt）
  └─ infra/spark/sync_hive_to_mysql.py   Spark 3.5.0 读 HDFS ORC → JDBC staging + 单事务按日期幂等替换 MySQL cpw_app.ads_*
```

### 3.4.1 一次性准备（镜像、JDBC 驱动、Tez、HDFS 上传）

```powershell
# 1) 自建 Hadoop 3.4.1 + Java 17 镜像。原因：官方 apache/hadoop:3.4.1 仅 Java 8，而 Hive 4.1 的 hive-exec
#    为 Java 17 字节码且会向 Tez 容器注入 --add-opens；infra/hadoop/Dockerfile 复制官方 /opt/hadoop 到 temurin:17-jre。
docker compose --profile hadoop build

# 2) MySQL JDBC 驱动（2.4MB，被 .gitignore 忽略）：Hive metastore 与 Spark 各一份
New-Item -ItemType Directory -Force -Path infra/hive/lib, infra/spark/jars | Out-Null
curl.exe --ssl-no-revoke -L -o infra/hive/lib/mysql-connector-j-8.4.0.jar `
  "https://repo1.maven.org/maven2/com/mysql/mysql-connector-j/8.4.0/mysql-connector-j-8.4.0.jar"
Copy-Item infra/hive/lib/mysql-connector-j-8.4.0.jar infra/spark/jars/mysql-connector-j-8.4.0.jar

# 3) Tez 0.10.5（Hive 镜像自带 tez-api 0.10.5，但缺 tez-dag/runtime，需要从 Apache 二进制包上传到 HDFS）
#    下载 https://archive.apache.org/dist/tez/0.10.5/apache-tez-0.10.5-bin.tar.gz 并解压，例如：
#    $TEZ_DIR = "$env:TEMP\tez-0.10.5"（目录内应有 tez-dag-0.10.5.jar、lib/ 等）
```

HDFS 初始化（上传 `01-数据` 约 3.4GB + DIM + Tez jar；脚本幂等可重跑）：

```powershell
# 确保 hadoop 服务已启动
docker compose --profile hadoop up -d --build

# 在 evcharging_default 网络用临时 hadoop 容器执行上传（PowerShell 下变量按实际路径替换）
$TEZ_DIR = "$env:TEMP\tez-0.10.5"
docker run --rm --network evcharging_default --user 0:0 --entrypoint bash `
  -v "${PWD}/infra/hadoop/conf:/conf:ro" -v "${PWD}/01-数据:/data:ro" -v "${TEZ_DIR}:/tez:ro" `
  -v "${PWD}/infra/scripts:/scripts:ro" evcharging-hadoop:3.4.1-java17 /scripts/hdfs_upload.sh
# 结束后 HDFS 应有 /cpw/dim、/cpw/ods/{power,pile,vehicle}/dt=2026090x、/cpw/tez/tez-0.10.5/（含 lib）
```

> 注意：`sql/warehouse/03_ods_hdfs.sql` 的 `ods_vehicle_15min` 7 天分区 LOCATION 均为扁平 `/cpw/ods/vehicle/dt=YYYYMMDD`；`hdfs_upload.sh` 兼容原始数据 `20260903~20260907` 的 `dt=dt=` 双层目录并统一上传为扁平文件。若曾用旧脚本上传，请重跑脚本或 `ALTER TABLE ... PARTITION (...) SET LOCATION ...`。

### 3.4.2 启动与执行（HiveServer2 端口 10010）

```powershell
# 0) 启动 Hadoop + Hive Metastore + HiveServer2（本机 10000 被 Sangfor 占用，.env 设 HIVE_HOST_PORT=10010）
docker compose --profile hive up -d
docker compose ps    # 等 namenode/datanode/resourcemanager/hive-metastore/hive 均 healthy（首次约 1 分钟）

# 1) ODS/DIM 外部表 + dim_slot + 7 天分区
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 03_ods_hdfs.sql

# 2) DWD（4 张表一次执行；本机 7 天全量耗时参考：vehicle 575–611s, pile_long 191s, tri_aligned 149–317s）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 04_dwd.sql

# 3) DWS dws_panel（约 3.5 分钟；dwd_vehicle/dwd_pile 已就绪后执行）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 05_dws.sql

# 4) ADS 7 张表 + staging（约 7–8 分钟，实测 463s）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 06_ads.sql

# 5) cpw_app 逻辑视图（视图暴露 `data_date`、`dt` 以及反引号 `date` 别名，兼容 MySQL 方言 WHERE `date`=...）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 07_cpw_app_views.sql

# 6) Spark 3.5.0 JDBC 幂等回写 MySQL（独立运行约 35–37 秒，setup -WithHive 并行实时栈时实测约 69 秒；写 staging → 单事务按日期替换 → 逐日行数复核）
#    setup.bat -WithHive 会在 Hive 校验/构建通过后自动执行本步骤，以下为等价手动命令。
docker compose --profile spark run --rm --no-deps spark /opt/spark/bin/spark-submit `
  --master local[2] --driver-memory 1g `
  --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar `
  /spark-sync/sync_hive_to_mysql.py
# 实测日志（2026-12-30，两次全量复跑）: ads_kpi 7 / district_supply 112 / street_daily 1582 /
#   grid_heatmap 196770 / grid_gap 196770 / pile_structure 28 / quality 112；
#   DONE tables=7 total_elapsed≈35–37s；两次复跑 7 表 CHECKSUM 完全一致，无 staging 残留
```

### 3.4.3 查询验证与实测口径（2026-12-26）

```powershell
# Hive 侧行数
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --query "SELECT dt, COUNT(*) FROM cpw_app.dws_panel GROUP BY dt ORDER BY dt"
# 期望 7 天各 480000，合计 3,360,000

# 09-07 KPI（Hive 视图）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --query "SELECT data_date, energy_kwh, peak_load_kw, peak_slot, load_ratio, capacity_kw, pile_count, outage_missing_rate_all, outage_missing_rate_piled, outage_missing_rate_all_observed FROM cpw_app.ads_kpi WHERE dt='20260907'"
# 期望: 2026-09-07 | 2465487.45 | 204550.6 | 72 | 0.014315298543340266 | 7176144.0 | 56708 | 0.0311840389 | 0.1753166667 | 0.1686173367

# Hive 视图供 C 的 sql_query 工具（engine=hive）使用
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --query "SELECT * FROM cpw_app.ads_kpi ORDER BY dt"
# MySQL 侧（Spark 回写结果）
docker compose exec mysql mysql -uroot -pchange_me_dev -e "SELECT date, energy_kwh, peak_slot, load_ratio FROM cpw_app.ads_kpi ORDER BY date; SELECT COUNT(*) FROM cpw_app.dws_panel;"
```

实测口径（Hive 7 天全量 → Spark 回写 MySQL）：
- **DWD**（`04_dwd.sql`）：`dwd_power_15min` 18,555,489 行（7 天）；`dwd_vehicle_15min` 36,122,792 行（7 天，按正确 `slot` 分布）；`dwd_pile_long` 39,180,300 行（12 × 3,265,025 个 grid×slot）；`tri_aligned` 3,265,025 行（09-07 `aligned_count`=451,542）。
- **DWS**：`dws_panel` 7 天各 480,000 行，合计 **3,360,000 行**（ORC + ZSTD、`dt` 分区、`grid_id` 16 桶）。
- **ADS**（7 张，合计 **395,381 行**）：`ads_kpi` 7（每天 1 行）｜`ads_district_supply` 112（16×7）｜`ads_street_daily` 1,582（226×7）｜`ads_grid_heatmap` 196,770（28,110×7）｜`ads_grid_gap` 196,770（28,110×7）｜`ads_pile_structure` 28（4×7）｜`ads_quality` 112（16 指标×7 天）。
- **09-07 KPI（Hive → Spark → MySQL 与本地 Python ETL 一致）**：`energy_kwh=2,465,487.45`、`peak_load_kw=204,550.6`、`peak_slot=72`、`load_ratio=0.0143152985433403`（日均口径）、`avg_charge_load_kw=102,728.64375`、`capacity_kw=7,176,144`、`normal_capacity_kw=6,972,965`、`pile_count=56,708`、`normal_pile_count=54,987`、`grid_count=28,110`、`grid_with_pile_count=5,000`、`district_count=16`、`street_count=226`；峰值负载率 `peak_load_kw / capacity_kw = 0.028504`（2.8504%）；`outage_missing_rate_all = 10,519 / 337,320 = 0.0311840389`、`outage_missing_rate_piled = 10,519 / 60,000 = 0.1753166667`、`outage_missing_rate_all_observed = 56,878 / 337,320 = 0.1686173367`。
- **09-07 质量审计（`ads_quality`，16 指标/天）**：`aligned_count=451,542`、`median_diff_kw=0`、`over_1kw_count=0`、`negative_power_rows=23`、`negative_pile_rows=43`、`pile_balance_error_rows=0/458,400`、`vehicle_duplicate_rows=2,079/5,207,190`、`invalid_vehicle_grid_rows=2,082/5,207,190`、`outage_slot_start=69`、`outage_slot_end=80`（后两者仅 09-07 有值）。
- **Spark JDBC 回写（2026-12-30 幂等升级）**：`sync_hive_to_mysql.py` 不再整表 `overwrite/truncate`，而是 Spark 读 HDFS ORC 后通过 JDBC 写入 `CREATE TABLE ... LIKE` 的 staging 表，再在单个 MySQL 事务里按 staging 中出现的 `date` 执行 `DELETE` + `INSERT`，并逐日核对目标行数后提交；失败回滚并清理 staging。覆盖 7 张表（`ads_kpi 7 / ads_district_supply 112 / ads_street_daily 1,582 / ads_grid_heatmap 196,770 / ads_grid_gap 196,770 / ads_pile_structure 28 / ads_quality 112`，合计 395,381 行），独立手动运行全量实测约 **35–37 秒**；通过 `setup.ps1 -WithHive` 自动触发（Kafka/Flink 同时运行）实测约 **69 秒**，退出码 0，随后通过 MySQL 7 天 ADS 完整性复核。两次连续全量同步后 7 表 `CHECKSUM TABLE` 完全一致；在 `ads_kpi` 临时放入 `2026-09-08` 行后只同步 `ads_kpi`，该非 Hive 日期保持不变（清理后校验和恢复），验证了按日期幂等。`setup.bat -WithHive` 现会在 Hive 校验/构建后自动执行该步骤并复核 MySQL 7 天 ADS 完整性，Python ETL 保留为 MySQL-only 默认模式、兜底与对账基线。
- **与本地 Python ETL 逐 cell 对比**：先用 `CREATE TABLE cpw_app_pyref.ads_* AS SELECT * FROM cpw_app.ads_*` 保留 Python 基线，Spark 回写后对比 7 张表：行数/主键集合完全一致，**全部数值列 cell_diffs=0**（相对容差 1e-6；`ads_grid_gap` 最大绝对差 4.0e-13、`ads_grid_heatmap.load_ratio` 最大绝对差 4.4e-16，仅为浮点表示误差）。`ads_grid_gap` 改用精确分位数前曾有 34,663 个 cell 超出 1e-4 容差（见下）。
- **耗时参考（本机 7.5GB Docker VM，7 天全量）**：`dwd_vehicle_15min` 575–611s、`dwd_pile_long` 191s、`tri_aligned` 149–317s、`dws_panel` 203–296s、ADS 全量约 7–8 分钟（463s）、`ads_grid_gap` 单表精确分位数重跑 84s、Spark 全量 22–25s。离线全量执行前建议停 Kafka/Flink 释放内存。
- **自动化测试（最终 MySQL 数据）**：`python -m unittest discover -s tests -v` 9/9 通过；`python -m unittest discover -s backend/tests -v` 86/86 通过（共 95）（含 `test_hive_integration.py` 通过 `LocalDataSourcePorts.select('hive', ...)` 真实查询 `cpw_app.ads_kpi`、`dim_grid` 与 `/api/v1/health` Hive connected=true）。

环境备注 / 已知差异：
- **Hive 4.1 TIMESTAMP 解析**：`CAST('2026-09-07 12:30' AS TIMESTAMP)` 会丢弃时间部分变成 `00:00`，`dwd_vehicle_15min.slot` 改为 `substr` 解析小时/分钟（`CAST(substr(...))`）；不要用 `HOUR(CAST(... AS TIMESTAMP))` 计算 slot。
- **Tez counters 上限**：默认 `tez.counters.max=120` 对多 join DAG 报 `Too many counters`；`infra/hive/conf-cluster/tez-site.xml` 置 `tez.counters.max=2000`、`tez.counters.max.groups=500`（改后需 `docker compose restart hive`）。
- **无 FROM 子查询**：Tez 上 `SELECT explode(array(...))` 之类无 FROM 查询会因本地 `dummy_path` 失败；96 slot 用实体表 `cpw_dim.dim_slot`（由 03 ODS SQL 从 `ods_power_15min` 首日 `SELECT DISTINCT slot` 生成）。
- **Hive 保留字**：Hive 视图提供 `data_date`（`YYYY-MM-DD`）、分区列 `dt`（`YYYYMMDD`）与反引号 `` `date` `` 别名（Hive 4.1 允许反引号引用保留字，因此 `` WHERE `date`='2026-09-07' `` 可直接执行）；MySQL 表仍为 `date`。Spark 回写时由 `dt` 推导 `date`。
- **Tez/YARN 内存**：`tez-site.xml` 为小容器（AM/Task 512MB，heap 384m，sort buffer 50MB）；本机 Docker VM 约 7.5GB，执行全量离线任务前建议停止 Kafka/Flink（`docker compose --profile realtime stop`），只保留 MySQL + Hadoop/Hive（+ HBase）。
- **Hive Metastore**：`hive-site.xml` 使用外部 MySQL `cpw_meta`、`datanucleus.schema.autoCreateAll=false`、`datanucleus.schema.validateTables=false` 等避免运行期 DDL 元数据锁；若 metastore 首次启动建表失败，可清空 `cpw_meta` 后重启 `hive-metastore`。
- **口径差异**：
- 开发中定位并修复的 4 处口径偏差（最终 SQL 均已修正，最终 7 张 ADS 与 Python 基线 0 diff）：
  1. **Hive 4.1 TIMESTAMP 解析**：`CAST('2026-09-07 12:30' AS TIMESTAMP)` 丢弃时间部分变成 `00:00`，导致 `dwd_vehicle_15min.slot` 全落到 slot 1；`ads_grid_heatmap.avg_veh_count/avg_charging_veh_count` 与 `ads_grid_gap.demand_score` 随之失真。改为 `substr(start_time_15min, 12, 2)` / `substr(..., 15, 2)` 从定长字符串取小时/分钟。
  2. **outage all_observed 口径**：`stg_outage` 初版 INNER JOIN `dim_grid_pile_profile`（该表只覆盖有桩网格），把无桩网格的观测行全部丢掉，`outage_missing_rate_all_observed` 分子变成 287,839/337,320（0.8533）；改 LEFT JOIN 后为 56,878/337,320（0.1686），与 Python 一致。
  3. **`ads_quality` 指标字段**：`negative_power_rows` / `negative_pile_rows` 按 Python 口径 numerator、denominator 应为 NULL，仅 `metric_value` 记录行数；初版把计数同时写入 numerator，已修正。
  4. **分位数精度**：`ads_grid_gap` 用 `percentile_approx` 与 pandas `Series.quantile` 线性插值有可见差异（34,663 个 cell 超出 1e-4 容差，`gap_score` 最大相对差约 3%）；改为 Hive 窗口函数 `ROW_NUMBER + (n-1)*p` 线性插值精确分位数后 0 diff。
- 环境/版本如实记录：Hadoop 3.4.1 官方镜像仅 Java 8，本项目自建 `evcharging-hadoop:3.4.1-java17`（temurin:17-jre + 官方 `/opt/hadoop`）；Hive 4.1.0（非 3.x）+ Tez 0.10.5 on YARN；Spark 3.5.0；HBase 2.6.6 由 Apache 官方 tarball 自建（`evcharging-hbase:2.6.6`）；Hive 中 `date` 为保留字，`cpw_app` 视图同时提供 `data_date`、`dt` 与反引号 `` `date` `` 别名（例如 `` WHERE `date`='2026-09-07' `` 可直接在 Hive 执行，兼容 C 的 MySQL 方言 SQL）。
- 未改变任何 HTTP API 契约与 01–15 表结构；本地 Python ETL 与 `cpw_app` 表仍保留为口径基线/MySQL-only 兜底，启用 Hive/Spark 时 Spark JDBC 回写为 7 张 `ads_*` 的正式路径（只替换本次 Hive 快照包含的日期；`dws_panel` 的 MySQL 表仍由 Python ETL 写入；Hive `dws_panel` 已在 HDFS 落地 3,360,000 行供 `sql_query` 的 Hive 引擎与 Spark 读取）。

### 3.4.4 Hive 查询性能优化（2026-12-30）

**优化前定位**：HiveServer2 日志显示 `read_hive()` 每次新建 PyHive 连接，查询结束即关闭；连接关闭时非默认 Tez Session 被销毁（`Closing tez session if not default ... current sessions:0`），下一条查询重新 `Opening new Tez Session` 并申请 YARN 容器。`dws_panel` 7 天 ORC 压缩后仅约 30MB/单日约 4.3MB，15 秒级耗时的主因是会话/Tez AM 与任务容器反复启动，而不是扫描计算本身。

**已落地优化**：

- **后端 Hive 会话池**（`backend/app/agents/hive/warehouse.py`、`mysql_ro.py`）：每个 `AgentPorts` 持有一个 `HiveSessionPool`，复用同一 PyHive 连接/HiveServer2 Session/Tez Session；查询成功归还、超时/取消/异常丢弃并重建；复用连接遇到 HS2 会话失效等传输错误自动换新连接重试一次；`hive.query.timeout.seconds` 固定为会话最大配置值，实际剩余预算由客户端轮询 + socket 超时 + `cursor.cancel()` 控制；FastAPI 退出时 `close_all_hive_pools()` 关闭空闲连接。
  - 新配置（`.env`，可选）：`HIVE_SESSION_POOL_SIZE=1`（默认 1，0 禁用复用，最大 4）、`HIVE_SESSION_IDLE_SEC=600`（默认 10 分钟）。
- **默认 Tez Session 预热**（`infra/hive/conf-cluster/hive-site.xml`）：`hive.server2.tez.initialize.default.sessions=true` + 显式 `hive.server2.tez.default.queues=default` + `hive.server2.tez.sessions.per.default.queue=1`；HiveServer2 启动时即拉起默认 Tez Session，首条查询不再等待 AM 启动。
- **ORC 向量化执行**：`hive.vectorized.execution.enabled=true`、`hive.vectorized.execution.reduce.enabled=true`（`dws_panel` 与 ADS 均为 ORC）。
- **分区裁剪确认**：`cpw_app` 视图的 `date` 是 `dt` 的计算别名；`EXPLAIN FORMATTED` 显示单日过滤条件（`date='2026-09-01'`）的 HiveTableScan 统计为 480,000 行（仅 1 个分区），说明 Hive 已能裁剪 `dt`，无需改写 SQL 加入 `dt` 条件。
- 修改 `hive-site.xml` 后需 `docker compose restart hive` 生效；HiveServer2 重启日志应出现 `Created new tez session for queue: default` / `Opening new Tez Session`，随后多次查询的 TezSession 名保持同一个。

**优化前后实测**（同一套真实 Hive/Tez/MySQL；优化前每次查询新建连接，优化后同一 `AgentPorts` 先热身 1 次再连续 3 轮取中位数）：

| 查询 | 优化前 | 优化后（热身 3 轮） | 结果校验 |
|---|---:|---:|---|
| `dim_grid` 总数 | 10.72s | 4.19–4.84s（中位 4.41s） | 28,110 |
| 9/1 单日 `dws_panel.veh_count` 合计 | 15.17s | 1.15–5.04s（中位 1.42s） | 20,832,904 |
| 9/1–9/7 七天 `dws_panel.veh_count` 合计 | 19.03s | 1.19–7.23s（中位 3.14s） | 139,209,436 |

- 冷启动首条查询（Hive 刚重启、后端刚热身上下文）实测约 8.2s（优化前同量级约 12–15s）；后续稳定窗口为 1–5s 级，YARN 任务容器复用使连续查询进一步降至约 1.2s。
- 端到端编排器实测（规则/降级路径）：`用 hive 查询 2026年9月1日全市车流量的总量` 5.71s；自动偏好 Hive 的多日同期问题 `长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？` 9.28s，结果口径不变。
- 超时恢复实测：以 `timeout_s=0.2` 查询在 0.22s 返回 `Hive 查询执行超时` 并丢弃连接；下一条正常查询自动重建会话并成功返回 28,110（约 5.16s），未复用半取消连接。
- HiveServer2 日志验证：多条查询共用同一 Tez Session/Application（`dag_..._1` … `_6`），不再出现每次查询 `Closing tez session ... isDefault=false`；后端调用 `close_all_hive_pools()` 后连接和 session 才关闭。
- `hive.vectorized.execution.enabled` 与连接池为叠加配置；本机 `dws_panel` 单日数据量较小，主要收益来自会话复用与默认 Tez Session 预热，向量化在更大扫描/聚合查询上保留进一步收益。

## 4. FastAPI 与实时最小验证

```powershell
# 后端（项目根；先建 venv 并 pip install -r backend/requirements.txt）
uvicorn app.main:app --app-dir backend --reload --port 8000
# 健康检查：http://127.0.0.1:8000/api/v1/health

# 生成器 dry-run（20260907 车侧为双层目录，当前生成器已兼容）
python realtime/gen_10s_stream.py --dry-run --dt 20260907 --slots 69 --only vehicle,power

# 发送 slot 69-70 到 Kafka（先 69 后 70，70 推进水位线关闭 69 窗口）
python realtime/gen_10s_stream.py --dt 20260907 --slots 69-70 --only vehicle,power --rate 20000 --bootstrap localhost:9092

# 查看聚合输出 topic 的 offset
docker compose exec -T broker /opt/kafka/bin/kafka-get-offsets.sh --bootstrap-server broker:19092 --topic cpw-window-agg
```

## 5. 常见问题

| 现象 | 处理 |
|---|---|
| `open //./pipe/dockerDesktopLinuxEngine` | 先启动 Docker Desktop，等 `docker info` 正常 |
| `no such service` | 服务名是 `broker` / `jobmanager` / `taskmanager` / `frontend` 不在此 compose |
| Flink SQL 报 `Could not find factory 'kafka'` | 确认 `infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar` 存在并重新 `up -d`；不要挂载整个目录覆盖 `/opt/flink/lib` |
| Kafka 容器内连不上 `localhost:9092` | 容器内用 `broker:19092`；Windows 宿主机生成器用 `localhost:9092` |
| 端口占用（3306/9092/8081/9090/16010） | `netstat -ano | findstr ":9092"` 查占用并释放或改映射 |
| 内存不足 | 不同时开 HBase；Docker Desktop 建议至少 8GB 内存 |
| 修改了 compose | 重新执行 `docker compose --profile realtime up -d`（会自动重建变更容器） |
| Hive 报 `Too many counters: ... max=120` | 确认 `infra/hive/conf-cluster/tez-site.xml` 的 `tez.counters.max=2000` 已挂载，`docker compose restart hive` |
| Hive 报 `Input path does not exist .../dt=2026090x/dt=2026090x` | 车侧分区 LOCATION 指到了双层目录；重跑 `hdfs_upload.sh` 或 `ALTER TABLE cpw_ods.ods_vehicle_15min PARTITION (dt='...') SET LOCATION '/cpw/ods/vehicle/dt=...'` |
| Hive 报 `Invalid function sequence` / Tez `dummy_path` | Hive 4 无 Spark 的 `sequence()`，且 Tez 上避免无 FROM 的 explode 查询；用 `cpw_dim.dim_slot` |
| HBase 启动失败或 `docker compose --profile hbase build` 报找不到 tarball | 下载 `hbase-2.6.6-bin.tar.gz` 到 `infra/hbase/`（被 .gitignore 忽略，不入库） |
| Spark 同步报 `Access denied` / 连接失败 | `MYSQL_PASSWORD` 需与 Docker MySQL 中 `cpw_rw` 实际密码一致（本机系统环境变量会覆盖 .env）；确认 `MYSQL_HOST=mysql`、`MYSQL_PORT=3306` |
| 全量离线任务很慢或容器 OOM | 先停 Kafka/Flink 释放内存；按 04→05→06→07 串行执行，不要并发跑多个 Tez 大查询 |
