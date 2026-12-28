# P2 智能问数：统一单管线主子 Agent 架构设计

> 适用范围：上海市车桩网充电服务运行监测平台（EVcharging）智能问数模块（P2）  
> 对应任务依据：[任务书第 3 章](../任务书.md)、[开发与协作指南](../开发与协作指南.md) v1.2 §7.1 / §8.2 / §10.6 / §11.1

---

## 1. 设计目标与演进背景

重构前的 P2 智能问数模块存在双轨管线割裂（`v1` 与 `v2` 并存）、依赖前端手动“引用/取消引用”维系上下文、主 Agent Prompt 塞入全量 18 表 Schema 导致高延迟、模式开关（严格/自动）冗余以及分析子 Agent 缺乏排队风控与任意指标同期对比等问题。

重构后的 P2 采用**统一单管线主子 Agent（Main Agent + Query Sub-Agent + Analysis Sub-Agent）架构**：

1. **真实连续会话记忆**：以 `session_id` 为连续会话主线，持久化存储最近 8 轮对话、滚动摘要、活跃实体状态与后端证据池索引；自动识别追问承接与话题切换，彻底取消手动“引用/取消引用”与“严格/自动”双模式。
2. **三角色物理边界清晰**：主 Agent 专注会话理解、错别字纠偏、DAG 任务编排、统一验收与流式润色；查询子 Agent 无状态独占 4 大只读工具与 18 张表 Schema；分析子 Agent 无状态且**物理隔离数据库、工具注册表与 SQL**，仅对授权裁剪证据做 100% 确定性计算。
3. **零数值幻觉与容错健壮性**：所有查询 SQL 经 6 关 AST 安全护栏与参数绑定；所有分析结论经算子独立复算核验；所有流式润色回答经 `grounded_answer` 数字/单位/地区/方向门禁审查，不通过自动 `answer_replace` 回退确定性模板；编排层主动落库 SQLite，超时或断连仍完整保留已通过核验的分项结果。

---

## 2. 总体架构与执行链路

```mermaid
flowchart TD
    U(["用户输入（携带 session_id）"]) --> ORC["编排入口 AgentOrchestrator\n加载 SessionMemoryManager（最近8轮 + 摘要 + 证据池索引）"]
    ORC --> MP

    subgraph MAIN_IN["主 Agent · 理解与规划（零 Schema / 零 SQL）"]
        MP["main_plan 节点\n结合会话记忆纠正错别字/口语省略\n判定：direct(0查库) / clarify(歧义) / execute(1~6子任务DAG)"]
        CG{"clarify_gate\nLangGraph interrupt()\n最多2轮 + SQLite断点恢复"}
        VD["安全底线校验 validate_dag\n任务数1..6 / 角色合法 / 算子已注册 / 无环 / 证据归属 / 预算"]
        MP --> VD --> CG
    end

    CG -- "action=direct" --> PD["present_direct 节点\n闲聊 / 认证概念知识库 / 安全边界（0 查库）"]
    CG -- "action=clarify" --> INT(["interrupt 暂停返问，存 chat_session_memory.pause_json"])
    CG -- "action=execute" --> DISP

    subgraph EXEC["主 Agent · 统一并发调度器 dispatch（1..N 任务统一路径）"]
        DISP["DAG 并发调度（Semaphore ≤ 4，共享 Turn Deadline）\n优先命中 chat_evidence 复用证据，跳过重复查库"]
        QA["查询子 Agent（无状态 · QueryState）\nselect_strategy → execute_or_generate → repair_if_needed(≤1) → inspect_coverage\n独占 4 工具：hive_query / hbase_lookup / realtime_stats / forecast_lookup"]
        AA["分析子 Agent（无状态 · AnalysisState · 物理隔离工具/DB）\nselect_operator → check_or_compute\n5 大算子：period_compare / forecast_risk / fault_missing / supply_gap / multi_compare"]
        APP{"主 Agent 审批补查\napprove_followup\n同范围同窗 ≤ 1 次"}

        DISP -- "派发查询子任务" --> QA
        QA -- "标准 EvidenceRecord（原始行入后端证据池）" --> DISP
        DISP -- "简单查询跳过分析；复杂任务派发分析" --> AA
        AA -- "need_data(details)" --> APP
        APP -- "批准追加 1 次明细查询" --> QA
        AA -- "标准 Finding" --> DISP
    end

    DISP --> VP

    subgraph MAIN_OUT["主 Agent · 统一验收、流式润色与持久化"]
        VP["verify_and_present 节点\n逐项核验（NaN清洗/时段1..96/0伪造行/算子verify复算）→ 推送 partial(output)\n生成模板草稿 → stream_text 流式推送 answer_delta → grounded_answer 门禁（不通过推送 answer_replace）"]
        SAVE["编排层持久化 SQLite\n写 chat_turns + 更新 chat_session_memory + 存原始行入 chat_evidence\n（超时/断连自动保存已核验分项为 status=partial）"]
        VP --> SAVE
        PD --> SAVE
    end

    SAVE --> UI(["前端：左侧「执行胶囊 + 完整流式回答 + 前5行精简表」\n右侧「ECharts 大图 + 全量表 + SQL 与口径 + 定位大屏」"])
```

