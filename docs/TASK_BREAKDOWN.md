# 上海市车桩网充电服务运行监测大屏（P1~P4）三人协作任务拆分 (`TASK_BREAKDOWN.md`)

> **文档定位**：结合课程 `任务书.md` 与三人小组分工方案（**A 前端 / B 模型训练与预测 / C Agent 编排与问数 + 共建公共底座**）编制的 8 阶段 26 项子任务清单（`T0.1` ~ `T7.3`）。  
> **当前仓库状态**：已完成 **M0 三人协作框架重构与可启动最小骨架**（含 `01-数据/` 联接、可实测 `path_resolver.py`、FastAPI 公共路由与健康检查、Vue 3 路由画布骨架、B/C 接口契约与冒烟测试）。

---

## 一、三人角色与 P1~P4 交付映射

| 负责方 | 核心交付 | 主要工作目录 | 依赖契约 |
|---|---|---|---|
| **三人共建 · 公共底座** | 离线数仓与本地 ETL、MySQL 18 表 DDL & 双账号、P1 历史接口、P3 实时流链路与接口、自动化验收 | `infra/`, `sql/`, `realtime/`, `backend/app/{main,config,db,cache,schemas,api/router,api/v1/{health,history,realtime},data_sources,services/{history,realtime}}`, `docs/`, `tests/` | `docs/metric-definitions.md` |
| **成员 A · 前端** | P1 1920×1080 零滚动大屏（`/`）、地图三源同框、P3/P4 底部面板、P2 独立问数页（`/chat`）与双向联动 | `frontend/` | `docs/api-contract.md` |
| **成员 B · 模型训练** | P4 基线复算、82 通道 Swin-MoE 建模/推理、规范占位生成、置信误差带、未来 4 时段预警引擎与 `/api/forecast*` 接口 | `training/`, `backend/app/services/forecast/`, `backend/app/api/v1/forecast.py` | `docs/api-contract.md` §四 |
| **成员 C · Agent 编排** | P2 领域词典槽位、18 表检索上下文、6 类参数化模板 + LLM 补充、`sqlglot` 六道 AST 校验、自动选图、无幻觉结论与 `/api/chat` 接口 | `backend/app/agents/`, `backend/app/api/v1/chat.py` | `docs/api-contract.md` §五 |

---

## 二、阶段并行依赖图与里程碑

```mermaid
flowchart LR
    P0["Phase 0: 框架重构与数据适配 (共建 T0.1~T0.2)"] --> P1["Phase 1: 离线数仓与口径锁死 (共建 T1.1~T1.4)"]
    P1 --> P2["Phase 2: P1 后端历史接口 (共建 T2.1~T2.3)"]
    P1 --> P3["Phase 3: P3 实时流与接口 (共建 T3.1~T3.3)"]
    P1 --> P4["Phase 4: P4 训练与预测接口 (角色B T4.1~T4.2)"]
    P2 --> P5["Phase 5: P2 Agent 编排引擎 (角色C T5.1~T5.4)"]
    P2 --> P6A["Phase 6A: P1 大屏与地图 (角色A T6.1~T6.3)"]
    P3 --> P6B["Phase 6B: P3/P4 底部面板 (角色A T6.4)"]
    P4 --> P6B
    P5 --> P6C["Phase 6C: P2 问数页与联动 (角色A T6.5)"]
    P6A --> P6B
    P6A --> P6C
    P6B --> P7["Phase 7: 全链路联调与反向验收 (全员 T7.1~T7.3)"]
    P6C --> P7
```

| 里程碑 | 覆盖阶段 | 退出门禁（Exit Gate） |
|---|---|---|
| **M0：三人骨架与数据就绪** | Phase 0 (`T0.1`~`T0.2`) | 目录与契约文档就绪；21 ODS + 4 DIM 100% 定位；`shanghai.json` 含 16 区；冒烟测试全绿 |
| **M1：离线数仓与口径锁死** | Phase 1 (`T1.1`~`T1.4`) | MySQL 18 表与 `cpw_ro` 就绪；`reconcile_metrics.py` 断言全库=区=街道=KPI=`2,465,487.6 kWh` |
| **M2：后端三通道并行就绪** | Phase 2~4 (`T2.1`~`T4.2`) | 公共 P1/P3 + 角色 B P4 全部 20+ 端点就绪；8s 断流切 `stale`；`R-OVERLOAD` p0 不可关闭 |
| **M3：Agent 问数与全栈集成** | Phase 5~6 (`T5.1`~`T6.5`) | 角色 C 9 类问句毫秒命中且防注入 100%；角色 A 三分辨率零滚动且 P1⇄P2 双向联动保态 |
| **M4：自动化测试与答辩验收** | Phase 7 (`T7.1`~`T7.3`) | `pytest` + Playwright 5 Canvas 非零全绿；满足随机 3 数现场倒查与全部反向验证 |

---

## 三、全量 WBS 任务拆分表（Phase 0 ~ Phase 7 · 26 项任务）

