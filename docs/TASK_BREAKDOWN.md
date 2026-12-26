# 上海市车桩网充电服务运行监测大屏（P1~P4）高层次任务拆分与工程实施规范

> **文档定位**：依据项目总蓝图（`implementation_plan.md`）编制的全周期工程任务拆分文档，覆盖 **Phase 0 ~ Phase 7（共 8 个阶段 · 26 项可执行子任务 `T0.1` ~ `T7.3`）**、六大核心业务模块边界、阶段里程碑门禁、双模切换机制及已实测的数据口径与环境避坑清单。  
> **当前仓库状态**：最简基础目录与配置骨架阶段（M1/M2），各模块业务源码将在后续 Phase 按本拆解逐项落盘。

---

## 一、项目目标与 P1~P4 交付映射

### 1.1 核心业务目标与数据体量

面向不熟悉 SQL 的上海市充电设施管理、调度与规划人员，构建一套集 **离线全景监测（P1）**、**自然语言智能问数（P2）**、**秒级实时流监控（P3）** 与 **提前 15 分钟负荷预测预警（P4）** 于一体的 **可追溯、可验证、三源同框** 车桩网数据系统。

| 维度 | 核心指标与数据体量 | 口径与结构说明 |
|---|---|---|
| **空间网格** | **28,110** 个 500m × 500m 陆域网格 | 覆盖 **16** 个行政区、**226** 个街道/镇；其中 **有桩网格 5,000 个**（17.8%，承载全部充电负荷），**无桩网格 23,110 个**（负荷恒为 0） |
| **充换电设施** | **11,401** 座充电站、**56,708** 根充电桩 | 正常桩 **54,987** 根，额定总容量 **7,176,144 kW** |
| **时间跨度** | **2026-09-01 ~ 2026-09-07**（连续 7 天） | 每天 **96** 个 15 分钟时段（`slot 1 ~ 96`；`slot = 0` 代表日/全周期聚合快照） |
| **三侧数据源** | 车侧 + 桩侧 + 网侧（约 3.45 GB 原始 CSV） | **车侧**（`vehicle_15min.csv`，3,615 万行/周）、**桩侧**（`charge_15min.csv`，55 列宽表，约 45.9 万行/天）、**网侧**（`power_15min.csv`，9 列，约 45.9 万行/天） |

### 1.2 P1~P4 四项必做交付与四层架构映射

| 交付模块 | 路由/位置 | 核心功能定位 | 关联架构层级与核心通道 |
|---|---|---|---|
| **P1 监测大屏** | `/`（1920×1080 单屏零滚动） | 五区版式（顶栏 + 7 张 KPI 卡带口径 `?` 浮层 + 左中右三栏 + 底部时间轴与曲线），地图为主视觉，28,110 散点 ↔ 16 区划切换，支持「实时 / 历史 / 预测」三源同框切换 | 展示层 (`DashboardView.vue`) → 接口层 (REST + TTL 缓存) → 服务存储层 (MySQL 18 表 + HBase) ← 离线数仓通道 (`data_pipeline/`) |
| **P2 智能问数页** | `/chat`（独立全屏双向联动） | 中文自然语言 → 领域词典槽位 + 6 类意图模板主路径 / LLM 补充 → `sqlglot` 六道 AST 校验 → MySQL 只读执行 → 自动选图 + 无幻觉结论 + 可展开 SQL + 「定位到大屏」URL 双向联动 | 展示层 (`ChatView.vue`) → 接口层 (`POST /api/chat` + `nl2sql/`) → MySQL 只读账号 `cpw_ro` |
| **P3 实时流面板** | `/` 底部右侧实时区 | 车/网/桩 10 秒流 → Kafka 4.1 → Flink 1.20 15 分钟滚动窗口（事件时间 − 30s 水位线）→ `rt_grid_15min` / `rt_alert` → SSE/轮询推送，与离线同窗口并排对比，超 **8 秒** 自动判为 `stale` 断流灰显 | 展示层 (`RealtimePanel.vue`) → 接口层 (`/api/realtime/*`, SSE) → MySQL `rt_*` ← 实时流通道 (`realtime/`) |
| **P4 预测与预警面板** | `/` 底部右侧预测区 | 面向 5,000 个有桩网格提前 15 分钟（`horizon = 1`）预测 `charge_load`，展示预测 vs 实际双线、置信误差带（`±1.96σ` / 分位数）、WAPE/MAE/RMSE 与基线对比，以及未来 4 个时段的过载/排队风险预警与阈值联动重算 | 展示层 (`ForecastPanel.vue`) → 接口层 (`/api/forecast/*`) → MySQL `ads_forecast*` ← 算法预测通道 (`forecast/`) |

---

## 二、核心模块清单与职责边界

系统在 `d:\EVcharging` 下划分为 **6 大顶层技术模块**，各模块之间通过清晰的数据库表契约、REST/SSE Schema 与环境变量接口解耦：

