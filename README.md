# 上海市车桩网充电服务运行监测大屏（P1~P4）

> **项目定位**：面向不熟悉 SQL 的上海市充电设施管理、调度与规划人员，构建集 **离线全景监测（P1）**、**Agent 智能问数（P2）**、**秒级实时流监控（P3）** 与 **提前 15 分钟负荷预测预警（P4）** 于一体的 **可追溯、可验证、三源同框** 车桩网数据监测与决策平台。  
> **团队分工模式**：三人小组并行工程——**成员 A（前端）** · **成员 B（模型训练与预测接口）** · **成员 C（Agent 编排与问数接口）** · **三人共建（公共底座）**。完整协作流程见 [`开发与协作指南.md`](开发与协作指南.md)。

---

## 一、项目概述与核心交付

### 1.1 数据规模（2026-09-01 ~ 2026-09-07）
- **空间覆盖**：**28,110** 个 500m × 500m 陆域网格（16 个行政区、226 个街道），其中 **5,000** 个有桩网格承载全部充电负荷，23,110 个无桩网格负荷恒为 0。
- **充换电设施**：**11,401** 座充电站、**56,708** 根充电桩（正常 54,987 根），额定总容量 **7,176,144 kW**（正常口径 6,972,965 kW，差 2.83%）。
- **三侧数据源（约 3.54 GB）**：通过根目录 `01-数据/` 目录联接挂载自 `D:\GP\电力系统数据分析综合实践\01-数据`，含车侧（3,615 万行/周）、桩侧（55 列宽表）与网侧（9 列）及 4 张静态维表。

### 1.2 P1~P4 四大必做交付
- **P1 监测大屏（`/`，成员 A + 公共底座）**：1920×1080 单屏零滚动五区布局，7 张带 `?` 口径浮层 KPI 卡、28,110 散点 ↔ 16 区划地图及「实时 / 历史 / 预测」三源同框。
- **P2 智能问数页（`/chat`，成员 C + 成员 A）**：独立全屏对话页，中文问句经词典槽位 → 6 类模板主路径 / LLM 补充 → `sqlglot` 六道 AST 校验 → MySQL 只读账号 `cpw_ro` 执行 → 自动选图、无幻觉结论与「定位到大屏」URL 双向联动。
- **P3 实时流监控（P1 底部，公共底座 + 成员 A）**：10 秒流 → Kafka 4.1 → Flink 1.20 15 分钟滚动窗口（30s 水位线）→ `rt_grid_15min` / `rt_alert` → SSE 推送与离线并排对比；超 **8 秒** 自动切换 `stale` 断流灰显。
- **P4 负荷预测与预警（P1 底部，成员 B + 成员 A）**：面向 5,000 有桩网格提前 15 分钟预测 `charge_load`，提供基线复算、82 通道 Swin-MoE 训练/推理（支持 `meta.placeholder=true` 规范占位平滑替换）、置信误差带及未来 4 时段过载/排队动态预警。

---

## 二、目录结构与三人所有权视图