### Phase 0：工程骨架与数据边界核验（2 项 · 公共底座共建）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T0.1** | 三人协作框架、契约文档与最小可启动骨架 | 共建（已完成） | 无 | `开发与协作指南.md`, `docs/{api-contract,metric-definitions,decisions,TASK_BREAKDOWN}.md`, `README.md`, `01-数据/` 联接, `backend/app/main.py`, `frontend/src/*`, `training/*`, `backend/app/agents/*` | `python -m unittest discover -s tests -v` 全绿，`01-数据/` 被 `.gitignore` 忽略 |
| **T0.2** | 双层路径适配封装与离线 16 区 GeoJSON 生成 | 共建 + A | `T0.1` | `backend/app/data_sources/path_resolver.py`（已完成）, `infra/etl/build_shanghai_geojson.py`, `frontend/public/assets/shanghai.json` | 21 ODS + 4 DIM 100% 定位；`shanghai.json` 含全部 16 区且在 ECharts 正确渲染 |

### Phase 1：离线数仓分层加工与服务库初始化（4 项 · 公共底座共建）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T1.1** | MySQL `cpw_app` 18 张白名单表 DDL 与双账号 | 共建 | `T0.1` | `sql/mysql/01_schema_cpw_app.sql`, `02_create_readonly_user.sql` | 覆盖 18 张白名单表与联合索引；`cpw_ro` 写操作与 `SHOW DATABASES` 被拒 |
| **T1.2** | Hive 4.1 四层数仓 SQL + Spark 导出脚本 | 共建 | `T0.2`, `T1.1` | `sql/hive/01~04.sql`, `05_export_spark_jdbc.py` | 含 ORC+ZSTD、`dt` 分区、16 桶、宽转长、0.5kW 对账、5,000×96×7 骨架与口径修正 |
| **T1.3** | 本地全量复算 ETL 与 HBase 建表加载脚本 | 共建 | `T0.2`, `T1.1` | `infra/etl/build_all_tables.py`, `sql/hbase/create_tables.hbase`, `load_hbase.py` | 7 天 ODS+DIM 幂等落入本地 MySQL；HBase 16 区预分区 RowKey 规范 |
| **T1.4** | 全口径交叉核对与差异锁定 | 共建 | `T1.2`, `T1.3` | `infra/etl/reconcile_metrics.py` | 断言 28,110 格 / 5,000 有桩 / 56,708 桩 / 2.83% 容量差 / `2,465,487.6 kWh` / 锁死 `2.85%` vs `3.46%` 来源 |

### Phase 2：FastAPI 底座完善与 P1 历史只读接口（3 项 · 公共底座共建）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T2.1** | 接入真实 MySQL 双连接池与可选 HBase 降级 | 共建 | `T1.1` | `backend/app/db.py`, `data_sources/{mysql_repo,hbase_repo}.py` | 双池 `MAX_EXECUTION_TIME=10000ms` 正常读写；HBase 禁用时零报错降级 MySQL |
| **T2.2** | P1 概览、桩型、供需缺口、质量与 96 点曲线接口 | 共建 | `T1.4`, `T2.1` | `backend/app/api/v1/history.py`, `services/history/` | 与 `T1.4` 基准误差 `< 0.01`，热缓存响应 `< 10 ms` |
| **T2.3** | 28,110 格热力、网格详情与街道点查接口 | 共建 | `T1.3`, `T2.1` | `backend/app/api/v1/history.py`, `services/history/` | 全量热力 `< 2s`，单网格详情含 ≥8 字段且负载率 `÷96` 正确 |

### Phase 3：P3 实时流链路与实时后端接口（3 项 · 公共底座共建）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T3.1** | 10 秒流双层路径兼容增强与 Flink 1.20 窗口作业 | 共建 | `T0.2`, `T1.1` | `realtime/gen_10s_stream.py`, `flink_10s_aggregation.sql`, `flink_alert_job.py` | `--dry-run` 兼容 09-03~09-07 双层路径；slot 69 实时聚合与离线一致 |
| **T3.2** | 本地语义等价重放器（无集群降级通道） | 共建 | `T1.1`, `T3.1` | `realtime/simulator.py` | 启动即写 `rt_grid_15min`/`rt_alert`（`source=flink-replay`），停止即冻结供测断流 |
| **T3.3** | P3 实时 API、SSE 推送、8s 断流与规则重算接口 | 共建 | `T2.1`, `T3.2` | `backend/app/api/v1/realtime.py`, `services/realtime/` | 停流 `>8s` 切 `stale`；改 `R-CITY_PEAK`/`R-MISSING` 实时重算；禁关 `R-OVERLOAD` (p0) |