| 模块目录 | 核心技术栈 | 输入 | 输出 | 做什么（职责边界） | 不做什么（禁止越界） |
|---|---|---|---|---|---|
| **`data_pipeline/`** | Hive 4.1 on Tez、Spark 3.5 JDBC、HBase 2.6.6、MySQL 8.0、Python (`pandas`/`shapely`) | `RAW_DATA_DIR` 下 `ods/`（21 个 CSV）与 `dim/`（4 个 CSV） | MySQL `cpw_app` 18 张白名单表、HBase `cpw:*` 导出与预分区数据、离线 `shanghai.json`、口径核对报告 | `ODS→DIM→DWD→DWS→ADS` 分层加工、宽转长、0.5kW 三侧对账、5,000×96×7 骨架补全、本地全量复算与交叉口径审计 | 不直接对外暴露 HTTP 接口、不做毫秒级流计算、不做模型在线推理 |
| **`realtime/`** | Kafka 4.1 (KRaft)、Flink 1.20.5 (SQL + PyFlink)、Python 语义重放器 | 原始 `ods/` 分时段流数据 + `rt_rule_config.csv` 规则表 | Kafka 主题（`cpw-vehicle` / `cpw-power` / `cpw-pile`）、MySQL `rt_grid_15min` 与 `rt_alert` | 10 秒流生成（含双层路径兼容与结束哨兵）、15 分钟事件时间滚动窗口聚合（`AVG`/`SUM`）、三条规则告警触发、无集群时同口径流式重放 | 不做 7 天历史离线回补、不直接提供前端 HTTP/SSE 端点 |
| **`forecast/`** | PyTorch (Swin-MoE)、NumPy | `dws_panel`（5,000 有桩网格×96×7 面板）、三侧特征（82 通道） | MySQL `ads_forecast`（479,872 行）、`ads_forecast_series`、`ads_forecast_metrics`、未来 4 时段预警结果 | 真实复算 `grid_slot_mean`/`lag96`/`global_mean` 基线、生成带 `placeholder=true` 的标准占位数据、定义 82 通道 Swin-MoE 推理回写、计算误差带与过载/排队预警 | 不在分布式集群做在线重训练、不绕过 MySQL 契约直接推送前端 |
| **`backend/`** | FastAPI、Uvicorn、Pydantic v2、PyMySQL、`sqlglot`、OpenAI SDK | MySQL `cpw_app`（双账号 `cpw_rw` / `cpw_ro`）、HBase Thrift（可选）、前端 REST/SSE 请求、自然语言问题 | 20+ REST 端点、SSE 事件流、标准化 `{meta, data}` / `{code, message, detail}` 响应、NL2SQL 结果 `{sql, rows, chart_type, conclusion, link, trace}` | 统一连接池与 TTL 缓存（60s 历史 / 5s 实时）、断流 8s 统一语义判定、P3/P4 规则动态重算、P2 词典槽位+模板/LLM+`sqlglot` 六道 AST 校验、大屏联动 `link` 生成 | 不存放 3,600 万行原始明细、不向前端直曝数据库、不执行任何写操作的 NL2SQL |
| **`frontend/`** | Vue 3.5、TypeScript 5.6、Vite 6、Pinia、Vue Router、ECharts 5.5 | 后端 REST/SSE 接口、离线 `public/assets/shanghai.json`、URL query 与 `localStorage` | P1 1920×1080 零滚动大屏（`/`）、P2 全屏智能问数页（`/chat`）纯静态构建产物（`dist/`） | `transform: scale()` 等比画布、28,110 点无动画散点与 p99+sqrt 色带、96 帧 LRU 限帧播放、口径 `?` 浮层、P1⇄P2 双向状态联动、接口故障降级提示 | 不依赖外网地图瓦片/CDN、不渲染 28,110 个多边形轮廓、不在前端硬编码 SQL |
| **`tests/`** | Pytest、Playwright、HTTPX | 本地/测试 MySQL 数据、FastAPI 应用实例、前端运行页面 | 自动化测试报告（口径断言、API 契约、NL2SQL 安全拦截、断流与预警、E2E 浏览器验收） | 离线口径一致性断言、20+ 接口烟雾测试、SQL 注入与六道 AST 闸门负面测试、8s 断流与 p0/p1 规则校验、1920×1080/1366×768/2560×1440 零滚动及 5 Canvas 非零 E2E 验收 | 不修改生产业务数据、不引入外部真实敏感账号进行测试 |

---

## 三、阶段依赖关系图与里程碑规划

### 3.1 阶段依赖关系图（Phase 0 ~ Phase 7）

> 注：本工程共划分 **Phase 0 ~ Phase 7（8 个阶段 · 26 项子任务）**（修正总蓝图 §六标题中“Phase 0 ~ Phase 6 / 共 7 个阶段”的笔误，与详细任务表 `T0.1` ~ `T7.3` 及依赖图完全对齐）。

```mermaid
flowchart LR
    P0["Phase 0: 仓库脚手架与数据盘点<br/>(T0.1 ~ T0.2)"] --> P1["Phase 1: 离线数仓与口径复算<br/>(T1.1 ~ T1.4)"]
    P1 --> P2["Phase 2: FastAPI 服务与 P1 后端<br/>(T2.1 ~ T2.3)"]
    P1 --> P3["Phase 3: P3 实时流链路<br/>(T3.1 ~ T3.3)"]
    P1 --> P4["Phase 4: P4 预测与预警通道<br/>(T4.1 ~ T4.2)"]
    P2 --> P5["Phase 5: P2 智能问数引擎 NL2SQL<br/>(T5.1 ~ T5.4)"]
    P2 --> P6A["Phase 6A: 前端 P1 大屏与地图<br/>(T6.1 ~ T6.3)"]
    P3 --> P6B["Phase 6B: 前端 P3/P4 面板集成<br/>(T6.4)"]
    P4 --> P6B
    P5 --> P6C["Phase 6C: 前端 P2 问数与双向联动<br/>(T6.5)"]
    P6A --> P6B
    P6A --> P6C
    P6B --> P7["Phase 7: 全链路联调与反向验收<br/>(T7.1 ~ T7.3)"]
    P6C --> P7
```

