# 上海市车桩网充电服务运行监测系统（P1~P4 · v1.2 框架）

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
├── docker-compose.yml                     # [B] mysql + broker(Kafka 双 listener) + jobmanager/taskmanager(挂 infra/flink) + hbase 2.6.6 + Hadoop 3.4.1(HDFS/YARN) + Hive 4.1/Tez + spark profile
├── .env.example / .gitignore / pytest.ini
├── docs/
│   └── decisions.md                       # 团队关键技术决策记录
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
│   │   └── agents/{master,hive,hbase,realtime,forecast}/ + guard/lexicon/tools/orchestrator  # [C]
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

# 3) 运行 C 的 Agent 与预测契约单测
python -m unittest discover -s backend/tests -v

# 4) 验证 10 秒流生成器（兼容 20260907 车侧双层目录）
python realtime/gen_10s_stream.py --dry-run --dt 20260907 --slots 69 --only vehicle,power

# 5) 验证 Docker Compose 服务名 (broker / jobmanager / taskmanager) 与配置
docker compose --profile realtime config --services
docker compose --profile all config -q
```

### 2.3 本地启动开发服务
```powershell
Copy-Item .env.example .env
# 编辑 .env 填入自定义 MySQL 密码（严禁提交 .env）
docker compose up -d mysql
uvicorn app.main:app --app-dir backend --reload --port 8000    # http://127.0.0.1:8000/docs & /api/v1/health
cd frontend; npm install; npm run dev                          # http://127.0.0.1:5173/history
```

### 2.4 B 的完整运行手册（Docker / ETL / Kafka+Flink 消费者 / 测试）
详见 **[`docs/runbook.md`](docs/runbook.md)**：包含 MySQL 端口冲突处理、Connector JAR 下载、建 topic、提交 Flink SQL、离线 ETL、实时消费者与停止/重置命令。 B 侧整体实现与交接说明见 **[`docs/handover.md`](docs/handover.md)**（交付清单、架构、数据链路、实测证据、踩坑与后续建议）。

### 2.5 B 的大数据离线数仓与 HBase 2.6.6（Hadoop 3.4.1 + Hive 4.1 on Tez/YARN + Spark 3.5.0 + HBase 2.6.6）
详见 **[`docs/runbook.md`](docs/runbook.md)** §3.3 / §3.4 与 **[`docs/decisions.md`](docs/decisions.md)** ADR-12 / ADR-13：
- **HBase 2.6.6**：`infra/hbase` 从 Apache 官方 tarball 自建镜像 `evcharging-hbase:2.6.6`（需把 `hbase-2.6.6-bin.tar.gz` 放到 `infra/hbase/`，已 gitignore）；`docker compose --profile hbase up -d --build hbase` 后运行 `infra/etl/load_hbase.py`。
- **HDFS/YARN**：`docker compose --profile hadoop up -d --build`；`infra/scripts/hdfs_upload.sh` 上传 DIM/ODS/Tez 0.10.5 到 HDFS（`/cpw` 约 3.9GB）。
- **Hive on Tez**：`docker compose --profile hive up -d`；依次运行 `infra/etl/hive_bootstrap.py --files 03_ods_hdfs.sql,04_dwd.sql,05_dws.sql,06_ads.sql,07_cpw_app_views.sql`（DWD/DWS/ADS 全部 ORC+ZSTD、`dt` 分区；DWD/DWS `grid_id` 16 桶；`dws_panel` = 3,360,000 行）。
- **Spark JDBC 回写**：`docker compose --profile spark run --rm spark /opt/spark/bin/spark-submit --master local[2] --driver-memory 1g --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar /spark-sync/sync_hive_to_mysql.py`，覆盖写 MySQL `cpw_app.ads_*`（7 张表约 22 秒）。
- **实测参考（2026-12-26）**：09-07 KPI = 2,465,487.45 kWh / 204,550.6 kW @ slot72 / load_ratio 0.0143153 / capacity 7,176,144 / pile 56,708；缺测率 3.12% / 17.53% / 16.86%；与本地 Python ETL 逐表对比见 `docs/runbook.md` §3.4.3。
