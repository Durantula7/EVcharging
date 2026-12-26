# 上海市车桩网充电服务运行监测大屏（P1~P4）

> **项目定位**：面向不熟悉 SQL 的上海市充电设施管理、调度与规划人员，构建集 **离线全景监测（P1）**、**自然语言智能问数（P2）**、**秒级实时流监控（P3）** 与 **提前 15 分钟负荷预测预警（P4）** 于一体的 **可追溯、可验证、三源同框** 车桩网数据监测与决策平台。  
> **仓库当前状态**：已完成 **最简基础项目框架与配置骨架（M1/M2）**，暂不含具体业务实现代码；各业务模块源码将在 Phase 1 ~ Phase 7 按 [`docs/TASK_BREAKDOWN.md`](docs/TASK_BREAKDOWN.md) 逐步落盘。

---

## 一、项目概述

### 1.1 核心业务数据规模

| 维度 | 规模与指标 | 说明 |
|---|---|---|
| **空间网格** | **28,110** 个 500m × 500m 陆域网格 | 覆盖 **16** 个行政区、**226** 个街道/镇；其中 **有桩网格 5,000 个**（17.8%，承载全部充电负荷），**无桩网格 23,110 个**（负荷恒为 0） |
| **充换电设施** | **11,401** 座充电站、**56,708** 根充电桩 | 正常桩 **54,987** 根，额定总容量 **7,176,144 kW** |
| **时间跨度** | **2026-09-01 ~ 2026-09-07**（连续 7 天） | 每天 **96** 个 15 分钟时段（`slot 1 ~ 96`，`slot = 0` 表示日/周期汇总快照） |
| **三侧数据源** | 车侧 + 桩侧 + 网侧（约 3.45 GB CSV） | 车侧（`vehicle_15min.csv`，3,615 万行/周）、桩侧（`charge_15min.csv`，55 列宽表）、网侧（`power_15min.csv`，9 列） |

### 1.2 P1~P4 四大必做交付

- **P1 监测大屏（`/`）**：1920×1080 单屏零滚动五区布局（顶栏 + 7 张带口径 `?` 浮层 KPI 卡 + 左中右三栏 + 底部 96 时段播放轴与双轴曲线），支持 28,110 散点 ↔ 16 区划切换及「实时 / 历史 / 预测」三源同框。
- **P2 智能问数页（`/chat`）**：独立全屏对话分析页，中文自然语言经词典槽位抽取、6 类参数化模板主路径 / OpenAI 兼容 LLM 补充与 `sqlglot` 六道 AST 校验后只读查询 MySQL，自动选图并生成无幻觉结论与「定位到大屏」URL 双向联动链接。
- **P3 实时流面板（P1 底部）**：车/网/桩 10 秒流 → Kafka 4.1 → Flink 1.20 15 分钟滚动窗口（事件时间 − 30s 水位线）→ 写入 `rt_grid_15min` / `rt_alert` → SSE/轮询推送，与离线同窗口并排对比；断流超过 **8 秒** 自动切换为 `stale` 灰显状态。
- **P4 预测与预警面板（P1 底部）**：面向 5,000 个有桩网格提前 15 分钟（`horizon = 1`）预测 `charge_load`，展示预测 vs 实际双线、置信误差带（`±1.96σ` / 分位数）、WAPE/MAE/RMSE 与基线对比，以及未来 4 个时段过载/排队风险预警与阈值联动重算。

---

## 二、系统架构与核心模块

### 2.1 四层全景架构

1. **展示层（Vue 3 + TypeScript + ECharts 5）**：P1 等比缩放监测大屏（`/`）与 P2 全屏智能问数页（`/chat`），全部静态构建交付，不依赖外网地图瓦片或 CDN。
2. **接口层（FastAPI + Uvicorn + Pydantic v2）**：提供 20+ REST 端点、SSE 实时流推送（`/api/realtime/stream`）、进程内 TTL 缓存（历史 60s / 实时 5s）及 NL2SQL 安全引擎。
3. **服务存储层（MySQL 8.0 + 可选 HBase 2.6.6）**：MySQL `cpw_app` 存放 18 张白名单结果表（DIM / ADS / RT / FORECAST 与规则配置表 `rt_rule_config`），并隔离配置只读问数账号 `cpw_ro`；HBase 提供 16 区预分区毫秒级前缀扫描与单点查询（本地支持自动降级 MySQL）。
4. **大数据与算法加工层（三通道）**：
   - 离线批处理通道：Hive 4.1 on Tez + Spark 3.5 JDBC（集群模式） / Python 全量复算 ETL（本地模式）；
   - 实时流通道：10 秒流生成 → Kafka 4.1 (KRaft) → Flink 1.20（集群/Docker 模式） / 语义等价重放器（本地模式）；
   - 预测算法通道：PyTorch Swin-MoE 82 通道推理骨架与基线复算 / 规范占位生成（`meta.placeholder = true`）。