### 3.2 里程碑与退出门禁（M0 ~ M4）

| 里程碑 | 覆盖阶段 | 核心目标 | 退出门禁（Exit Gate） |
|---|---|---|---|
| **M0：骨架初始化与数据盘点** | Phase 0 (`T0.1` ~ `T0.2`) | 目录树、配置基座就绪；原始数据双层路径适配与上海 16 区 GeoJSON 生成完成 | 配置文件全部通过语法解析；21 个 ODS CSV + 4 个 DIM CSV 100% 可定位；`shanghai.json` 含全部 16 区 |
| **M1：离线数仓与口径锁死** | Phase 1 (`T1.1` ~ `T1.4`) | MySQL `cpw_app` 18 张表及只读账号就绪；Hive/Spark 脚本与本地 ETL 落库完成；全口径核对锁死 | `reconcile_metrics.py` 全部断言通过（28,110 网格 / 5,000 有桩 / 56,708 桩 / 日充电量 2,465,487.6 kWh / 峰值负载率核对清单）；只读账号写操作被拒 |
| **M2：核心后端与流/预测三通道就绪** | Phase 2~4 (`T2.1` ~ `T4.2`) | P1 全套只读 API、P3 实时流与 SSE、P4 预测指标与预警引擎全部就绪 | 20+ REST 端点响应正常且热缓存 < 10ms；停流 > 8s 准确切为 `stale`；`R-OVERLOAD` (p0) 不可关闭；预测占位标识 `meta.placeholder=true` 显式输出 |
| **M3：智能问数与前端 P1~P4 全栈集成** | Phase 5~6 (`T5.1` ~ `T6.5`) | NL2SQL 六道校验引擎完备；Vue 3 + ECharts 5 完成 P1 大屏、P3/P4 底部面板与 P2 `/chat` 双向联动 | 9 类典型问题毫秒级命中，注入载荷 100% 拦截；三种分辨率下 P1 `scrollHeight <= innerHeight + 2`；P1⇄P2 URL 状态双向保留 |
| **M4：全链路测试与现场倒查验收** | Phase 7 (`T7.1` ~ `T7.3`) | 自动化单测、契约测试与 Playwright E2E 全绿；完成答辩现场三随机数字倒查与反向验证 | `pytest` 与 Playwright 全部通过、0 console 报错、5 块 Canvas 宽高非零；所有反向验证清单闭环 |

---

## 四、全量 WBS 任务拆分表（Phase 0 ~ Phase 7 · 共 8 阶段 26 项任务）

### Phase 0：工程初始化、配置基座与数据边界核验（2 项）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T0.1** | 初始化仓库骨架与配置体系 | 全仓库基座 / 通用（P1~P4） | 无 | 输入：`implementation_plan.md`；产出：`README.md`, `docs/TASK_BREAKDOWN.md`, `.env.example`, `.gitignore`, `docker-compose.yml`, `pytest.ini`, `backend/pyproject.toml`, `backend/requirements.txt`, `frontend/package.json`, `frontend/tsconfig.json`, `frontend/vite.config.ts` | 建立全套最简目录树与包占位符；配置外置化（严禁硬编码密码/Key）；配置本地与集群双环境开关及 Docker Compose profiles | 目录结构完整，`git status` 干净，敏感配置被 `.gitignore` 隔离，全部配置文件通过语法/Schema 校验 |
| **T0.2** | 原始数据路径适配与上海区界准备 | `data_pipeline/local_etl/` / P1~P4 基础 | `T0.1` | 输入：`RAW_DATA_DIR` 下 `ods/`、`dim/sh_grid_500m.csv`；产出：`data_pipeline/local_etl/path_resolver.py`, `data_pipeline/local_etl/build_shanghai_geojson.py`, `frontend/public/assets/shanghai.json` | 封装兼容 `ods/vehicle` `09-03`~`09-07` 双层嵌套目录（`dt=YYYYMMDD/dt=YYYYMMDD/`）的路径解析器；基于 `sh_grid_500m.csv` 多边形边界合并（dissolve）导出离线 16 区 GCJ-02 GeoJSON | 21 个 ODS CSV + 4 个 DIM CSV 100% 可定位；`shanghai.json` 含全部 16 区且在 ECharts 正确渲染 |

