# 上海市车桩网充电服务运行监测系统（P1~P4 · v1.2 框架）

## 首次运行（新 clone 必读）

**只 clone 仓库还不能直接双击 `start.bat`**：原始数据 `01-数据`、`.env`、`.venv`、`frontend/node_modules`、Flink Connector JAR 等大文件/环境文件被 `.gitignore` 隔离，需要先按 [§2.4 首次准备（新环境执行一次）](#首次准备新环境执行一次) 完整执行一次。完成后双击 **`start.bat`** 即可启动默认完整链路（Docker MySQL + Kafka/Flink 实时栈 + 后端 + 前端）。

### 直接查看预测结果

完成 §2.4 首次准备后，可双击根目录的 **一键加载预测.bat** 查看预测页；预测结果包 `artifacts/forecast/` 已随仓库提供，首次启动自动导入 9 月 7 日预测批次（48 万个网格时段，约 480,000 行），后续保留已有批次，无需下载额外压缩包、原始 CSV、历史 ETL 或重新训练。核对整日盲测网格 WAPE 为 41.94%，滚动预测为 42.09%。

> 注意：`一键加载预测.bat` 实际调用 `start.bat -Page forecast`，而 `start.ps1` 默认会启动完整实时链路（依赖 Flink Connector JAR，已包含在 §2.4 首次准备中）。如果只想启动 MySQL + 前后端并打开预测页，请显式使用：

```powershell
.\start.ps1 -NoRealtime -Page forecast
```

已经运行 MySQL 的同学也可直接用 `.\.venv\Scripts\python.exe scripts/forecast/import_bundle.py` 导入预测批次。已有旧版预测且希望切换到随包版本时，追加 `--replace` 会替换 9 月 7 日的预测批次。详情见 [预测部署与回测说明](docs/预测回测.md)。历史查询、实时流和大模型各自仍需相应数据与服务，初始化步骤见 §2.4 与 §2.6。

> **唯一开工与契约总纲**：分工、AI 开工指令、27 个 `/api/v1` HTTP 契约（§10）、后端内部端口（§7）与实测口径基准（§11）全部以根目录 **[`开发与协作指南.md`](开发与协作指南.md)**（v1.2 定稿版）为准。

---

## 一、三人分工与仓库目录（对齐指南 v1.2 §3）

| 角色 | 核心职责 | 专属目录 |
|---|---|---|
| **A · 前端与交互** | 4 独立页（`/history` `/realtime` `/forecast` `/chat`）、共享中心点热力地图、显式 Mock 开关与三分辨率零滚动验收 | `frontend/` |
| **B · 数据工程与实时** | FastAPI 公共基座、`data_sources/ports.py`、18 个公共/历史/实时 API、离线数仓加工与 Kafka/Flink 实时链路 | `backend/app/{main.py,config.py,db.py,cache.py,api/router.py,api/v1/{health,meta,history,realtime}.py,schemas/{common,history,realtime}.py,data_sources/,services/{history,realtime}/}`、`backend/tests/{common,history,realtime}/`、`sql/{warehouse,serving,realtime}/`、`infra/`、`realtime/`、`docker-compose.yml` |
| **C · 智能问数与预测** | 主 Agent + 4 个子 Agent（`hive`/`hbase`/`realtime`/`forecast`）、9 个预测与问数 API、预测三表迁移与基线/误差带评估 | `backend/app/{api/v1/{chat,forecast}.py,schemas/{chat,forecast}.py,agents/{master,hive,hbase,realtime,forecast}/,services/forecast/}`、`backend/tests/{agents,forecast}/`、`sql/forecast/`、`scripts/forecast/` |

```text
d:\EVcharging/
├── 任务书.md                              # 课程项目任务书原文
├── 01-数据/                               # 课程原始 CSV 共享只读目录联接（不随 git 分发，需首次挂载）
├── 开发与协作指南.md                       # v1.2 最终指南（唯一 API 契约 §10 + 内部接口 §7 + 口径 §11）
├── README.md                              # 仓库总览与快速自检/启动说明
├── start.ps1 / start.bat                  # Windows 一键启停脚本（默认 MySQL + Kafka/Flink 实时栈 + 后端 + 前端；HBase/Hive 可选）
├── docker-compose.yml                     # [B] mysql + broker(Kafka 双 listener) + jobmanager/taskmanager(挂 infra/flink) + hbase 2.6.6 + Hadoop 3.4.1(HDFS/YARN) + Hive 4.1/Tez + spark profile
├── .env.example / .gitignore / pytest.ini
├── docs/
│   ├── decisions.md                       # 团队关键技术决策记录
│   ├── runbook.md                         # [B] Docker / ETL / Kafka+Flink / Hive / HBase 运行手册
│   ├── handover.md                        # [B] B 侧交付清单与交接文档
│   └── chat-implementation-plan.md        # [C] 智能问数模块（LangGraph + 语义层 + ECharts）实施方案
├── frontend/                              # [A]
│   ├── index.html / package.json / tsconfig.json / vite.config.ts
│   ├── public/assets/                     # 离线上海 16 区 shanghai.json 落盘位
│   ├── src/
│   │   ├── main.ts / App.vue / vite-env.d.ts
│   │   ├── router/ / api/ / stores/ / mocks/
│   │   ├── pages/{history,realtime,forecast,chat}/
│   │   └── components/{map,charts,layout}/
│   └── tests/
├── backend/
│   ├── pyproject.toml / requirements.txt
│   ├── app/
│   │   ├── main.py / config.py / db.py / cache.py                  # [B]
│   │   ├── api/router.py                                           # [B] 仅挂一次 /api/v1
│   │   ├── api/v1/{health,meta,history,realtime}.py                # [B] 18 个操作
│   │   ├── api/v1/{chat,forecast}.py                               # [C] 9 个操作
│   │   ├── schemas/{common,history,realtime}.py                    # [B]
│   │   ├── schemas/{chat,forecast}.py                              # [C]
│   │   ├── data_sources/{path_resolver,ports,mysql_repo,hbase_repo}.py  # [B]
│   │   ├── services/{history,realtime}/                            # [B]
│   │   ├── services/forecast/                                      # [C]
│   │   └── agents/{graph,semantic,playbooks,hive,master,hbase,realtime,forecast}/ + guard/lexicon/llm/tools/orchestrator/settings  # [C]
│   └── tests/
│       ├── {common,history,realtime}/                              # [B]
│       └── {agents,forecast}/                                      # [C]
├── sql/
│   ├── {warehouse,serving,realtime}/                               # [B]
│   └── forecast/                                                   # [C]
├── scripts/forecast/                                               # [C]
├── infra/
│   ├── etl/ / scripts/ / flink/window.sql                          # [B]
│   ├── hadoop/ (Dockerfile + conf/{core,hdfs,yarn,mapred}-site.xml, hadoop-env.sh, yarn-env.sh)  # [B] Hadoop 3.4.1 on Java 17
│   ├── hive/ (conf-cluster/{hive-site,tez-site}.xml + lib/)         # [B] Hive 4.1 + MySQL cpw_meta + Tez 0.10.5 on YARN
│   ├── hive/ (conf/ 旧单节点配置；旧 01_ods.sql、02_ads.sql 在 sql/warehouse/)  # [B]
│   ├── hbase/ (Dockerfile 2.6.6 + conf/ + entrypoint.sh)            # [B] 自建 Apache HBase 2.6.6 standalone + Thrift 9090
│   └── spark/ (sync_hive_to_mysql.py + jars/)                      # [B] Spark 3.5.0 JDBC 回写 MySQL cpw_app.ads_*
├── realtime/                                                       # [B] gen_10s_stream.py(双层兼容), flink_10s_aggregation.sql, rt_rule_config.csv, simulator.py
└── tests/                                                          # 全仓冒烟测试 (test_framework_smoke.py) 与 e2e/
```

---

## 二、快速自检与启动命令

### 2.0 首次运行需要的容器与数据清单

| 资源 | 首次准备是否必须 | 初始化方式 / 产出 | 对应容器 |
|---|---|---|---|
| 原始 CSV `01-数据` | 必须（MySQL 离线 ETL、Mock 数据） | 从课程数据目录复制或 junction 挂载；4 个 DIM + 7 天 × power/pile/vehicle ODS | 不涉及 |
| MySQL 库表/规则/只读账号 | 必须 | `infra/etl/bootstrap_db.py` 建 `cpw_app` 表、4 条 `rt_rule_config` 种子、`cpw_ro` 只读账号 | `mysql` |
| MySQL 离线 dws/ADS 指标 | 必须 | `infra/etl/build_all_tables.py --dates 20260907`（7 天全量用 `--dates all`） | `mysql` |
| 预测 ADS 批次 | 预测页必须 | `scripts/forecast/import_bundle.py`（`start.ps1` 启动时也会自动导入） | `mysql` |
| Flink Kafka Connector JAR | 默认 `start.bat` 实时链路必须 | 从 Maven 下载 `infra/flink/lib/flink-sql-connector-kafka-3.3.0-1.20.jar` | `jobmanager` / `taskmanager` |
| Kafka/Flink 实时表 `rt_*` | 默认 `start.bat` 实时链路 | 由 `start.ps1` 重置后启动消费者 + 回放生成器自动写入；无需手工灌库 | `broker`、`jobmanager`、`taskmanager`、一次性 `kafka-init` |
| 前端 Mock 演示缓存 `frontend/tmp/demo` | 可选（Mock 模式） | `cd frontend; npm run demo:data`（需要 `01-数据`） | 不涉及 |
| HBase 三张表 | 可选（`HBASE_ENABLED=true` 时） | `HBase` tarball 构建镜像 → `infra/etl/load_hbase.py` | `hbase`（`--profile hbase`） |
| Hive ODS/DWD/DWS/ADS + HDFS | 可选（`HIVE_ENABLED=true` 时） | JDBC 驱动 + Tez → HDFS 上传 → `hive_bootstrap.py` 各 SQL → Spark 回写 MySQL | `hadoop`/`namenode`/`datanode`/`resourcemanager`/`nodemanager`、`hive-metastore`、`hive`、一次性 `spark` |

默认 `start.bat` 实际使用的容器是 `mysql`、`broker`（Kafka）、`jobmanager`、`taskmanager`（Flink）以及一次性任务 `kafka-init`（退出码 0 即正常）；`hbase` 和大数据 profile 不会由默认启动自动拉起。

### 2.1 新拉取仓库挂载原始数据（仅一次）
```powershell
# 将 <仓库根目录>、<原始数据目录> 替换为本机实际路径
cmd /c mklink /J "<仓库根目录>\01-数据" "<原始数据目录>\01-数据"
```

原始数据目录至少应包含：

```text
01-数据/
├── dim/
│   ├── sh_grid_500m.csv
│   ├── pile_info.csv
│   ├── station_info.csv
│   └── grid_pile_profile.csv
└── ods/
    ├── power/dt=20260901..20260907/power_15min.csv
    ├── pile/dt=20260901..20260907/charge_15min.csv
    └── vehicle/dt=20260901..20260907/vehicle_15min.csv   # 兼容 dt=YYYYMMDD/dt=YYYYMMDD 双层目录
```

没有 `01-数据` 时：`build_all_tables.py` 无法生成 MySQL 历史/ADS 数据，`npm run demo:data` 也无法生成前端 Mock 演示数据。

### 2.2 首次运行前的软件前置

- Windows 10/11 + PowerShell（本项目一键脚本为 PowerShell；Linux/macOS 可按 `docs/runbook.md` 手动执行等价命令）；
- Docker Desktop（WSL2 后端）已启动，建议至少 8GB 内存（Hive/Spark 全链路更耗内存）；首次启动会自动拉取 `mysql:8.0.36`、`apache/kafka:4.1.0`、`flink:1.20.5-scala_2.12-java17` 等镜像；
- Python 3.10+（当前验证环境 Python 3.13）、Node.js/npm（`npm ci` 可用）、Git；
- 端口 `3306`（或 `.env` 中自定义的 `3307`）、`8000`、`5173`、`9092`、`8081` 未被占用；若本机 Windows MySQL 占用 3306，按 §2.4 同时修改 `MYSQL_HOST_PORT` 与 `MYSQL_PORT`。

### 2.3 离线框架与契约自检（无需启动 Docker / MySQL）
```powershell
# 1) 全仓 27 个 /api/v1 操作、信封、路径解析器与结构检查
python -m unittest discover -s tests -v

# 2) 验证 §12.2 指定的原始数据路径定位测试
python -m unittest tests.test_framework_smoke.SharedBaseFrameworkTests.test_resolve_all_ods_and_dim_files -v

# 3) 运行后端全量测试（含 C 的智能问数 / 语义层 / 剧本 / 护栏与 B 的历史实时契约）
.\.venv\Scripts\python.exe -m pytest tests backend/tests -q

# 4) 运行前端测试、类型检查与构建
cd frontend; npm test; npm run typecheck; npm run build; cd ..

# 5) 验证 10 秒流生成器（兼容 20260907 车侧双层目录）
python realtime/gen_10s_stream.py --dry-run --dt 20260907 --slots 69 --only vehicle,power

# 6) 验证 Docker Compose 服务名 (broker / jobmanager / taskmanager) 与配置
docker compose --profile realtime config --services
docker compose --profile all config -q
```

### 2.4 本地启动与停止（推荐一键脚本）

#### 首次准备（新环境执行一次）

> 目标：完成本节后，直接双击 `start.bat` 即可启动默认完整链路；不需要再手工补数据库或实时数据。需要 HBase/Hive 时再按 §2.6 追加初始化。
>
> 前提：已按 §2.1 挂载 `01-数据`，Docker Desktop 已启动。

```powershell
# 0) Python 后端虚拟环境与依赖（首次；FastAPI/Agent/ETL/Kafka/Hive/HBase 客户端与 pytest）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt

# 1) 创建并编辑 .env（严禁提交 .env）
Copy-Item .env.example .env
# - 填入自定义数据库密码与模型配置（LLM_ENABLED / DEEPSEEK_API_KEY 等）
# - 首次运行保持 HBASE_ENABLED=false、HIVE_ENABLED=false；未初始化前不要改成 true
# - 若本机 Windows MySQL 已占用 3306 端口，在 .env 同时设置：
#     MYSQL_HOST_PORT=3307
#     MYSQL_PORT=3307
# - MYSQL_ROOT_PASSWORD / MYSQL_PASSWORD / MYSQL_RO_PASSWORD 建议显式设为一致的一组本地密码；
#   首次创建 MySQL 卷后再改密码无效（需对齐账号或清卷重建）

# 2) 安装前端依赖并生成本地演示缓存（demo:data 需要 01-数据；仅真实后端模式也建议执行）
cd frontend
npm ci
npm run demo:data
cd ..

# 3) 下载 Flink 1.20 Kafka Connector JAR
#    默认 start.bat 启动 Kafka/Flink 实时链路必须；*.jar 被 .gitignore 忽略，新环境需下载一次
New-Item -ItemType Directory -Force -Path infra\flink\lib | Out-Null
curl.exe --ssl-no-revoke -L -o infra\flink\lib\flink-sql-connector-kafka-3.3.0-1.20.jar `
  "https://repo1.maven.org/maven2/org/apache/flink/flink-sql-connector-kafka/3.3.0-1.20/flink-sql-connector-kafka-3.3.0-1.20.jar"

# 4) 启动 Docker MySQL，建库/建表/种子规则/只读账号
Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:MYSQL_ROOT_PASSWORD -ErrorAction SilentlyContinue
docker compose up -d mysql
.\.venv\Scripts\python.exe infra\etl\bootstrap_db.py

# 5) 灌入离线数据（dws_panel + ADS 指标）
#    - 仅演示日 2026-09-07：约 45~60 秒，足够默认演示
#    - 需要 7 天完整历史/七日趋势/HBase 全量时执行 --dates all（约 5~6 分钟）
.\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates 20260907
# .\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates all

# 6) 导入随仓库提供的预测快照（约 48 万行；start.ps1 启动时也会自动执行）
.\.venv\Scripts\python.exe scripts\forecast\import_bundle.py
```

**首次准备完成检查**（可选但强烈建议）：

```powershell
.\.venv\Scripts\python.exe scripts\forecast\import_bundle.py --verify-only
.\.venv\Scripts\python.exe infra\etl\bootstrap_db.py          # 可重复执行，确认库表/只读账号
docker compose ps mysql                                          # 应为 healthy
```

完成以上步骤后，**直接双击 `start.bat` 或执行 `.\start.bat`** 即可启动默认完整链路（`start.ps1` 会启动 MySQL + Kafka + Flink，自动导入预测批次，重置/启动实时消费者与 1x 回放生成器，再启动 :8000 后端和 :5173 前端）。首次启动实时页会先显示“等待窗口”，约 2 分钟后出现首个窗口；实时 `rt_*` 表无需手工初始化，由 `start.ps1` 自动重置并写入。

> 如果只想启动 MySQL + 前后端、不启动 Kafka/Flink（适合只调历史/问数/预测）：
> ```powershell
> .\start.bat -NoRealtime
> ```
> `start.bat` 会把参数原样传给 `start.ps1`。使用 `-NoRealtime` 时不需要 Flink Connector JAR，但仍需完成 Step 1~5 的 MySQL 初始化与 ETL。

#### 日常一键启动 / 停止（`start.ps1` / `start.bat`）
项目根目录提供 Windows 一键启停脚本（自动清理易冲突的系统环境变量 `MYSQL_PASSWORD`、校验 Docker 端口映射与健康状态、在新窗口分别拉起前后端并打开浏览器）。
**默认启动完整链路（方案 A）**：Docker `mysql` + `broker`（Kafka）+ `jobmanager`/`taskmanager`（Flink）+ 一次性 `kafka-init`；自动导入预测批次；Flink 作业 + 实时消费者 + 契约真实 1x 回放生成器写入 `rt_*` 表；FastAPI 后端（:8000）+ Vue 前端（:5173）。前后端就绪后先打开浏览器，再重置并启动实时链路（实时页先显示等待窗口，首窗约 2 分钟后自动出现）。

> **前置条件**：已完成 §2.4 首次准备（特别包含 `01-数据`、`.env`、`bootstrap_db.py`、`build_all_tables.py` 与 Flink Connector JAR）。`start.ps1` 只负责启动容器/进程与实时链路重置，不会替你执行 MySQL 建表或离线 ETL；首次运行或空数据卷时直接跑 `start.bat` 会因表不存在/缺少历史数据而失败。

```powershell
# 默认一键启动（完整实时链路）：真实 1x 从 2026-09-07 00:00 回放 slots 1-96（10 秒一批、每 15 分钟 90 节拍，全天约 24 小时）
# 新一轮自动重置：取消旧 Flink 作业/清 checkpoint/删消费组/清 rt_* 表；rt_rule_config 默认保留（-ResetRealtimeRules 恢复种子）
# 默认打开 /realtime?source=backend；也可直接双击 start.bat（等价于不带参数运行本脚本）
.\start.ps1

# 只启动 Docker MySQL + 前后端（不启动 Kafka/Flink/消费者/生成器），适合只调问数/历史/预测或跑测试
.\start.ps1 -NoRealtime

# 快速演示（显式开启压缩回放，演示扩展，不替代契约 1x）：每 15 分钟时段占 10 秒墙钟（×90，全天约 16 分钟），约 1 分钟后出窗口
.\start.ps1 -RealtimeSlotSeconds 10

# 调整压缩节奏 / 回放范围 / 数据侧；真实 1x 示例收窄到晚间时段（-RealtimeSlotSeconds 0 即真实 1x）
.\start.ps1 -RealtimeSlots 1-96 -RealtimeSlotSeconds 15
.\start.ps1 -RealtimeSlots 69-72 -RealtimeSlotSeconds 0 -RealtimeOnly vehicle,power,pile

# 续播（不清空 Flink/消费组/rt_* 表）或显式恢复规则种子默认：
.\start.ps1 -RealtimeSlots 73-96 -ResumeReplay
.\start.ps1 -RealtimeSlotSeconds 10 -ResetRealtimeRules

# 启动并运行智能问数只读探针（校验 18 表与 cpw_ro 只读权限）
.\start.ps1 -CheckDb

# 启动并打开指定页面（支持 chat / history / realtime / forecast；默认 realtime）
.\start.ps1 -Page history

# 跳过 Docker，仅拉起前后端（隐含 -NoRealtime；适合本地演示/Mock 模式；显式加 -WithRealtime 才尝试连接已有 Flink）
.\start.ps1 -SkipDocker

# 不自动打开浏览器
.\start.ps1 -NoBrowser
```

**停止服务**：
```powershell
# 仅停止前后端/实时消费者/回放生成器进程（保留 Docker 容器后台运行）
.\start.ps1 -Stop

# 停止前后端 + 停止 Docker 容器（保留数据卷，下次启动秒起）
.\start.ps1 -Stop -StopDocker
```

#### 手动分步启动（备选）
```powershell
# 终端 1：启动后端（先清掉可能覆盖 .env 的系统变量 MYSQL_PASSWORD）
Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
docker compose up -d mysql
.\.venv\Scripts\uvicorn.exe app.main:app --app-dir backend --reload --port 8000   # http://127.0.0.1:8000/docs & /api/v1/health

# 终端 2：启动前端
cd frontend; npm run dev -- --host 127.0.0.1                                       # http://127.0.0.1:5173/chat

# 可选：单独运行智能问数只读数据库探针
cd backend; ..\.venv\Scripts\python.exe -m app.agents.hive.probe --json ..\tmp\probe.json; cd ..
```

#### 常见启动提示
- **切换真实后端模式**：前端开发模式下顶栏默认可能处于「本地演示（Mock）」，点击顶栏开关切到「后端」即可直连 `127.0.0.1:8000` 与 Docker MySQL 查真数据。
- **端口冲突（3306）**：若本机已安装 Windows `MySQL80`，在 `.env` 同时配置 `MYSQL_HOST_PORT=3307` 与 `MYSQL_PORT=3307`；如容器已按旧端口创建，运行 `docker compose up -d --force-recreate mysql` 重建即可（`start.ps1` 会自动检测并处理）。
- **缺少 Flink Connector JAR（默认 `start.bat` 实时失败）**：确认 `infra\flink\lib\flink-sql-connector-kafka-3.3.0-1.20.jar` 存在；缺失时按 §2.4 首次准备 Step 3 下载，或先用 `.\start.bat -NoRealtime` 只启动 MySQL/前后端。
- **预测结果导入失败 / 历史页无数据**：说明尚未执行 `bootstrap_db.py` 或 `build_all_tables.py`（或 `.env` 指向的 MySQL 端口/密码不对）。先按 §2.4 Step 4~6 完成 MySQL 初始化。
- **密码报错（1045）**：Docker Compose 与 Pydantic 均优先读取 Windows 系统环境变量而非 `.env`。若系统存在同名 `MYSQL_PASSWORD` / `MYSQL_ROOT_PASSWORD`，请在当前终端执行 `Remove-Item Env:MYSQL_PASSWORD, Env:MYSQL_ROOT_PASSWORD -ErrorAction SilentlyContinue` 后再启动（`start.ps1` 已内置清理 `MYSQL_PASSWORD`）。若 MySQL 数据卷曾用旧系统环境变量里的密码初始化，`cpw_rw` 的实际密码可能与 `.env` 不一致：把 `.env` 的 `MYSQL_PASSWORD` 改成库里的实际密码，或用 root 对齐：`docker compose exec mysql mysql -uroot -pchange_me_dev -e "ALTER USER 'cpw_rw'@'%' IDENTIFIED BY '<与 .env 一致的新密码>'; FLUSH PRIVILEGES;"`。
- **彻底重置全部 Docker 数据卷（慎用）**：`docker compose down -v` 会删除本项目所有 Compose 数据卷（MySQL、HBase、Hadoop/Hive 数据都可能丢失），不是只清 MySQL；只有确认不需保留任何数据时才使用，之后重新执行 §2.4 首次准备与 §2.6 可选数据源初始化。
- **HBase / Hive 显示不可用**：默认首次准备不会启动它们；若 `.env` 把 `HBASE_ENABLED` / `HIVE_ENABLED` 设为 `true`，必须先按 §2.6 启动对应容器并灌数，否则 `/api/v1/health` 会 degraded（HBase 查询自动回退 MySQL，并在 source 中如实标注 `mysql.*`）。
- **`npm run demo:data` 失败**：它直接读取 `01-数据`，确认 §2.1 已正确挂载 4 个 DIM + 7 天 ODS CSV；真实后端模式可不依赖该 Mock 缓存。

### 2.5 B 的完整运行手册（Docker / ETL / Kafka+Flink 消费者 / 测试）
详见 **[`docs/runbook.md`](docs/runbook.md)**：包含 MySQL 端口冲突处理、Connector JAR 下载、建 topic、提交 Flink SQL、离线 ETL、实时消费者与停止/重置命令。 B 侧整体实现与交接说明见 **[`docs/handover.md`](docs/handover.md)**（交付清单、架构、数据链路、实测证据、踩坑与后续建议）。

### 2.6 可选大数据离线链路（HBase / Hadoop + Hive on Tez + Spark）

> 默认首次准备与 `start.bat` 只需要 MySQL + Kafka/Flink；HBase 与 Hadoop/Hive/Spark **可选**，默认不启动（`.env.example` 中 `HBASE_ENABLED=false`、`HIVE_ENABLED=false`）。启用前必须先按本节初始化对应数据和容器；它们不会被默认 `start.bat` 自动拉起。详见 **[`docs/runbook.md`](docs/runbook.md)** §3.3 / §3.4 与 **[`docs/decisions.md`](docs/decisions.md)** ADR-12 / ADR-13。

#### 2.6.1 HBase 2.6.6（点查链路，可选）

`infra/hbase` 从 Apache 官方 tarball 自建镜像 `evcharging-hbase:2.6.6`；tarball 被 `.gitignore` 忽略，新环境需下载一次：

```powershell
# 0) 下载 HBase 2.6.6 官方 tarball（约 342MB）
New-Item -ItemType Directory -Force -Path infra\hbase | Out-Null
curl.exe --ssl-no-revoke -L -o infra\hbase\hbase-2.6.6-bin.tar.gz `
  "https://archive.apache.org/dist/hbase/2.6.6/hbase-2.6.6-bin.tar.gz"

# 1) 构建并启动 HBase（首次 build 约 1-2 分钟；standalone + Thrift 9090）
docker compose --profile hbase up -d --build hbase
docker compose ps hbase
docker compose logs --tail 30 hbase
# 期望日志含 master UI is up / starting Thrift server on 0.0.0.0:9090

# 2) 确保 MySQL 已灌入 ADS/dws 数据（建议先做过 build_all_tables.py --dates all 以覆盖 7 天）
.\.venv\Scripts\python.exe infra\etl\load_hbase.py
# 写入 cpw:street_daily / cpw:street_15min / cpw:grid_latest（约 60 秒，幂等）

# 3) 在 .env 开启 HBASE_ENABLED=true 后重启后端
#    /api/v1/health 应显示 hbase connected=true；异常时端口自动回退 MySQL（source=mysql.*）
```

- 端口：Thrift `9090`、Master UI `http://localhost:16010`；
- 数据在命名卷 `evcharging_hbase_data`，`docker compose down -v` 会清空；
- HBase 未启动时保持 `HBASE_ENABLED=false`，否则 `health` 为 degraded，但 HBase 查询会回退 MySQL 并在 `source` 如实写 `mysql.*`。

#### 2.6.2 Hadoop + Hive on Tez + Spark JDBC（离线数仓全链路，可选，较重）

如果只运行 MySQL 版历史和问数，**不要启用本节**；需要演示 Hive ODS/DWD/DWS/ADS 时按以下顺序执行（完整细节见 `docs/runbook.md` §3.4）：

```powershell
# 0) 构建自建 Hadoop 3.4.1 + Java 17 镜像
docker compose --profile hadoop build

# 1) 下载 MySQL JDBC 驱动（Hive Metastore 与 Spark 各一份；*.jar 不入库）
New-Item -ItemType Directory -Force -Path infra\hive\lib, infra\spark\jars | Out-Null
curl.exe --ssl-no-revoke -L -o infra\hive\lib\mysql-connector-j-8.4.0.jar `
  "https://repo1.maven.org/maven2/com/mysql/mysql-connector-j/8.4.0/mysql-connector-j-8.4.0.jar"
Copy-Item infra\hive\lib\mysql-connector-j-8.4.0.jar infra\spark\jars\mysql-connector-j-8.4.0.jar

# 2) 下载并解压 Tez 0.10.5（Hive 镜像缺 tez-dag/runtime；解压后目录应有 *.jar 与 lib/）
curl.exe --ssl-no-revoke -L -o "$env:TEMP\apache-tez-0.10.5-bin.tar.gz" `
  "https://archive.apache.org/dist/tez/0.10.5/apache-tez-0.10.5-bin.tar.gz"
tar.exe -xf "$env:TEMP\apache-tez-0.10.5-bin.tar.gz" -C "$env:TEMP"
# 实际目录名按解压结果调整；下面用 $TEZ_DIR 指向含 tez-dag-0.10.5.jar 的目录

# 3) 启动 Hadoop 并上传 01-数据 + Tez 到 HDFS（约 3.4GB，幂等）
docker compose --profile hadoop up -d --build
$TEZ_DIR = "$env:TEMP\apache-tez-0.10.5"   # 按实际解压目录调整
docker run --rm --network evcharging_default --user 0:0 --entrypoint bash `
  -v "${PWD}/infra/hadoop/conf:/conf:ro" -v "${PWD}/01-数据:/data:ro" -v "${TEZ_DIR}:/tez:ro" `
  -v "${PWD}/infra/scripts:/scripts:ro" evcharging-hadoop:3.4.1-java17 /scripts/hdfs_upload.sh

# 4) 启动 Hadoop/Hive 容器（约 1 分钟），依次构建 Hive ODS→DWD→DWS→ADS 视图
docker compose --profile hive up -d
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 03_ods_hdfs.sql
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 04_dwd.sql
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 05_dws.sql
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 06_ads.sql
.\.venv\Scripts\python.exe infra\etl\hive_bootstrap.py --files 07_cpw_app_views.sql

# 5) Spark JDBC 把 Hive ADS 回写 MySQL cpw_app.ads_*（7 张表约 22 秒）
docker compose --profile spark run --rm spark /opt/spark/bin/spark-submit `
  --master local[2] --driver-memory 1g `
  --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar `
  /spark-sync/sync_hive_to_mysql.py

# 6) 在 .env 设置 HIVE_ENABLED=true（HIVE_HOST=127.0.0.1、HIVE_PORT 按 HIVE_HOST_PORT，本机常用 10000/10010）
#    重启后端；/api/v1/health 中 hive connected 应为 true
```

> 注意：Hive/Spark 全量链路需要 Docker VM 至少 8GB 内存，运行离线任务前建议先 `docker compose --profile realtime stop` 释放 Kafka/Flink 内存；Tez 参数、`HIVE_HOST_PORT`、HDFS 上传细节和故障排查见 `docs/runbook.md` §3.4。Hive/Spark/HBase 数据卷都在 Docker Compose 项目内，`docker compose down -v` 会清空上述全部业务数据卷，慎用。