### 2.2 核心目录与职责表

| 目录 | 定位 | 职责范围 |
|---|---|---|
| `data_pipeline/` | 离线数仓与本地 ETL | `hive/`（集群 Hive 4.1 + Spark 脚本）、`hbase/`（16 区预分区建表与导入）、`mysql/`（`cpw_app` 18 张白名单表 DDL 与双账号授权）、`local_etl/`（兼容双层路径的本地全量复算、GeoJSON 生成与口径对账） |
| `realtime/` | P3 实时流通道 | 10 秒流生成器增强、Flink 1.20 15 分钟滚动窗口 SQL 与告警作业、本地无集群语义等价重放器及 `rt_rule_config.csv` 默认规则配置 |
| `forecast/` | P4 预测与预警通道 | 基线模型复算（`grid_slot_mean`/`lag96`/`global_mean`）、规范占位数据生成、82 通道 Swin-MoE 模型骨架与未来 4 时段预警规则引擎 |
| `backend/` | FastAPI 统一服务层 | 依赖管理与 `app/` 核心包（`schemas/` 响应契约、`routers/` 路由、`services/` 业务编排与断流判定、`nl2sql/` 问数安全引擎） |
| `frontend/` | Vue 3 + ECharts 5 前端 | Vite 工程配置、纯离线静态资产 `public/assets/` 与 `src/` 模块（`router/`、`api/`、`stores/`、`views/`、`components/{dashboard,map,right,bottom,chat}/`） |
| `docs/` | 工程规划与任务拆解文档 | 存放全周期 WBS 任务拆分、模块边界与口径风险规范（`TASK_BREAKDOWN.md`） |
| `tests/` | 自动化测试与 E2E 验收 | 口径一致性断言、20+ 接口烟雾测试、NL2SQL 防注入测试、实时断流与预警测试及 `e2e/` Playwright 浏览器验收 |

---

## 三、基础目录结构

> **说明**：下方展示的是 `d:\EVcharging` **当前实际落盘的最简基础目录骨架**。当前阶段仅包含目录树、包占位文件（`__init__.py` / `.gitkeep`）、基础配置文件与任务/项目文档；各模块的具体业务实现文件将在 Phase 1 ~ Phase 7 按任务拆分逐步填入对应目录。

