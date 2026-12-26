# 架构与协作决策记录 (`decisions.md`)

> 记录项目关键技术与协作决策（ADR 格式），确保三人团队理解每项约定的背景、取舍与变更条件。

---

## ADR-01：三人垂直分工 + 公共底座共建
- **决策**：采用「A 前端（`frontend/`）+ B 模型训练与预测接口（`training/` + `services/forecast/` + `api/v1/forecast.py`）+ C Agent 编排与问数接口（`agents/` + `api/v1/chat.py`）+ 三人共建公共底座」的目录切分。
- **原因**：既完全贴合小组成员各自专长，又让 B、C 各自闭环负责自己的后端路由与业务服务，避免三个人同时高频改动同一个文件；公共接口与表结构通过 `docs/api-contract.md` 提前冻结。
- **影响**：公共路由注册中心 `backend/app/api/router.py` 已预先挂载全部 5 个子路由模块，日常开发几乎零冲突。

## ADR-02：3.54 GB 原始数据采用目录联接挂载 + Git 隔离
- **决策**：`任务书.md` 与 `realtime/`（共约 0.13 MB）直接纳入仓库；3.54 GB 的 `01-数据/` 通过 Windows 目录联接（`mklink /J`）挂载至根目录 `01-数据/`，并在 `.gitignore` 中严格忽略 `01-数据/`。
- **原因**：所有本地脚本与 `.env.example`（`RAW_DATA_DIR=./01-数据`）获得统一相对路径体验，同时不重复消耗 3.54 GB 磁盘空间、彻底杜绝误提交大文件到 Git。

## ADR-03：底层存储与计算采用 `.env` 双模切换（`local` / `cluster`）
- **决策**：统一锁定 MySQL `cpw_app` 18 张白名单表与 FastAPI REST/SSE 契约；底层按 `.env` 开关平滑切换 `RUN_MODE`（本地 Python ETL vs Hive/Spark）、`HBASE_ENABLED`（降级 MySQL vs HBase Thrift）、`REALTIME_SOURCE_MODE`（`simulator.py` 重放 vs Kafka+Flink）、`FORECAST_MODE`（规范占位 vs PyTorch Swin-MoE）与 `LLM_ENABLED`（纯规则模板 vs OpenAI 兼容 LLM）。
- **原因**：成员 A/B/C 平时在笔记本即可独立跑通完整链路，上课程集群验收时零业务代码改动。

## ADR-04：P2 智能问数采用「词典 + 模板主路径 + LLM 补充 + `sqlglot` 六道 AST 闸门」
- **决策**：高频 6 类意图优先走确定性参数化模板（毫秒级、零幻觉），长尾问题才调用 LLM，所有 SQL 必须过 `sqlglot` 六道 AST 检查并经仅具 18 表 `SELECT` 权限的 `cpw_ro` 账号执行（10s 超时 + `LIMIT 500`）。
- **原因**：杜绝 SQL 注入、系统库探测与大模型数字编造，并保证断网/无 API Key 时平稳降级。

## ADR-05：P4 预测保持“可平滑替换的规范占位”契约
- **决策**：在无 `fusion.zip` 真实权重阶段，B 产出的占位数据必须与真实 Swin-MoE 推理落盘使用完全一致的表结构（`ads_forecast` 479,872 行等），并在接口与界面显式标注 `meta.placeholder = true`。
- **原因**：前端与预警引擎无需等待 GPU 训练完成即可提前联调，真模型训完后只需覆盖写表并切 `FORECAST_MODE=swin_moe`。

## ADR-06：前端采用 Vite + Vue 3 + TypeScript 纯离线静态构建
- **决策**：使用 Vite 6 + Vue 3.5 + TypeScript 5.6 + Pinia + Vue Router + ECharts 5.5 工程化开发，打包产物纯静态且地图边界使用离线 `frontend/public/assets/shanghai.json`（GCJ-02），不依赖外网瓦片与 CDN；P1 固定 1920×1080 画布 `transform: scale()` 零滚动缩放。
- **原因**：兼顾模块化组件协作（A 易拆分维护）与课程离线/内网交付约束。