### Phase 4：P4 模型训练、占位预测与预警接口（2 项 · 成员 B 负责）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T4.1** | 基线指标复算、占位预测落库与 Swin-MoE 82 通道模型 | **成员 B** | `T1.3`, `T1.4` | `training/{baseline,generate_placeholder,swin_moe_model}.py` | 非负截断覆盖 5,000 有桩格×96 时段；`ads_forecast` 479,872 行落库且 `placeholder` 标识准确；提供完整可训练 Swin-MoE |
| **T4.2** | 置信误差带、未来 4 时段预警引擎与 `/api/forecast*` 接口 | **成员 B** | `T2.1`, `T4.1` | `training/warning_engine.py`, `backend/app/services/forecast/`, `api/v1/forecast.py` | 调整过载(`0.9`)/排队(`0.8`)阈值后预警等级与告警列表立即重算；异常时返回明确不可用状态 |

### Phase 5：P2 Agent 编排与安全 NL2SQL 引擎（4 项 · 成员 C 负责）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T5.1** | 领域词典（16 区/226 街道/指标/时段）与 18 表语义检索 | **成员 C** | `T1.1`, `T2.1` | `backend/app/agents/{lexicon,context}.py` | 精确命中全部区/街道；`18点`/`17:45`→`slot 72`、`1%`→`0.01`、TopN≤20 |
| **T5.2** | 6 类意图参数化模板主路径 + OpenAI 兼容 LLM 与降级 | **成员 C** | `T5.1` | `backend/app/agents/{templates,llm}.py` | 9 类典型示例毫秒级模板命中；断网/无 Key 自动降级并标注「未使用模型，按规则生成」 |
| **T5.3** | `sqlglot` 六道 AST 安全校验闸门与 `cpw_ro` 参数化执行 | **成员 C** | `T5.2` | `backend/app/agents/{guard,orchestrator}.py` | 注入载荷（`' OR '1'='1`、`; DROP`、`SLEEP`、`INFORMATION_SCHEMA`）100% 拦截且不露堆栈 |
| **T5.4** | 自动选图、无幻觉结论生成、大屏 `link` 与 `/api/chat` 路由 | **成员 C** | `T5.3` | `backend/app/agents/{chart,orchestrator}.py`, `api/v1/chat.py` | 返回完整 `{meta, sql, rows, chart_type, conclusion, link, trace}`；空结果不编造；SQL 可直接复跑 |

### Phase 6：前端工程实现（5 项 · 成员 A 负责）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T6.1** | 前端归一化 API 层、全局状态联动与 1920×1080 等比画布完善 | **成员 A** | `T0.1`, `T2.1` | `frontend/src/{api,stores,router,views}/` | 1920×1080 / 1366×768 / 2560×1440 下等比缩放、`scrollHeight <= innerHeight + 2` |
| **T6.2** | P1 顶栏、7 张 KPI 卡（带 `?` 口径浮层）与左右六面板 | **成员 A** | `T2.2`, `T6.1` | `frontend/src/components/{dashboard,right}/` | 无裸浮点；左栏 16 区占 >50% 高度非彩虹色；桩型突出 ac 41.9% vs 2.3% 反差 |
| **T6.3** | 中央空间一张图（三源同框）与 0~96 时间轴 / 双轴曲线 | **成员 A** | `T0.2`, `T2.3`, `T6.1` | `frontend/src/components/map/`, `bottom/{TimelinePlayer,IntradayCurve}.vue` | 28,110 散点无动画 + p99+sqrt 色带 ↔ 16 区划切换；800ms/帧 LRU 限帧；标红 slot 69–80 |
| **T6.4** | P3 实时流面板与 P4 预测预警面板集成 | **成员 A** | `T3.3`, `T4.2`, `T6.3` | `frontend/src/components/bottom/{RealtimePanel,ForecastPanel}.vue` | 完整塞入底部 252px 不溢出；三态灰显、阈值弹窗与点击告警定位地图联动正常 |
| **T6.5** | P2 独立全屏 `/chat` 页面与 P1⇄P2 双向状态联动 | **成员 A** | `T5.4`, `T6.1` | `frontend/src/views/ChatView.vue`, `components/chat/` | 快捷芯片 ≥3、localStorage 历史 ≥10 轮、4 种自动选图 + SQL 抽屉 + 「定位到大屏」精确高亮 |

### Phase 7：全链路联调、自动化测试与反向验收（3 项 · 全员协作）

| 任务 ID | 任务名称 | 负责人 | 前置 | 核心产出文件 | 验收标准 |
|---|---|---|---|---|---|
| **T7.1** | 后端口径、接口契约、Agent 防注入与流/预警自动化测试 | 共建 + B + C | `T2.3`, `T3.3`, `T4.2`, `T5.4` | `tests/test_*.py`, `tests/smoke_api.py` | 全部 `pytest` / `unittest` 100% 通过 |
| **T7.2** | Playwright 三分辨率零滚动与 5 Canvas 非零 E2E 验收 | A + 共建 | `T6.4`, `T6.5`, `T7.1` | `tests/e2e/test_dashboard_e2e.py` | 0 console 报错、5 Canvas 宽高非零、三源切换与 P1⇄P2 联动全绿 |
| **T7.3** | 交付文档收口与现场随机 3 数倒查演练 | 全员 | `T7.2` | 更新 `README.md` 与现场倒查清单 | 通过任务书第七部分全部反向验证红线 |