```text
d:\EVcharging/
├── .gitignore                              # Git 忽略规则（隔离 .env、密钥、缓存、构建产物与原始大文件）
├── .env.example                            # 全量环境变量模板（含 local/cluster 双模开关，无真实密钥）
├── docker-compose.yml                      # 本地基础设施编排（MySQL + 可选 Kafka/Flink/HBase profiles）
├── pytest.ini                              # 根目录 Pytest 配置（testpaths / pythonpath / markers）
├── README.md                               # 根目录项目总览、配置与起步说明
├── docs/
│   └── TASK_BREAKDOWN.md                   # Phase 0 ~ Phase 7（26 项子任务）高层次任务拆分文档
├── data_pipeline/
│   ├── __init__.py                         # Python 包标记
│   ├── hive/
│   │   └── .gitkeep                        # Phase 1 填入 Hive 4.1 四层数仓与 Spark 导出脚本
│   ├── hbase/
│   │   └── .gitkeep                        # Phase 1 填入 HBase 16 区预分区建表与加载脚本
│   ├── mysql/
│   │   └── .gitkeep                        # Phase 1 填入 MySQL cpw_app 18 表 DDL 与只读账号脚本
│   └── local_etl/
│       └── __init__.py                     # Phase 0/1 填入双层路径解析、全量复算、GeoJSON 与口径核对脚本
├── realtime/
│   └── __init__.py                         # Phase 3 填入 10s 流生成器、Flink SQL/作业、重放器与规则表
├── forecast/
│   └── __init__.py                         # Phase 4 填入基线复算、占位生成、Swin-MoE 骨架与预警引擎
├── backend/
│   ├── pyproject.toml                      # PEP 621 项目元数据与核心/可选依赖分组
│   ├── requirements.txt                    # 运行时核心 pip 依赖清单
│   └── app/
│       ├── __init__.py                     # 后端应用包标记
│       ├── schemas/
│       │   └── __init__.py                 # Phase 2~5 填入 Pydantic 响应契约
│       ├── routers/
│       │   └── __init__.py                 # Phase 2~5 填入 REST 与 SSE 路由
│       ├── services/
│       │   └── __init__.py                 # Phase 2~5 填入业务编排与断流/降级服务
│       └── nl2sql/
│           └── __init__.py                 # Phase 5 填入词典、检索、模板、LLM、sqlglot 校验与编排
├── frontend/
│   ├── package.json                        # 前端工程依赖（Vue 3.5 / Pinia / Vue Router / ECharts 5.5）
│   ├── tsconfig.json                       # TypeScript 严格模式与 @/* 路径别名配置
│   ├── vite.config.ts                      # Vite 6 开发代理（/api -> 8000）与纯静态构建配置
│   ├── public/
│   │   └── assets/
│   │       └── .gitkeep                    # Phase 0 填入离线 16 区界 shanghai.json（GCJ-02）
│   └── src/
│       ├── router/
│       │   └── .gitkeep                    # Phase 6 填入 / 与 /chat 路由定义
│       ├── api/
│       │   └── .gitkeep                    # Phase 6 填入 REST/SSE 客户端与数据归一化层
│       ├── stores/
│       │   └── .gitkeep                    # Phase 6 填入大屏全局联动状态 store
│       ├── views/
│       │   └── .gitkeep                    # Phase 6 填入 DashboardView.vue 与 ChatView.vue
│       └── components/
│           ├── dashboard/
│           │   └── .gitkeep                # Phase 6 填入顶栏、KPI 条、区排名、桩型结构与问数入口
│           ├── map/
│           │   └── .gitkeep                # Phase 6 填入 ShanghaiMap 三源同框主视觉地图组件
│           ├── right/
│           │   └── .gitkeep                # Phase 6 填入街道 Top10、供需匹配表与数据质量卡
│           ├── bottom/
│           │   └── .gitkeep                # Phase 6 填入时间轴播放、日内曲线、P3 实时与 P4 预测面板
│           └── chat/
│               └── .gitkeep                # Phase 6 填入 P2 消息流、快捷问法、自动选图与 SQL 抽屉
└── tests/
    ├── __init__.py                         # Phase 7 填入口径、API 烟雾、NL2SQL 与流/预测测试
    └── e2e/
        └── __init__.py                     # Phase 7 填入 Playwright 端到端可视化与交互验收测试
```

---

## 四、基础配置与环境说明

### 4.1 配置文件清单与关键参数