### Phase 1：离线数仓分层加工、口径锁死与服务库初始化（4 项 · 任务书第六部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T1.1** | MySQL `cpw_app` 18 张白名单表 DDL 与双账号 | `data_pipeline/mysql/` / P1~P4 服务库 | `T0.1` | 输入：数据字典与 P1~P4 接口契约；产出：`data_pipeline/mysql/01_schema_cpw_app.sql`, `02_create_readonly_user.sql` | 建立 DIM / ADS / RT / FORECAST 共 18 张白名单表、主键与联合索引；初始化 `rt_rule_config` 规则配置表；创建读写账号 `cpw_rw` 与仅具备 18 张表 `SELECT` 权限的 P2 问数只读账号 `cpw_ro` | 表结构覆盖 P1~P4 全部接口与问数白名单；只读账号 `cpw_ro` 执行 `DELETE`/`UPDATE`/`SHOW DATABASES` 被拒 |
| **T1.2** | Hive 4.1 四层数仓脚本 + Spark 导出 | `data_pipeline/hive/` / P1（集群标准路径） | `T0.2`, `T1.1` | 输入：Hive `cpw_ods` / `cpw_dim` 规范；产出：`data_pipeline/hive/01_create_ods_dim.sql`, `02_build_dwd.sql`, `03_build_dws_panel.sql`, `04_build_ads.sql`, `05_export_spark_jdbc.py` | 编写标准 `ODS→DWD→DWS→ADS` SQL（ORC+ZSTD、dt 分区、grid_id 16 桶、去重与 `dirty` 标记、桩侧 55→12 宽转长、0.5kW 三侧对账、5,000×96×7 骨架补全 `missing_15min`）与 Spark 3.5 JDBC 幂等 upsert 导出 | SQL 语法规范无误，支持按层幂等重跑，显式包含快照负载率 `÷96` 与以 `veh` 为需求项的修正版供需缺口公式 |
| **T1.3** | 本地全量复算 ETL 与 HBase 点查导出 | `data_pipeline/local_etl/`, `data_pipeline/hbase/` / P1 | `T0.2`, `T1.1` | 输入：`path_resolver.py`、4 个 DIM CSV、21 个 ODS CSV；产出：`data_pipeline/local_etl/build_all_tables.py`, `data_pipeline/hbase/create_tables.hbase`, `load_hbase.py` | 编写本地 Python 全量复算脚本将 7 天 ODS+DIM 加工落入本地 MySQL，并产出等价 `street_15min`/`street_daily`/`grid_latest` CSV；编写 HBase 16 区预分区（`01~16`）建表与 RowKey 加载/压测脚本 | 复算耗时可控、支持幂等重跑；HBase RowKey 满足 `区码\|街道\|reverse_dt\|slot`；单点查询 P99 可测 |
| **T1.4** | 全口径交叉核对与差异记录 | `data_pipeline/local_etl/` / P1 质量基线 | `T1.2`, `T1.3` | 输入：MySQL `cpw_app` 复算结果与原始 `ods/`/`dim/`；产出：`data_pipeline/local_etl/reconcile_metrics.py` 与《口径核对清单》 | 自动断言 28,110 网格、5,000 有桩 / 23,110 无桩、56,708 桩（正常 54,987 / 7,176,144 kW）、双口径容量差 2.83%、日充电量 2,465,487.6 kWh（全库=区=街道=KPI）、故障窗口 slot 69–80 缺测率、缺口评分 1,112 唯一值，并实测核对峰值负载率 `2.85%` vs `3.46%` 来源 | 所有核心断言 100% 通过并输出可复查的《口径核对清单》 |

### Phase 2：FastAPI 后端骨架与 P1 核心只读接口（3 项 · 任务书第二部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T2.1** | FastAPI 框架、中间件、双池与 TTL 缓存 | `backend/app/` / P1~P4 共用接口基座 | `T1.1` | 输入：`.env`、MySQL `cpw_app`；产出：`backend/app/main.py`, `config.py`, `db.py`, `cache.py`, `schemas/*.py`, `routers/health.py` | 实现分层配置（环境变量 > `.env` > 默认值）、`lifespan` 初始化 `cpw_rw`/`cpw_ro` 双连接池（`MAX_EXECUTION_TIME=10000`）与可选 HBase 客户端降级、统一 `{code, message, detail}` 错误体、`X-Request-Id`/`X-Elapsed-Ms` 响应头、60s/5s 进程内参数化 TTL 缓存、`/api/healthz` | `/docs` OpenAPI 文档正常生成，所有响应均带标准 `meta: {data_time, source, placeholder}` |
| **T2.2** | P1 概览、榜单、结构与质量接口 | `backend/app/routers/`, `services/` / P1 | `T1.4`, `T2.1` | 输入：MySQL `ads_*`、`dim_*`；产出：`routers/overview.py`, `routers/supply_quality.py`, 对应 `services/` | 实现 `/api/overview`（KPI + 16 区 + 7 日趋势）、`/api/pile/structure`（4 组数量占比 vs 容量占比）、`/api/supply/gap`（Top50 缺口 + 空闲桩 + 退化说明）、`/api/quality`（双口径/故障窗口/脏数据审计）、`/api/timeseries`（96 点双轴曲线，支持全市/区/街道三级下钻） | 与 `T1.4` 复算基准误差 < 0.01，热缓存响应 < 10 ms |
| **T2.3** | 空间热力、网格详情与街道点查接口 | `backend/app/routers/`, `services/` / P1 | `T1.3`, `T2.1` | 输入：MySQL `ads_grid_*`、`dim_grid`、HBase `cpw:*`（可选）；产出：`routers/geo.py`, `services/geo_service.py` | 实现 `/api/heatmap`（`slot=0` 全量 28,110 格快照 / `slot 1~96` 5,000 有桩格分时，支持 6+6 指标与区划聚合）、`/api/grid/{id}`（≥8 字段网格详情，快照负载率正确 `÷96÷capacity_kw`）、`/api/streets`（Top10 + 按区过滤）、`/api/street/{district}/{street}`（优先 HBase 前缀扫描，不可用时自动降级 MySQL） | 28,110 点全量热力接口响应 < 2s，网格单点查询 < 20ms，HBase 禁用/不可达时无报错平稳降级 |