---

## 3. 三角色职责与物理隔离边界

| 角色 | 代码位置 | 持有上下文与能力 | 严格禁止边界（Hard Isolation） |
|---|---|---|---|
| **主 Agent（Main Agent）** | `backend/app/agents/orchestrator.py`<br>`backend/app/agents/graph/{state,planning,dispatch,report,builder}.py`<br>`backend/app/agents/graph/nodes/{understand,clarify,verify}.py` | 会话滑动窗口（最近 8 轮）、早期滚动摘要、活跃实体状态、轻量证据索引（无原始明细行）、概念知识库、DAG 校验与并发调度、统一核验与流式润色 | **不持有 18 张表列结构 Schema、不拼写 SQL、不直接调用 4 大数据源端口** |
| **查询子 Agent（Query Sub-Agent）** | `backend/app/agents/query/{state,strategies,graph,sql}.py`<br>`backend/app/agents/semantic/*`<br>`backend/app/agents/guard.py` | 4 大只读工具（`hive_query` / `hbase_lookup` / `realtime_stats` / `forecast_lookup`）、18 张白名单表与指标语义层、6 关 sqlglot AST 护栏、参数绑定与 1 次报错自修、数据覆盖质检 | **无状态，不读取多轮会话历史、不感知会话记忆、不做最终润色** |
| **分析子 Agent（Analysis Sub-Agent）** | `backend/app/agents/analysis/{registry,graph}.py`<br>`backend/app/agents/analysis/operators/*.py` | 5 类可扩展确定性算子库、经 `sanitize_evidence_map` 白名单裁剪的内存证据（`evidence_id/scope/window/unit/metric/coverage/rows/status/mode/actual_source`） | **物理隔离 `tools`、`ports`、`mysql_ro`、`sqlglot` 与凭证（经 AST 导入测试强验证），严禁查库** |

---

## 4. 核心子系统设计

### 4.1 持久化会话记忆与后端证据池

- **存储表结构**（`backend/app/agents/storage.py`，SQLite WAL + 外键级联删除）：
  - `chat_sessions` / `chat_turns`：会话列表、逐轮问答结果、视图配置与收藏状态。
  - `chat_session_memory(session_id, summary, active_state_json, messages_json, pause_json, updated_at)`：保存最近 8 轮精简对话、溢出轮次压缩摘要、活跃查询状态及澄清中断断点。
  - `chat_evidence(evidence_id, session_id, turn_id, task_id, payload_json, created_at)`：后端会话级证据池，集中保存经过质检的原始证据 `rows`。
- **安全与带宽优化**：`final.data.snapshot` 仅保留轻量 `evidence_ids` 与 `model_usage`，**原始明细行不再随响应下发前端**；同会话后续追问（如“只比较六天都有记录的网格呢？”）由 `dispatch.py` 通过 `SessionMemoryManager.get_evidence()` 直接按 `evidence_id` 复用，跳过重复查库。