| 配置文件 | 用途 | 关键配置项说明 |
|---|---|---|
| **`.gitignore`** | 仓库安全与构建隔离 | 忽略 `.env`、`.env.*`（保留 `!.env.example`）、`*.pem`/`*.key`、Python 虚拟环境与缓存（`__pycache__/`、`.venv/`、`.pytest_cache/`）、前端构建产物（`node_modules/`、`frontend/dist/`、`frontend/.vite/`）及本地大文件/日志（`logs/`、`*.log`、`tmp/`、`*.zip`、`*.parquet`、`*.orc`）。注意：**未全局忽略 `*.csv` / `*.json`**，以保留后续规则表 `rt_rule_config.csv` 与 `shanghai.json` 的版本控制。 |
| **`.env.example`** | 外置化环境变量模板 | 覆盖全部运行与双模切换键：• 运行模式：`APP_ENV`、`RUN_MODE`（`local` / `cluster`）、`LOG_LEVEL`；• 外部数据：`RAW_DATA_DIR=d:/GP/电力系统数据分析综合实践`、`SHANGHAI_GEOJSON_PATH`；• MySQL 服务库与双账号：`MYSQL_HOST/PORT/DATABASE`（`cpw_app`）、`MYSQL_USER=cpw_rw`、`MYSQL_RO_USER=cpw_ro`、`MYSQL_MAX_EXECUTION_TIME_MS=10000`；• HBase：`HBASE_ENABLED=false`、`HBASE_THRIFT_HOST/PORT`（`9090`）、`HBASE_NAMESPACE=cpw`；• Kafka & Flink：`REALTIME_SOURCE_MODE=replay`（`replay` / `kafka_flink`）、`KAFKA_BOOTSTRAP_SERVERS`（`127.0.0.1:9092`）、3 个主题 `cpw-vehicle` / `cpw-power` / `cpw-pile`、`FLINK_JOBMANAGER_RPC`（`6123`）、`FLINK_REST_URL`（`8081`）；• 后端服务：`API_HOST=0.0.0.0`、`API_PORT=8000`、`CORS_ALLOW_ORIGINS`、`CACHE_TTL_HISTORY_SEC=60`、`CACHE_TTL_REALTIME_SEC=5`、`REALTIME_STALE_THRESHOLD_SEC=8`；• P2 NL2SQL：`LLM_ENABLED=false`、`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`LLM_TIMEOUT_SEC=15`、`NL2SQL_MAX_ROWS=500`；• P4 预测：`FORECAST_MODE=placeholder`（`placeholder` / `swin_moe`）、`FORECAST_OVERLOAD_RATIO=0.9`、`FORECAST_QUEUE_RATIO=0.8`；• 前端：`VITE_API_BASE_URL=http://127.0.0.1:8000`。 |
| **`docker-compose.yml`** | 本地可选容器编排（Compose v2） | 支持通过 `--profile` 按需启停本地基础设施（全部环境变量带开发默认值，无 `.env` 也可解析）：<br>1. `mysql`（默认启用，`mysql:8.0.36`）：端口 `3306:3306`，带 `mysqladmin ping` 健康检查与 `mysql_data` 持久化卷；<br>2. `kafka`（`profiles: ["realtime", "all"]`，`apache/kafka:4.1.0`）：单节点 KRaft 模式（无 ZooKeeper），端口 `9092:9092`（内部控制器 `9093`）；<br>3. `flink-jobmanager` & `flink-taskmanager`（`profiles: ["realtime", "all"]`，`flink:1.20.5-scala_2.12-java17`）：暴露 Web UI `8081:8081` 与 RPC `6123:6123`；<br>4. `hbase`（`profiles: ["hbase", "all"]`，`harisekhon/hbase:2.1`）：用于本地单机 Thrift 联调（集群环境对应 `HBase 2.6.6`），暴露 Thrift `9090:9090` 与 Master UI `16010:16010`。 |
| **`pytest.ini`** | 根目录统一测试配置 | 设置 `testpaths = tests`、`pythonpath = . backend`、`python_files = test_*.py smoke_*.py`，并声明 `e2e` 与 `integration` 测试标记，支持直接在仓库根执行 `pytest`。 |
| **`backend/pyproject.toml` & `backend/requirements.txt`** | Python 后端与扩展依赖清单 | `pyproject.toml` 声明 `evcharging-backend`（`requires-python >= 3.11`）核心依赖（`fastapi`, `uvicorn[standard]`, `pydantic`, `pydantic-settings`, `pymysql`, `sqlglot`, `openai`, `python-dotenv`, `httpx`）及可选扩展组 `[etl]`、`[hbase]`、`[forecast]`、`[dev]`（`pytest`、`playwright`、`ruff`）；`requirements.txt` 与核心运行时依赖严格对齐。 |
| **`frontend/package.json` / `tsconfig.json` / `vite.config.ts`** | 前端工程、TS 与构建配置 | `package.json` 定义 `vue ^3.5.12`、`vue-router ^4.4.5`、`pinia ^2.2.6`、`echarts ^5.5.1` 及 `vite`/`vue-tsc`/`typescript` 脚本；`tsconfig.json` 启用 `strict: true` 与 `@/* -> src/*`；`vite.config.ts` 配置开发服务器端口 `5173`、`/api` 代理转发至 `VITE_API_BASE_URL`（默认 `http://127.0.0.1:8000`）与 `dist/` 纯静态无 sourcemap 打包。 |

### 4.2 生产安全与权限隔离约定

1. **严禁提交真实密钥**：仓库内仅提交 `.env.example`（所有密码与 `LLM_API_KEY` 均为 `CHANGE_ME` 占位符）；本地与生产环境须复制生成 `.env` 并注入强密码（`.env` 已被 `.gitignore` 严格忽略）。
2. **NL2SQL 只读账号隔离**：P2 智能问数模块强制使用受限账号 `MYSQL_RO_USER`（`cpw_ro`），在 MySQL 侧仅授予 `cpw_app` 18 张白名单表的 `SELECT` 权限，严禁写权限与系统库（`INFORMATION_SCHEMA` 等）访问，配合 `sqlglot` 六道 AST 校验及 `MYSQL_MAX_EXECUTION_TIME_MS=10000` 防止慢查询与注入风险。

