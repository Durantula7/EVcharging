# Docker 基础服务运行手册（B / v1.2）

> 所有命令都在项目根目录 `C:\school\electric\EVcharging` 的 PowerShell 执行。
> 前提：Docker Desktop 已启动（`docker info` 有输出）。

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
| `mysql` | mysql:8.0.36 | 默认 | 3306 | 服务库 `cpw_app`、`cpw_rw` 账号 |
| `broker` | apache/kafka:4.1.0 | `realtime` | 9092 | KRaft 单节点；宿主机 `localhost:9092`，容器内 `broker:19092` |
| `jobmanager` | flink:1.20.5-scala_2.12-java17 | `realtime` | 8081、6123 | Flink 主节点 / Web UI |
| `taskmanager` | flink:1.20.5-scala_2.12-java17 | `realtime` | — | Flink 从节点（2 slots） |
| `hbase` | harisekhon/hbase:2.1 | `hbase` | 9090、16010 | 可选，本地演示（集群目标 2.6.6，验收如实说明版本） |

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

# Kafka：建 5 个 topic 并查看（容器内用 broker:19092）
foreach ($topic in 'cpw-vehicle','cpw-power','cpw-pile','cpw-window-agg','cpw-window-partial','cpw-alert','cpw-heartbeat') {
  docker compose exec -T broker /opt/kafka/bin/kafka-topics.sh --bootstrap-server broker:19092 `
    --create --if-not-exists --topic $topic --partitions 1 --replication-factor 1
}
docker compose exec -T broker /opt/kafka/bin/kafka-topics.sh --bootstrap-server broker:19092 --list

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
# 先创建心跳 topic（若未创建）
docker compose exec -T broker /opt/kafka/bin/kafka-topics.sh --bootstrap-server broker:19092 `
  --create --if-not-exists --topic cpw-heartbeat --partitions 1 --replication-factor 1

# 启动消费者（常驻守护进程，Ctrl+C 停止；默认订阅 cpw-window-agg / cpw-window-partial / cpw-heartbeat / cpw-pile）
.\.venv\Scripts\python.exe infra\realtime\consume_window_agg.py --bootstrap 127.0.0.1:9092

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

# 生成器发送 slot 69-70（同时每 2s 发 cpw-heartbeat 心跳）
.\.venv\Scripts\python.exe realtime\gen_10s_stream.py --dt 20260907 --slots 69-70 --only vehicle,power --rate 20000 --bootstrap 127.0.0.1:9092
```

## 3.3 可选 HBase 本地点查链路（B）

```powershell
# 1) 启动本地 HBase（harisekhon/hbase:2.1，Thrift 9090；集群目标 2.6.6，验收如实说明版本）
docker compose --profile hbase up -d hbase

# 2) 安装 Python 客户端（可选依赖）
.\.venv\Scripts\python.exe -m pip install happybase thrift

# 3) 首次创建命名空间 cpw（只需一次）
@'
create_namespace 'cpw'
'@ | docker compose exec -T hbase /hbase-2.1.3/bin/hbase shell -n

# 4) 灌入三张 HBase 表（约 60 秒：street_daily 1,582 / street_15min 151,872 / grid_latest 28,110）
.\.venv\Scripts\python.exe infra\etl\load_hbase.py

# 5) 开启 HBase 模式（.env 中 HBASE_ENABLED=true），重启 uvicorn 后：
#    /api/v1/health 中 hbase connected=true
#    ports.grid_get / street_scan 走 hbase.cpw:grid_latest / hbase.cpw:street_15min（异常自动降级 MySQL）
```

> 未开启 `HBASE_ENABLED` 或 HBase 不可用时，`LocalDataSourcePorts` 自动回退 MySQL 并在 `source` 中如实写 `mysql.*`。

## 3.4 本地 Docker Hive（4.1.0，单节点 Derby + 本地文件系统）

```powershell
# 1) 启动本地 Hive（apache/hive:4.1.0，容器内 10000；宿主端口由 HIVE_HOST_PORT 控制）
#    本机 10000 被其他进程占用，.env 已设 HIVE_HOST_PORT=10010 / HIVE_PORT=10010 / HIVE_DATABASE=cpw_app
docker compose --profile hive up -d hive
docker compose ps hive        # 等 healthy（首次初始化 Derby ~30-45s）

# 2) 客户端依赖（已加入 backend/requirements.txt）
.\.venv\Scripts\python.exe -m pip install pyhive thrift

# 3) 建 ODS/DIM 外部表（挂载 /data -> 01-数据, /dim_tables -> 4 张 DIM CSV）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 01_ods.sql

# 4) 建 Hive ADS（ads_power_slot / ads_kpi）和 cpw_app 逻辑视图（dim_grid/dim_pile_info/dim_station_info/dim_grid_pile_profile/ads_kpi）
#    约 80 秒（扫描 7 天 power ODS 18M 行）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 02_ads.sql

# 5) 验证真实 Hive 查询（Hive 中 date 为保留字，如需按日筛选请用反引号 `date` 或直接 SELECT *）
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --query "SELECT * FROM cpw_app.ads_kpi ORDER BY energy_kwh DESC LIMIT 7"
# 期望包含: ('2026-09-07', 2465487.45, 204550.6, 72, 0.0143153, 7176144.0, 56708)
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --query "SELECT COUNT(*) FROM cpw_ods.ods_power_15min WHERE dt='20260907'"
# 期望: 2606433

# 6) .env 开启 HIVE_ENABLED=true 后重启 FastAPI：
#    - /api/v1/health 中 hive connected=true mode=real
#    - LocalDataSourcePorts.select(engine='hive', sql) 走 PyHive（HiveServer2 NOSASL）
#    - C 的 hive_query 可查询 cpw_app 逻辑视图（dim_grid/ads_kpi 等）或 cpw_ods/cpw_ads 明细
```

说明：
- 镜像默认入口缺少 `find` 导致 `HIVE_CUSTOM_CONF_DIR` 软链失效，compose 改为**单文件覆盖** `/opt/hive/conf/hive-site.xml`（`infra/hive/conf/hive-site.xml`）；`user: "0:0"` 解决命名卷 root 权限导致 Derby 无法建库问题。
- 本地 Hive 仅用于离线验证（Hive 4.1.0，无 HDFS/YARN，Tez/MR local 模式）；DWD/DWS 全量分层仍由本地 Python ETL 落 MySQL；Hive 侧已实测 ODS/DIM 外部表（7 天分区，含车侧双层目录）+ `cpw_ads.ads_kpi` 与 `cpw_app` 视图，口径与 MySQL 一致。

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