### 4.2 主 Agent 单管线图与安全底线校验

- **状态图**（`backend/app/agents/graph/builder.py`）：`START -> main_plan -> clarify_gate -> (direct: present_direct | execute: dispatch -> verify_and_present) -> END`（已彻底移除旧版 `v1` 分支）。
- **紧凑无 Schema 规划 Prompt**：`MAIN_PLAN_SYSTEM_PROMPT` 移除 18 表字段清单，长度缩减 ~60%；在线时由主 Agent 结合会话记忆纠正错别字（如“浦东新区充电量前五车道”→“查询 2026-09-07 浦东新区日充电量排名前 5 的街道”）与自然追问（如“杨浦区呢”“闵行区呢”“全市有多少根充电桩”话题切换）；离线/关闭模型时无缝降级 `fallback_plan()`。
- **安全底线校验 `validate_dag()`**：不再要求任务与 9 个固定模板逐字一致，而是守住安全与工程底线——任务数 1..6、角色仅限 `query`/`analysis`、禁止计划夹带原始 `sql`、分析算子须已注册、`TopologicalSorter` 判无环、`reuse_evidence_id` 须归属当前会话、无系统表或写操作关键字、剩余预算 > 0。

### 4.3 无状态四节点查询子 Agent

子图 `select_strategy -> execute_or_generate -> repair_if_needed (≤1) -> inspect_coverage` 运行于独立的 `QueryState`：

1. **策略路由优先级**：安全/日期/地区越界前置拦截 → 认证诊断模板与受控窗口工具（`realtime_stats` / `forecast_lookup` / `hbase_lookup` / 多日同期 `hive_query`）→ 受控 `QuerySpec` 语义编译快路径（毫秒级、`certified=True`）→ 检索 4~6 张相关表进入受控 `model_sql`（`certified=False`）。
2. **安全护栏与报错自修**：所有 SQL 执行前必须通过 **6 关 sqlglot AST 护栏**（仅单语句 SELECT、18 张表白名单、列白名单、显式 JOIN ON、禁止危险函数/注释、`LIMIT ≤ 500`）与 `bind_generated_sql` 参数绑定及范围保留校验；若 `model_sql` 遭 AST/绑定拦截或数据库执行报错，自动携带具体错误信息自修重试 1 次。
3. **统一覆盖质检**：统一检查不截断（≤500 行）、全 NULL 聚合不按零伪造、地区/日期/时段一致、96 段曲线缺段补 `None`（绝不填 0）、已发布预测批次唯一且剔除回测实测值，封装标准化 21 字段 `EvidenceRecord`。

### 4.4 可扩展分析子 Agent 与 5 类确定性算子

通过 `AnalysisOperator` 协议（`check_requirements` / `compute` / `verify`）与 `OPERATOR_REGISTRY` 注册 5 类算子：

| 算子 `op_id` | 能力覆盖 | 关键口径与防幻觉保证 |
|---|---|---|
| `period_compare` | 任意数值指标（负荷/充电量/车流/负载率等）同期对比与共同网格交集复算 | 区分真实 0 与缺测；基线为 0 仅报差值不报变化率；缺少网格明细时返回 `need_data(details)` 触发主 Agent 审批补查（≤1 次）；自动标记全量与共同样本方向分歧 |
| `forecast_risk` | 未来 1~4 时段过载 + 排队双风控 | 复用 P4 `WarningThreshold` 与 `evaluate_grid_warning`（默认过载 > 90% 容量、排队 > 80% 桩数），支持自定义阈值，严格校验网格全覆盖与批次唯一性 |
| `fault_missing` | 故障窗口（slot 69-80）缺测率、零值与缺测区分、基线偏差与容量双口径诊断 | 区分有桩网格分母与全量网格分母；识别全量桩与正常桩额定容量双口径差异（2.83%） |
| `supply_gap` | 供需缺口扩容候选排名、行政区高缺口汇总与有桩闲置候选筛选 | 闲置候选严格限定 `pile_count > 0`；附带无桩网格旧公式退化常数 25.0 的车流修正口径说明 |
| `multi_compare` | 多区/多街道/多时段横向对比及单已完成窗口实测汇总 | 自动计算排名、差值、极值倍数与占比；对非可加比率指标禁用总量与占比 |