---

## 五、高层次任务拆分概览

项目完整拆解为 **Phase 0 ~ Phase 7（共 8 个阶段 · 26 项子任务 `T0.1` ~ `T7.3`）**，详细前置依赖、输入/产出文件与逐项验收标准请参阅 **[`docs/TASK_BREAKDOWN.md`](docs/TASK_BREAKDOWN.md)**。

| 阶段 | 包含任务 | 核心目标与关键产出 | 对应里程碑 |
|---|---|---|---|
| **Phase 0** | `T0.1` ~ `T0.2` | 仓库骨架与配置体系初始化；兼容 `ods/vehicle` 双层嵌套路径的 `path_resolver.py` 与离线 16 区 `shanghai.json` 生成 | M0：骨架初始化与数据盘点 |
| **Phase 1** | `T1.1` ~ `T1.4` | MySQL 18 张白名单表 DDL 与 `cpw_ro` 只读账号；Hive 4.1 四层 SQL + Spark JDBC 导出；本地全量 ETL 与 HBase 脚本；全口径交叉核对 | M1：离线数仓与口径锁死 |
| **Phase 2** | `T2.1` ~ `T2.3` | FastAPI 基座（双连接池、TTL 缓存、统一错误体与 `meta`）；P1 概览/结构/缺口/质量/曲线与 28,110 格热力/街道点查 API | M2：核心后端与三通道就绪 |
| **Phase 3** | `T3.1` ~ `T3.3` | 10 秒流生成器双层路径修复与 Flink 1.20 滚动窗口作业；本地语义等价重放器；P3 实时 API、SSE 推送、8s 断流与 `p0`/`p1` 规则接口 | M2：核心后端与三通道就绪 |
| **Phase 4** | `T4.1` ~ `T4.2` | `grid_slot_mean`/`lag96` 基线复算、规范占位预测落库（`meta.placeholder=true`）与 82 通道 Swin-MoE 骨架；误差带与未来 4 时段预警 API | M2：核心后端与三通道就绪 |
| **Phase 5** | `T5.1` ~ `T5.4` | 16 区/226 街道领域词典与 18 表检索；6 类模板主路径 + LLM 降级；`sqlglot` 六道 AST 闸门；自动选图、无幻觉结论与大屏 `link` 生成 | M3：问数与全栈集成 |
| **Phase 6** | `T6.1` ~ `T6.5` | 前端基座与 1920×1080 等比画布；P1 顶栏/KPI 口径浮层/左右六面板；地图三源同框与时间轴；P3/P4 底部面板；P2 `/chat` 双向联动 | M3：问数与全栈集成 |
| **Phase 7** | `T7.1` ~ `T7.3` | Pytest 口径/接口/NL2SQL/断流预警自动化测试；Playwright 三分辨率零滚动与 5 Canvas 非零 E2E；现场倒查手册与反向验收 | M4：全链路测试与现场验收 |

> **关键数据与口径避坑摘要**（详见 [`docs/TASK_BREAKDOWN.md`](docs/TASK_BREAKDOWN.md) 第五章）：
> 1. **车侧 ODS 双层嵌套**：`ods/vehicle/dt=20260903~20260907` 实测为 `dt=YYYYMMDD/dt=YYYYMMDD/vehicle_15min.csv` 双层目录，读取器与流生成器必须做路径兼容。
> 2. **三项缺失资产处理**：本地缺失 `hbase/`（由 Phase 1 ETL 复算导出）、`shanghai.json`（由 `sh_grid_500m.csv` dissolve 生成）及 `fusion.zip`（产出规范 `ads_forecast*` 占位数据并标记 `meta.placeholder=true`）。
> 3. **三处口径锁死**：① 快照 `grid_latest.charge_load` 为 96 时段之和，计算负载率必须先 `÷ 96` 再 `÷ capacity_kw`；② 供需缺口评分以车流 `veh` 作需求项避免无桩网格全部退化为 `25.0`；③ 实时规则 ID 统一以 `rt_rule_config.csv` 的 **`R-CITY_PEAK`**（下划线）为准，并在 `T1.4` 核对锁死峰值负载率 `2.85%` vs `3.46%` 差异来源。