### Phase 3：P3 实时流链路与实时后端接口（3 项 · 任务书第四部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T3.1** | 10 秒流生成器增强与 Flink 滚动窗口作业 | `realtime/` / P3 | `T0.2`, `T1.1` | 输入：`path_resolver.py`、课程 `gen_10s_stream.py` 逻辑；产出：`realtime/gen_10s_stream.py`, `flink_10s_aggregation.sql`, `flink_alert_job.py`, `rt_rule_config.csv` | 修复车侧 `09-03`~`09-07` 双层路径兼容并增加回放结束哨兵事件；编写 Flink 1.20 SQL（Kafka Source `cpw-vehicle`/`cpw-power`/`cpw-pile` → 事件时间 − 30s 水位线 → 15 分钟 `TUMBLE` 窗口、`AVG(charge_load)` + `SUM(veh/chg_veh)` → MySQL JDBC 幂等 upsert 至 `rt_grid_15min`）及三条规则告警写 `rt_alert` | `--dry-run` 自检通过双层路径；同一 `slot 69` 实时聚合值 `charge_load` / `veh` / `chg_veh` 与离线 `dws_panel` 一致 |
| **T3.2** | 语义等价重放器（本地无集群降级通道） | `realtime/` / P3 | `T1.1`, `T3.1` | 输入：`ods/` 与 `rt_rule_config.csv`；产出：`realtime/simulator.py` | 实现无 Kafka/Flink 时的同结构流式重放器（`source=flink-replay`），按真实节拍写入 `rt_grid_15min` 与 `rt_alert`，支持命令行随时启停以配合断流演练 | 启动即推进实时窗口与指标，停止后数据立刻冻结，表结构与集群 Flink 输出完全同构 |
| **T3.3** | P3 实时 API、SSE 推送与规则重算接口 | `backend/app/routers/`, `services/` / P3 | `T2.1`, `T3.1`, `T3.2` | 输入：MySQL `rt_grid_15min`、`rt_alert`、`rt_rule_config`；产出：`routers/realtime.py`, `services/realtime_service.py` | 实现 `/api/realtime/overview`（在服务层统一按 `REALTIME_STALE_THRESHOLD_SEC=8` 判定 `running`/`stale`/`waiting` 并附离线同窗口对比）、`/heatmap`、`/alerts`（列表 + `POST` 确认已读）、`/rules`（`PUT` 调整阈值触发告警重算；锁死 `p0` 规则 `R-OVERLOAD` 不可关闭/不可调）、`/state` 与 `/stream`（SSE） | 停流 > 8s 必切为 `stale`；修改 `R-CITY_PEAK`/`R-MISSING` (p1) 阈值后告警数实时变化；试图关闭 `R-OVERLOAD` 返回 400/422 拒绝 |

### Phase 4：P4 预测数据、误差带与预警引擎（2 项 · 任务书第五部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T4.1** | 基线指标复算与预测数据落库 | `forecast/` / P4 | `T1.3`, `T1.4` | 输入：MySQL `dws_panel`（5,000 有桩网格×96×7）；产出：`forecast/baseline.py`, `generate_placeholder.py`, `swin_moe_model.py` | 从真实 `dws_panel` 复算 `grid_slot_mean`、`lag96`、`global_mean` 基线及 WAPE/MAE/RMSE；按 479,872 行契约生成 `ads_forecast`、`ads_forecast_series`（96 点汇总）与 `ads_forecast_metrics`（含 `meta.placeholder=true` 标注及 Swin-MoE 51.77%/47.17% 对照）；提供 82 通道 `FeatureFusionSwinMoEForecast` PyTorch 骨架与标准回写入口 | 预测值非负截断，完整覆盖 5,000 有桩网格×96 时段，占位标志明确且可被真实推理结果平滑替换 |
| **T4.2** | 置信误差带与未来 4 时段预警接口 | `forecast/`, `backend/app/` / P4 | `T2.1`, `T4.1` | 输入：MySQL `ads_forecast*`、阈值配置；产出：`forecast/warning_engine.py`, `backend/app/routers/forecast.py`, `services/forecast_service.py` | 基于残差计算 `±1.96σ` / 5%–95% 置信误差带；实现过载风险（`pred_load > capacity × 0.9`）与排队风险（`pred_chg > pile_cnt × 0.8`）未来 4 时段预警引擎（阈值可动态配置重算）；实现 `/api/forecast`、`/forecast/metrics`、`/forecast/heatmap` 及预警阈值调整/确认接口 | 调高/调低 `FORECAST_OVERLOAD_RATIO`/`FORECAST_QUEUE_RATIO` 时，未来 4 时段预警等级与告警列表立即变化；异常时返回明确不可用状态而非旧值 |

