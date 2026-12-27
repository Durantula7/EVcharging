# 上海市车桩网充电服务运行监测系统（P1~P4 · v1.2 框架）

## 直接查看预测结果

Windows 组员完成下方环境配置后，双击根目录的 **一键加载预测.bat**。脚本启动 MySQL、自动导入缺失的预测批次并打开预测页，无需下载额外压缩包或训练。核对整日盲测网格 WAPE 为 41.94%，滚动预测为 42.09%。

仓库自带 9 月 7 日预测快照与模型。按下文完成 Docker Desktop、项目虚拟环境、前端依赖和 `.env` 配置后，在项目根目录运行 `.\start.bat -Page forecast`。首次启动自动导入 48 万个网格时段，后续保留已有批次。预测页无需原始 CSV、历史 ETL 或重新训练。

已经运行 MySQL 的同学也可直接用 `.\.venv\Scripts\python.exe scripts/forecast/import_bundle.py`。已有旧版预测且希望切换到随包版本时，追加 `--replace` 会替换 9 月 7 日的预测批次。详情见 [预测部署与回测说明](docs/预测回测.md)。历史查询、实时流和大模型各自仍需相应数据与服务。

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
├── 01-数据/                               # 共享只读目录联接 -> D:\GP\电力系统数据分析综合实践\01-数据（.gitignore 隔离）
├── 开发与协作指南.md                       # v1.2 最终指南（唯一 API 契约 §10 + 内部接口 §7 + 口径 §11）
├── README.md                              # 仓库总览与快速自检/启动说明
├── start.ps1 / start.bat                  # Windows 一键启停脚本（Docker MySQL + 后端 + 前端，支持双击）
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

### 2.1 新拉取仓库挂载原始数据（仅一次）
```powershell
cmd /c mklink /J "d:\EVcharging\01-数据" "D:\GP\电力系统数据分析综合实践\01-数据"
```

### 2.2 离线框架与契约自检（无需启动 Docker / MySQL）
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

### 2.3 本地启动与停止（推荐一键脚本）

#### 首次准备（新环境执行一次）
```powershell
# 0) Python 后端虚拟环境与依赖（首次；FastAPI/Agent/ETL/Kafka/Hive/HBase 客户端与 pytest）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt

# 1) 创建并编辑 .env（严禁提交 .env）
Copy-Item .env.example .env
# - 填入自定义数据库密码与模型配置（LLM_ENABLED / DEEPSEEK_API_KEY 等）
# - 若本机 Windows MySQL 已占用 3306 端口，在 .env 同时设置：
#     MYSQL_HOST_PORT=3307
#     MYSQL_PORT=3307

# 2) 安装前端依赖并生成本地演示缓存
cd frontend; npm ci; npm run demo:data; cd ..

# 3) 首次启动 Docker MySQL、建表/建 cpw_ro 只读账号，并灌入业务数据
Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
docker compose up -d mysql
.\.venv\Scripts\python.exe infra\etl\bootstrap_db.py
# 先灌核心演示日 2026-09-07（约 45~60 秒）；7 天全量可改为 --dates all（约 5~6 分钟）
.\.venv\Scripts\python.exe infra\etl\build_all_tables.py --dates 20260907
```

#### 日常一键启动 / 停止（`start.ps1` / `start.bat`）
项目根目录提供 Windows 一键启停脚本（自动清理易冲突的系统环境变量 `MYSQL_PASSWORD`、校验 Docker 端口映射与健康状态、在新窗口分别拉起前后端并打开浏览器）。
**默认启动完整链路（方案 A）**：Docker MySQL + Kafka/Flink 实时栈 + Flink 作业 + 实时消费者 + 契约真实 1x 回放生成器 + FastAPI 后端（:8000）+ Vue 前端（:5173）；前后端就绪后先打开浏览器，再重置并启动实时链路（实时页先显示等待窗口，首窗约 2 分钟后自动出现）。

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
- **密码报错（1045）**：Docker Compose 与 Pydantic 均优先读取 Windows 系统环境变量而非 `.env`。若系统存在同名 `MYSQL_PASSWORD`，请在当前终端执行 `Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue` 后再启动（`start.ps1` 已内置此处理）。若 MySQL 数据卷曾用旧系统环境变量里的密码初始化，`cpw_rw` 的实际密码可能与 `.env` 不一致：把 `.env` 的 `MYSQL_PASSWORD` 改成库里的实际密码，或用 root 对齐：`docker compose exec mysql mysql -uroot -pchange_me_dev -e "ALTER USER 'cpw_rw'@'%' IDENTIFIED BY '<与 .env 一致的新密码>'; FLUSH PRIVILEGES;"`（或 `docker compose down -v` 清空卷重建，慎用，会丢全部业务表数据）。
- **彻底重置 MySQL 数据卷（慎用）**：若首次初始化写入了错误密码且尚未保留有效数据，可执行 `docker compose down -v` 清空卷后重新跑「首次准备」第 3 步。

### 2.4 B 的完整运行手册（Docker / ETL / Kafka+Flink 消费者 / 测试）
详见 **[`docs/runbook.md`](docs/runbook.md)**：包含 MySQL 端口冲突处理、Connector JAR 下载、建 topic、提交 Flink SQL、离线 ETL、实时消费者与停止/重置命令。 B 侧整体实现与交接说明见 **[`docs/handover.md`](docs/handover.md)**（交付清单、架构、数据链路、实测证据、踩坑与后续建议）。

### 2.5 B 的大数据离线数仓与 HBase 2.6.6（Hadoop 3.4.1 + Hive 4.1 on Tez/YARN + Spark 3.5.0 + HBase 2.6.6）
详见 **[`docs/runbook.md`](docs/runbook.md)** §3.3 / §3.4 与 **[`docs/decisions.md`](docs/decisions.md)** ADR-12 / ADR-13：
- **HBase 2.6.6**：`infra/hbase` 从 Apache 官方 tarball 自建镜像 `evcharging-hbase:2.6.6`（需把 `hbase-2.6.6-bin.tar.gz` 放到 `infra/hbase/`，已 gitignore）；`docker compose --profile hbase up -d --build hbase` 后运行 `infra/etl/load_hbase.py`。
- **HDFS/YARN**：`docker compose --profile hadoop up -d --build`；`infra/scripts/hdfs_upload.sh` 上传 DIM/ODS/Tez 0.10.5 到 HDFS（`/cpw` 约 3.9GB）。
- **Hive on Tez**：`docker compose --profile hive up -d`；依次运行 `infra/etl/hive_bootstrap.py --files 03_ods_hdfs.sql,04_dwd.sql,05_dws.sql,06_ads.sql,07_cpw_app_views.sql`（DWD/DWS/ADS 全部 ORC+ZSTD、`dt` 分区；DWD/DWS `grid_id` 16 桶；`dws_panel` = 3,360,000 行）。
- **Spark JDBC 回写**：`docker compose --profile spark run --rm spark /opt/spark/bin/spark-submit --master local[2] --driver-memory 1g --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar /spark-sync/sync_hive_to_mysql.py`，覆盖写 MySQL `cpw_app.ads_*`（7 张表约 22 秒）。
- **实测参考（2026-12-26）**：09-07 KPI = 2,465,487.45 kWh / 204,550.6 kW @ slot72 / load_ratio 0.0143153 / capacity 7,176,144 / pile 56,708；缺测率 3.12% / 17.53% / 16.86%；与本地 Python ETL 逐表对比见 `docs/runbook.md` §3.4.3。