---

## 六、验证与开发起步说明

### 6.1 当前骨架立即可运行的自检命令

在尚未安装第三方运行依赖、尚未生成业务代码的当前骨架阶段，可在项目根或任意终端运行以下只读校验命令，确认目录结构与基础配置文件语法 100% 合规：

```powershell
# 1) 校验基础配置文件（pyproject.toml / package.json / tsconfig.json / docker-compose.yml / pytest.ini / .env.example / requirements.txt）
python -c "import tomllib, json, yaml, configparser; from pathlib import Path; root = Path(r'd:\EVcharging'); tomllib.loads((root/'backend/pyproject.toml').read_text(encoding='utf-8')); json.loads((root/'frontend/package.json').read_text(encoding='utf-8')); assert json.loads((root/'frontend/tsconfig.json').read_text(encoding='utf-8'))['compilerOptions']['strict'] is True; yaml.safe_load((root/'docker-compose.yml').read_text(encoding='utf-8')); cp = configparser.ConfigParser(); cp.read(root/'pytest.ini', encoding='utf-8'); assert 'pytest' in cp; print('CONFIG_PARSE_PASS')"

# 2) 校验 Docker Compose 默认与全量 profile 配置完整性（无需拉取镜像或启动容器）
docker compose -f d:\EVcharging\docker-compose.yml --profile all config -q

# 3) 校验前端 vite.config.ts 的 TypeScript + ESM 语法（Node 22+ 原生支持，无需 node_modules）
node --input-type=module -e "import fs from 'node:fs'; import { stripTypeScriptTypes } from 'node:module'; import { execFileSync } from 'node:child_process'; const js = stripTypeScriptTypes(fs.readFileSync('d:/EVcharging/frontend/vite.config.ts','utf8')); execFileSync(process.execPath, ['--input-type=module', '--check'], { input: js, stdio: ['pipe', 'inherit', 'inherit'] }); console.log('VITE_CONFIG_SYNTAX_OK');"
```

### 6.2 后续 Phase 开发起步路线

按 Phase 0 (`T0.2`) → Phase 1 (`T1.1`~`T1.4`) → Phase 2~5 → Phase 6 → Phase 7 推进实际开发时的环境准备与验证入口（注：以下安装与业务测试命令需在对应 Phase 实现落盘后执行）：

1. **环境变量与基础设施初始化**
   ```powershell
   Copy-Item .env.example .env
   # 编辑 .env，填入实际 MYSQL_ROOT_PASSWORD / MYSQL_PASSWORD / MYSQL_RO_PASSWORD 及 RAW_DATA_DIR
   docker compose up -d mysql                       # 仅启动本地 MySQL 8.0
   # 如需本地联调 Kafka + Flink 或 HBase，按需追加 profile：
   # docker compose --profile realtime up -d
   # docker compose --profile hbase up -d
   ```
2. **Python 环境准备（后端、ETL 与测试工具链）**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r backend/requirements.txt          # 安装 FastAPI / PyMySQL / sqlglot 等核心运行时依赖
   pip install -e "./backend[etl,dev]"              # 安装 ETL (pandas/shapely) 与 pytest/playwright/ruff 开发依赖
   ```
   > 如需在本地运行 P4 Swin-MoE 推理或 HBase Thrift 客户端，可按需追加 `[forecast]` / `[hbase]` 扩展组（`pip install -e "./backend[forecast,hbase]"`）。
3. **前端依赖准备（Phase 6 开始时执行）**
   ```powershell
   cd frontend
   npm install
   npm run dev                                      # 启动 Vite 开发服务器（http://127.0.0.1:5173）
   ```
4. **分阶段验证入口（对应 Phase 完成后执行）**
   - **Phase 1 完成后（口径对账）**：`python data_pipeline/local_etl/reconcile_metrics.py`
   - **Phase 3 完成后（10s 流路径自检）**：`python realtime/gen_10s_stream.py --dry-run --slots 69 --only vehicle,power,pile`
   - **Phase 7 完成后（接口/NL2SQL/断流/Playwright 全链路验收）**：
     ```powershell
     pytest tests/smoke_api.py tests/test_nl2sql_engine.py tests/test_realtime_and_forecast.py -v
     pytest tests/e2e/test_dashboard_e2e.py -v
     ```