### Phase 5：P2 智能问数引擎 NL2SQL（4 项 · 任务书第三部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T5.1** | 领域词典、槽位抽取与 18 表上下文检索 | `backend/app/nl2sql/` / P2 | `T1.1`, `T2.1` | 输入：16 区、226 街道及 18 张白名单表字典；产出：`nl2sql/lexicon.py`, `nl2sql/context.py` | 构建领域词典（16 区、226 街道、指标同义词、`17:45`/`18点→slot 72`、百分比小数化 `1%→0.01`、TopN 上限 20）；建立 18 张白名单表元数据 + 口径备注 + 轻量语义检索（按问句召回 Top 4~6 张相关表） | 精确命中全部区名与街道名，正确区分 `load_ratio` 比值与快照 `charge_load ÷ 96` 口径 |
| **T5.2** | 6 类意图模板主路径 + LLM 补充与降级 | `backend/app/nl2sql/` / P2 | `T5.1` | 输入：槽位与召回表上下文、`.env` LLM 配置；产出：`nl2sql/templates.py`, `nl2sql/llm.py` | 实现聚合/排名/筛选/时间/对比/跳转 6 类确定性参数化模板（毫秒级命中任务书全部核心示例问题）；接入 OpenAI 兼容 SDK 处理长尾复杂提问；模型超时/未配置 Key 时自动降级回规则模板并显式标注「未使用模型，按规则生成」 | 9 类典型问题毫秒级模板命中；断网或 `LLM_ENABLED=false` 时稳定降级不报错 |
| **T5.3** | `sqlglot` 六道 AST 校验闸门与安全执行 | `backend/app/nl2sql/` / P2 | `T5.2` | 输入：候选 SQL、`cpw_ro` 只读连接池；产出：`nl2sql/guard.py`, `nl2sql/engine.py` | 在 `sqlglot` AST 上执行六道检查：①单语句 ②仅 `SELECT` ③18 表白名单 ④列白名单 ⑤禁危险函数（`SLEEP`/`BENCHMARK` 等）/系统库（`INFORMATION_SCHEMA`）/笛卡尔积 ⑥非聚合查询自动补 `LIMIT 500`；走只读连接执行，10s 超时与并发限流保护 | 注入载荷（`' OR '1'='1`、`; DROP TABLE`、`SLEEP(5)`、`INFORMATION_SCHEMA`）100% 拦截且返回中文安全提示，不泄露堆栈 |
| **T5.4** | 自动选图、无幻觉结论与大屏 `link` 生成 | `backend/app/nl2sql/`, `routers/` / P2 | `T5.3` | 输入：SQL 执行 `rows`、抽取槽位；产出：`nl2sql/chart.py`, `routers/chat.py` | 根据结果列形态自动选择 `single` / `bar_horizontal` / `line` / `table`；模板句优先填空 + 仅引用 `rows` 中真实数字（LLM 润色未过数字一致性校验退回模板）；空结果如实提示「没有找到相关数据」；自动抽取 `{focus, street, slot, grid}` 联动链接与四级失败提示 | `POST /api/chat` 返回 `{sql, rows, chart_type, conclusion, link, trace}` 完整契约，SQL 可直接复制到 MySQL 客户端复跑 |

### Phase 6：前端工程实现（5 项 · P1 大屏 + P3/P4 面板 + P2 独立问数页）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T6.1** | 前端基座、状态管理、数据归一化与等比画布 | `frontend/` / P1~P4 前端底座 | `T0.1`, `T2.1` | 输入：后端接口契约、`vite.config.ts`；产出：`frontend/index.html`, `src/main.ts`, `router/`, `api/`, `stores/`, `views/DashboardView.vue` | 实现 `/` 与 `/chat` 路由及状态持久化（URL query + `localStorage`）；封装 `normOverview`/`normHeat`/`normTimeseries`/`normForecast` 归一化及接口失败离线回落计数；实现 P1 固定 1920×1080 画布 `transform: scale(min(w/1920, h/1080))` 五区布局 | 1920×1080 / 1366×768 / 2560×1440 下等比缩放、`scrollHeight <= innerHeight + 2`、无重排无裁切 |
| **T6.2** | P1 顶栏、KPI 条（带口径浮层）与左右六面板 | `frontend/src/components/` / P1 | `T2.2`, `T6.1` | 输入：`/api/overview`, `/pile/structure`, `/streets`, `/supply/gap`, `/quality`；产出：`components/dashboard/`（`TopBar`, `KpiStrip`, `DistrictRank`, `PileStructure`, `ChatEntryCard`）, `components/right/`（`StreetTop10`, `SupplyGapTable`, `DataQualityCard`） | 顶栏（标题/口径/数据时间/数据源状态/问数入口）；7 张 KPI 卡（`tabular-nums` 无裸浮点，每卡 `?` 浮层展示公式/换算/来源表）；左栏 16 区排名（>50%高度、非彩虹色）+ 桩型双 100% 堆叠横条（突出 ac 41.9% vs 2.3% 反差）+ 问数入口卡；右栏街道 Top10 + 供需匹配表 + 数据质量口径卡 | 各面板按内容分配高度，无裸浮点，口径浮层可随时展开查验 |
| **T6.3** | 中央空间一张图（主视觉三源同框）与底部时间轴/曲线 | `frontend/src/components/` / P1 | `T0.2`, `T2.3`, `T6.1` | 输入：`shanghai.json`, `/api/heatmap`, `/grid/{id}`, `/timeseries`；产出：`components/map/ShanghaiMap.vue`, `components/bottom/TimelinePlayer.vue`, `IntradayCurve.vue` | 加载离线 `shanghai.json`；28,110 网格散点（`animation: false`，p99 上限 + sqrt 连续冷→暖色带，零值不隐藏）↔ 区划 choropleth 切换；三源切换（实时/历史/预测同构）；0~96 时间轴（800ms/帧、LRU 8 帧缓存、下一帧未就绪原地等待不丢不堆）；点击网格弹 ≥8 字段详情；日内 96 点双轴曲线（标注 slot 69–80 故障红区） | 中部地图视觉占比 ≥ 中部宽 60%，切换指标保留缩放不重建底图，播放流畅无卡顿 |
| **T6.4** | P3 实时流面板与 P4 预测预警面板集成 | `frontend/src/components/bottom/` / P3 + P4 | `T3.3`, `T4.2`, `T6.1`, `T6.3` | 输入：`/api/realtime/*`, SSE `/stream`, `/api/forecast/*`；产出：`components/bottom/RealtimePanel.vue`, `ForecastPanel.vue` | P3：接入 SSE/轮询，展示实时指标、窗口起止与最后更新时间、离线同窗口对比、`running`/`stale`/`waiting` 三态灰显、告警确认定位与 p1 阈值调节弹窗；P4：预测 vs 实际双线 + 误差带 + WAPE/MAE/RMSE 与基线对比 + 未来 4 时段红/琥珀/绿/灰预警卡 + 阈值调参 + `placeholder` 标注 | 全部塞入底部 252px 区域且不溢出不滚动；点击任一告警可联动定位到地图网格与对应时段 |
| **T6.5** | P2 独立智能问数页与双向联动 | `frontend/src/views/`, `components/chat/` / P2 | `T5.4`, `T6.1` | 输入：`POST /api/chat`, `GET /api/chat/health`；产出：`views/ChatView.vue`, `components/chat/`（`MessageStream`, `QuickChips`, `ResultChart`, `SqlDrawer`, `LocateButton`） | 可滚动/适配窄屏的独立 `/chat` 页（支持 `/chat?q=问题` 直达）；左对话区（消息流 + ≥3 快捷问题芯片 + ≥10 轮 `localStorage` 历史回溯与清空）；右结果区（4 种自动选图渲染 + 一句结论 + 可展开 SQL 与 trace 耗时/路径 + 「定位到大屏」/「收藏」）；返回 `/` 后原 P1 状态完整保留 | 点击「定位到大屏」精确聚焦对应区/街道/时段/网格；从 P1 进出 P2 状态 100% 保留 |