### 4.5 统一验收、流式润色与编排层持久化

1. **逐项核验与实时预览**：`dispatch.py` 在每项任务产出后立即调用 `verify_and_build_output()`（NaN/Inf 清洗、slot 1..96 检查、0 伪造行、调用对应算子 `verify()` 独立复算、准确标注 `certified` 与 `playbook`），核验通过即推送 `{"type": "partial", "output": ...}`。
2. **流式润色与事实安检门**：`verify_and_present_node` 先构建确定性模板草稿；在线时通过复用连接池的 `AsyncOpenAI` 调用 `llm.stream_text()` 实时推送 `{"type": "answer_delta", "delta": "..."}`；完整润色文本经 `grounded_answer()` 校验数字、单位、地区、时间、方向与反因果推测，不通过立即发送 `{"type": "answer_replace", "answer": template_draft}` 回退模板。
3. **编排层主动持久化**：`AgentOrchestrator.stream_turn` 在产出 `final` 前主动写库并更新 `SessionMemoryManager`；若发生超时或客户端提前断开，只要已有 ≥1 项核验通过的分项，即自动保存为 `status="partial"` 并在超时时返回部分结果而非丢弃整轮工作。

---

## 5. NDJSON 流式协议与关键契约

接口 `POST /api/v1/chat/turn` 同时支持 `Accept: application/json` 与 `Accept: application/x-ndjson`（每 5 秒心跳，保证精确 1 条终止事件 `final` 或 `error`）：

| 事件 `type` | 载荷示例 | 语义说明 |
|---|---|---|
| `start` | `{"type":"start","request_id":"...","session_id":"...","turn_id":"..."}` | 轮次启动 |
| `step` | `{"type":"step","stage":"main_plan\|query\|analysis\|verify\|verify_and_present","status":"running\|ok\|failed\|skipped",...}` | 主/子 Agent 执行胶囊实时状态 |
| `plan` | `{"type":"plan","plan":[...]}` | 已通过 `validate_dag` 的子任务 DAG |
| `trace` | `{"type":"trace","step":{...},"trace":{...}}` | 查询子 Agent 工具调用与 SQL 溯源 |
| `partial` | `{"type":"partial","output":{...}}` | 单项结果通过核验后的先行推送 |
| `answer_delta` | `{"type":"answer_delta","delta":"..."}` | 主 Agent 润色文本实时流式分片 |
| `answer_replace` | `{"type":"answer_replace","answer":"..."}` | `grounded_answer` 拦截后回退为确定性模板 |
| `heartbeat` | `{"type":"heartbeat","t":"2026-09-07T18:00:05+08:00"}` | 长耗时保活心跳 |
| `final` / `error` | `{"type":"final","meta":{...},"data":{...}}` | 唯一终止事件（含 P1 大屏联动 `link`） |

---

## 6. 验证矩阵与工程指标

- **后端全量测试**：`pytest backend/tests -q -rs`（含 6 大统一架构专项测试 `backend/tests/agents/test_unified_agent_flow.py`、查询/分析/记忆单元测试、6 关 AST 对抗测试与 HTTP 契约测试）。
- **前端构建与单测**：`npm run typecheck && npm run test && npm run build`（验证无引用栏、无模式开关、左侧完整流式回答 + 前 5 行精简数据表与右侧工作台同步）。
- **端到端联调**：`P2_E2E=1 pytest tests/e2e/test_p2_chat.py`（真实 FastAPI + Vite + Playwright 浏览器验证多轮会话记忆、并行分项、证据池复用、断连取消与澄清恢复）。