```text
d:\EVcharging/
├── 任务书.md                              # [资料] 课程项目任务书原文
├── 01-数据/                               # [挂载] 目录联接 -> D:\GP\电力系统数据分析综合实践\01-数据（已 .gitignore 隔离）
├── realtime/                              # [共建] 课程 10s 流生成器、Flink SQL、rt_rule_config.csv 与本地重放器 simulator.py
├── 开发与协作指南.md                       # [共建] 三人职责矩阵、Git 分支/PR 规范与 Day-1 起步指南
├── README.md                              # [共建] 项目总览、架构与自检入口
├── .env.example                           # [共建] 环境变量模板（默认 RAW_DATA_DIR=./01-数据，无真实密钥）
├── .gitignore                             # [共建] 隔离 01-数据/、.env、训练权重、缓存与构建产物
├── docker-compose.yml                     # [共建] 本地 MySQL 8.0 + 可选 Kafka/Flink/HBase profiles
├── pytest.ini                             # [共建] 根目录统一测试配置
├── docs/                                  # [共建] 并行开发唯一事实源文档
│   ├── api-contract.md                    # P1~P4 REST + SSE + /api/chat 完整接口契约
│   ├── metric-definitions.md              # 全口径公式、量纲换算与 6 大已知避坑规范
│   ├── decisions.md                       # 架构与分工 ADR 决策记录
│   └── TASK_BREAKDOWN.md                  # Phase 0~7（26 项任务）三人协作 WBS 拆解
├── frontend/                              # [# A · 前端] Vue 3.5 + TS 5.6 + Pinia + Router + ECharts 5.5
│   ├── index.html / package.json / tsconfig.json / vite.config.ts
│   ├── public/assets/                     # 离线上海 16 区 shanghai.json 落盘位
│   └── src/
│       ├── main.ts / App.vue / vite-env.d.ts
│       ├── router/index.ts                # / (P1 大屏) 与 /chat (P2 问数) 路由
│       ├── api/client.ts                  # 统一 REST/SSE 客户端
│       ├── stores/dashboard.ts            # 全局联动状态与 URL/localStorage 持久化
│       ├── views/{DashboardView,ChatView}.vue
│       └── components/{dashboard,map,right,bottom,chat}/
├── training/                              # [# B · 模型训练] P4 离线训练、基线、占位生成与预警规则
│   ├── README.md                          # B 角色训练与时间切分说明
│   ├── baseline.py                        # WAPE/MAE/RMSE 计算与三条基线复算入口
│   ├── swin_moe_model.py                  # 82 通道 FeatureFusionSwinMoEForecast 配置与训练/推理入口
│   ├── generate_placeholder.py            # 规范占位数据生成入口（meta.placeholder=true）
│   └── warning_engine.py                  # 未来 4 时段过载/排队预警规则判定引擎
├── backend/
│   ├── pyproject.toml / requirements.txt  # 核心依赖 + [etl]/[hbase]/[forecast]/[dev] 可选扩展组
│   └── app/
│       ├── main.py                        # [共建] FastAPI 工厂、CORS、X-Request-Id/X-Elapsed-Ms 与统一错误体
│       ├── config.py                      # [共建] 分层配置（自动兼容 ./01-数据）
│       ├── db.py / cache.py               # [共建] 双连接池骨架 + 线程安全参数化 TTL 缓存
│       ├── schemas/common.py              # [共建] Meta / ErrorResponse / ApiResponse / HealthData
│       ├── api/
│       │   ├── router.py                  # [共建] 公共总路由注册（聚合 history/realtime/forecast/chat）
│       │   └── v1/
│       │       ├── health.py              # [共建] GET /api/healthz
│       │       ├── history.py             # [共建] P1 概览/热力/网格/街道/供需/质量/曲线
│       │       ├── realtime.py            # [共建] P3 实时概览/热力/告警/规则/SSE
│       │       ├── forecast.py            # [# B] P4 预测曲线/指标/热力/预警规则
│       │       └── chat.py                # [# C] P2 POST /api/chat 与 GET /api/chat/health
│       ├── data_sources/                  # [共建] path_resolver.py（兼容车侧双层目录）+ MySQL/HBase 仓储骨架
│       ├── services/
│       │   ├── history/                   # [共建] P1 业务服务层
│       │   ├── realtime/                  # [共建] P3 实时服务与 8s 断流语义判定
│       │   └── forecast/                  # [# B] P4 预测与预警业务服务层
│       └── agents/                        # [# C · Agent 编排] P2 智能问数引擎
│           ├── orchestrator.py            # Agent 编排总控与 ChatRequest/ChatResponse 契约
│           ├── lexicon.py                 # 16 区/226 街道/时段/百分比领域词典与槽位抽取
│           ├── context.py                 # 18 表白名单 Schema 检索上下文
│           ├── templates.py               # 6 类高频意图确定性参数化模板主路径
│           ├── llm.py                     # OpenAI 兼容 LLM 适配与超时降级
│           ├── guard.py                   # 18 表白名单 + sqlglot 六道 AST 安全校验闸门
│           └── chart.py                   # 自动选图规则 + P2→P1 联动 link 构建
├── infra/                                 # [共建] 本地离线 ETL (`infra/etl/`) 与运维脚本 (`infra/scripts/`)
├── sql/                                   # [共建] 数仓与服务库脚本 (`sql/{mysql,hive,hbase}/`)
└── tests/                                 # [共建] 框架冒烟测试 (`test_framework_smoke.py`) 与 E2E 目录
```

---

## 三、双模配置与安全红线

- **环境模板**：复制 `.env.example` 为 `.env` 后填入本地密码与可选 LLM Key（**严禁提交 `.env` 与任何真实密钥**）。
- **双模零改代码切换**：
  - `RUN_MODE`：`local`（本地 Python ETL） / `cluster`（Hive 4.1 + Spark 3.5）
  - `HBASE_ENABLED`：`false`（自动降级 MySQL） / `true`（HBase 2.6.6 Thrift）
  - `REALTIME_SOURCE_MODE`：`replay`（`realtime/simulator.py`） / `kafka_flink`（Kafka 4.1 + Flink 1.20）
  - `FORECAST_MODE`：`placeholder`（规范占位） / `swin_moe`（PyTorch 推理）
  - `LLM_ENABLED`：`false`（纯规则模板） / `true`（OpenAI 兼容模型 + 规则降级）
- **问数权限隔离**：P2 强制使用仅具备 18 张白名单表 `SELECT` 权限的 `cpw_ro` 账号，并经 6 道 AST 检查 + 10s 超时 + `LIMIT 500` 防护。

---

## 四、立即可运行的框架自检与启动命令

### 4.1 离线框架冒烟验证（无需启动 Docker / MySQL）
```powershell
# 1) 运行框架与数据路径冒烟测试（验证 21 ODS + 4 DIM、TTL 缓存、FastAPI /api/healthz、B/C 契约、Git 隔离）
python -m unittest discover -s tests -v

# 2) 校验 Docker Compose 默认及全量 profile 配置
docker compose -f docker-compose.yml --profile all config -q

# 3) 校验 01-数据/ 已被 .gitignore 严格屏蔽
git check-ignore -v "01-数据"
```

### 4.2 本地开发服务启动（完整步骤见 `开发与协作指南.md`）
```powershell
# 启动本地 MySQL（按需追加 --profile realtime 或 --profile hbase）
docker compose up -d mysql

# 启动 FastAPI（访问 http://127.0.0.1:8000/docs 与 /api/healthz）
uvicorn app.main:app --app-dir backend --reload --port 8000

# 启动 Vue 3 前端（访问 http://127.0.0.1:5173）
cd frontend; npm install; npm run dev
```