### Phase 7：全链路联调、自动化测试与反向验收（3 项 · 任务书第七部分）

| 任务 ID | 任务名称 | 所属模块 / P1~P4 归属 | 前置依赖 | 核心输入 / 产出文件 | 关键工作内容 | 验收标准 |
|---|---|---|---|---|---|---|
| **T7.1** | 后端契约与 NL2SQL 安全自动化测试 | `tests/` / P1~P4 后端质量 | `T2.3`, `T3.3`, `T4.2`, `T5.4` | 输入：运行中的后端与测试数据库；产出：`tests/test_reconcile.py`, `tests/smoke_api.py`, `tests/test_nl2sql_engine.py`, `tests/test_realtime_and_forecast.py` | 覆盖离线口径一致性断言、20+ 接口状态与数值断言、9+ 问数示例、SQL 注入与六道 AST 闸门负面用例、8s 断流与 p0/p1 规则约束、P4 预警阈值联动 | 全部 `pytest` 用例 100% 通过 |
| **T7.2** | Playwright 端到端可视化与交互验收 | `tests/e2e/` / P1~P4 全栈体验 | `T6.4`, `T6.5`, `T7.1` | 输入：运行中的前后端全栈；产出：`tests/e2e/test_dashboard_e2e.py` | 自动检查 `1920×1080` / `1366×768` / `2560×1440` 零滚动、5 块 Canvas 宽高均非零、`console`/`pageerror` 为空、三源切换、P2 逐条提问出图与跳回 P1 高亮联动 | E2E 脚本全绿，无任何控制台报错或白屏 |
| **T7.3** | 交付文档与现场答辩倒查演练 | `README.md`, 验收手册 / 全项目交付 | `T7.2` | 输入：全部产出与测试结果；产出：更新后的 `README.md` 启动指南、数据倒查手册与验收检查表 | 整理一键启动流程、数据倒查手册（任意大屏/问数数字 → 接口 → MySQL/Hive 表名与分区），完成任务书第七部分全部反向验证 | 满足随机 3 个数字现场倒查溯源与全部反向验证硬性红线 |

---

## 五、已知环境风险、数据口径差异与避坑清单

以下风险点已由实测原始目录与任务书交叉比对确认，**所有后续阶段开发必须严格遵循处置规范**：

| 编号 | 风险 / 口径陷阱 | 实测情况描述 | 强制工程处置规范 |
|---|---|---|---|
| **R1** | **原始数据外部依赖与当前骨架状态** | `d:\EVcharging` 当前仅为最简工程骨架；课程原始 3.45 GB 数据位于工作区外的 `d:\GP\电力系统数据分析综合实践` | 通过 `.env` 中的 `RAW_DATA_DIR=d:/GP/电力系统数据分析综合实践` 外部挂载引用，严禁将原始大文件或临时缓存提交入库（由 `.gitignore` 隔离） |
| **R2** | **车侧 ODS 目录双层嵌套陷阱** | 实测 `ods/vehicle/` 中 `dt=20260901` 与 `dt=20260902` 为单层目录，而 `dt=20260903` 至 `dt=20260907` 全部为**双层嵌套**（例如 `ods/vehicle/dt=20260907/dt=20260907/vehicle_15min.csv`）；原课程 `gen_10s_stream.py` 按单层拼接会报 `FileNotFoundError` | `T0.2` 的 `path_resolver.py` 与 `T3.1` 的 `gen_10s_stream.py` 必须同时探测单层与 `dt=YYYYMMDD/dt=YYYYMMDD/` 双层路径，优先适配不强改原始目录 |
| **R3** | **三项缺失配套资源处置** | 本地实测缺失：① `01-数据/hbase/`（4 张导出 CSV）；② `shanghai.json`（16 区界 GeoJSON）；③ `fusion.zip`（PyTorch Swin-MoE 权重） | ① `hbase/` 由 `T1.3` 离线 ETL 复算导出；② `shanghai.json` 由 `T0.2` 基于 `dim/sh_grid_500m.csv` 边界 dissolve 自动生成；③ `fusion.zip` 按任务书 §5.4 约定在 `T4.1` 生成规范 `ads_forecast*` 占位数据并显式声明 `meta.placeholder = true` |
| **R4** | **峰值负载率 `2.85%` vs `3.46%` 差异** | 任务书 §2.2 与 PPT 写 09-07 峰值为 `2.85%`（slot 72 的 `204,551 kW ÷ 7,176,144 kW`），而 `00-数据部分.md` §5.1 写 `3.46%` 且七日表写 09-07 峰值 `284,247.3 kW` | 必须在 `T1.4` `reconcile_metrics.py` 中对全量 `power_15min.csv` 与 `charge_15min.csv` 实测复算，锁定唯一主口径并在 `T6.2` 数据质量卡片中显式说明来源差异 |
| **R5** | **规则 ID 命名分歧** | `rt_rule_config.csv` 与 PPT 使用 `R-CITY_PEAK`（下划线），而任务书表格偶见 `R-CITY-PEAK`（连字符） | 全工程代码、DDL、SQL 查询与前后端契约统一以 `rt_rule_config.csv` 为准，即 **`R-CITY_PEAK`**（下划线） |
| **R6** | **`grid_latest.charge_load` 换算与缺口评分退化** | ① `grid_latest.charge_load` 为日内 **96 时段之和**，直接除以容量会放大 96 倍；② 若用充电车 `chg` 作缺口需求项，23,110 个无桩网格将全部退化为 `25.0` 分 | ① 计算快照负载率时**必须先 `÷ 96` 再 `÷ capacity_kw`**（覆盖 ETL、后端接口、NL2SQL 词典与前端浮层口径）；② 供需缺口评分**必须使用修正公式**，以车流 `veh` 作为需求项 |

---

## 六、架构双模适配与决策边界

系统在底层统一遵循 **“核心契约完全一致（同一套 MySQL 18 表结构、REST/SSE Schema 与 NL2SQL 校验链路）+ 存储/流引擎双模适配”** 原则，通过 `.env` 环境变量实现零代码改动的双模切换：

| 切换维度 | `.env` 控制变量 | `local`（本地直跑 / Docker 联调模式） | `cluster`（课程 Hadoop/Hive/HBase/Kafka/Flink 集群模式） |
|---|---|---|---|
| **总体运行模式 & 离线加工** | `RUN_MODE` | `RUN_MODE=local`：通过 `data_pipeline/local_etl/build_all_tables.py` 直接读取 `RAW_DATA_DIR` 复算并写入本地 MySQL 8.0 | `RUN_MODE=cluster`：通过 `data_pipeline/hive/01~04.sql`（Hive 4.1 on Tez）与 `05_export_spark_jdbc.py`（Spark 3.5）批量导出至 MySQL 与 HBase |
| **HBase 在线点查** | `HBASE_ENABLED` | `HBASE_ENABLED=false`（默认降级至 MySQL）；或通过 `docker compose --profile hbase` 启动本地 Thrift `9090` 测试 | `HBASE_ENABLED=true`：连接集群 HBase 2.6.6 Thrift (`HBASE_THRIFT_HOST:9090`) 执行街道 96 点毫秒级前缀扫描与网格快照点查 |
| **P3 实时流通道** | `REALTIME_SOURCE_MODE` | `REALTIME_SOURCE_MODE=replay`：由 `realtime/simulator.py` 按真实节拍写 `rt_grid_15min` / `rt_alert`（`source=flink-replay`）；或用 `--profile realtime` 拉起单机 Kafka KRaft + Flink 1.20 | `REALTIME_SOURCE_MODE=kafka_flink`：由 `gen_10s_stream.py` 推入课程集群 Kafka 4.1（`cpw-vehicle` / `cpw-power` / `cpw-pile`），Flink 1.20 滚动窗口作业写入 MySQL |
| **P2 智能问数 LLM** | `LLM_ENABLED` | `LLM_ENABLED=false`：仅使用确定性 6 类意图参数化模板主路径，零外网调用、毫秒级响应 | `LLM_ENABLED=true`：模板未命中时调用 `.env` 配置的 OpenAI 兼容接口（`LLM_BASE_URL` / `LLM_API_KEY`），超时/异常仍自动退回规则模板 |
| **P4 预测模型通道** | `FORECAST_MODE` | `FORECAST_MODE=placeholder`：使用按任务书契约生成的 `ads_forecast*` 占位数据，API 与页面显式声明 `meta.placeholder=true` | `FORECAST_MODE=swin_moe`：加载 `swin_moe_model.py`（PyTorch 82 通道融合推理）覆盖写回 `ads_forecast*` 并切换为真实推理声明 |
