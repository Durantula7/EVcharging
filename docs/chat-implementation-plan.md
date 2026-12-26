# 智能问数（P2）前后端一体化实施方案

> 状态：**待批准**。批准前不修改仓库代码。架构：语义层 + 分析剧本 + LangGraph 主管 Agent；前端借鉴 data-formulator，基于 ECharts 5 实现。

## 目录
1. 总体架构（端到端数据流 / LangGraph 状态机与澄清回路 / Data Thread 分支模型）
2. 前后端统一契约（`schemas/chat.py` ↔ `models.ts`，NDJSON 事件协议）
3. 后端分层改动与核心模块设计
4. 前端组件、状态管理与 ECharts 渲染引擎
5. 分阶段实施与验证计划

---

## 目标
把 `POST /api/v1/chat/turn` 从 501 桩实现为可用的智能问数：受控语义层编译参数化 SQL，经 sqlglot AST 六道检查后执行；内置 4 个 L3/L4 分析剧本；LangGraph 负责澄清暂停与恢复、按 `parent_turn_id` 分叉、执行步骤流式推送。前端增加 Data Thread、图表变体切换、字段编码调整、停靠式澄清面板和证据审计，同时保留 `QuestionMap` 空间联动。

## 环境核查结论（2026-12-26 实测）
| 项 | 结论 | 对方案的影响 |
|---|---|---|
| 后端测试基线 | `.venv` 下 `pytest tests backend/tests`：**14 passed** | 作为回归基线 |
| 问数现状 | `chat.py` 返回 501；`orchestrator`、`tools`、`templates`、`context`、`llm` 都还是 `NotImplementedError`；`guard.py` 目前只用正则 | 全部在 Role C 目录内实现 |
| 实时 / 历史 API | Role B 的 `realtime/*`、`history/*` 仍返回 501，`ports.py` 只有 Protocol，没有实现 | 4 个工具改走 `agents/hive/` 下的临时只读适配器，并如实标注来源 |
| Python 依赖 | `.venv`（3.13.7）已有 sqlglot 26.33、openai 1.109、pytest 9.2，**没有 langgraph**；全局 Python 有 langgraph 1.0.5 | 需要在 `.venv` 安装 `langgraph>=1.0,<2`，并写入依赖清单 |
| LangGraph API | 已确认可用：`interrupt`、`Command`、`get_stream_writer`、`InMemorySaver.delete_thread`（`MemorySaver` 是 `InMemorySaver` 的别名） | 按此设计 |
| sqlglot | `:name` 占位符可解析；`date` 能识别为列；逗号连接的 `on` 为空，可直接拦截；`SLEEP` 解析为 `Anonymous` 函数，需要按函数名拦截；生成 SQL 时必须指定 `dialect='mysql'`，否则 `date` 会被渲染成双引号 | 护栏和编译器按这些行为实现 |
| MySQL | 3306 端口在监听，但 `.env` 里的 `cpw_ro` 和 `cpw_rw` **都返回 1045 Access denied** | 18 张表是否就绪暂时无法确认，见待确认问题 Q1 |
| LLM | `.env` 中 `LLM_ENABLED=true`、`LLM_MODEL=deepseek-flash`，但密钥和地址写在 `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL`，`config.py` 读不到 | 在 `agents/settings.py` 用别名兼容，不改 `config.py`，见 Q2 |
| 前端 | `frontend/node_modules` 未安装；`tmp/demo/*.data` 未生成，所以 `dashboard.test.ts` 中涉及 `/chat` 的大段 DOM 用例目前是**跳过状态** | 验证前先执行 `npm ci` 和 `npm run demo:data`（只依赖 Python 标准库），让这些断言真正运行 |

## User Review Required
> [!IMPORTANT]
> 1. **新增依赖**：在 `backend/requirements.txt` 和 `pyproject.toml` 加入 `langgraph>=1.0,<2.0`。这两个是共享文件，只追加这一行。
> 2. **分叉实现方式**：LangGraph 的 `thread_id` 采用 `"{session_id}:{turn_id}"`，每轮一个线程，而不是整个会话共用一个线程。上下文继承沿 `parent_turn_id` 链从 `MemorySaver` 回溯。原因是：会话共用一个线程时，如果 A 分支正在等待澄清、用户又从 B 分叉，`Command(resume)` 会落到错误的检查点上。
> 3. **列白名单补充**：`rt_rule_config` 需要加入 `updated_at`。现有契约测试 `SELECT rule_id, updated_at FROM rt_rule_config` 必须通过，而指南 §7.1 没有列出这一列。
> 4. **预测兜底**：表 16–18 为空时，`forecast_lookup` 改用指南 §8.3 认可的 `grid_slot_mean`（09-02 至 09-04 同时段均值）现算基线，并明确标注“历史同段均值基线”。

> [!WARNING]
> `main.py`、`config.py`、`router.py`、`db.py`、`ports.py`、`mysql_repo.py` 和其他大屏页面**一律不改**。编排器用模块级懒加载单例，Agent 专属配置放在新建的 `agents/settings.py`。

## Open Questions
> [!IMPORTANT]
> - **Q1 MySQL**：`cpw_ro` / `cpw_rw` 登录被拒。是密码没同步、账号还没建，还是 Role B 的 18 张表本身尚未导入？默认：先完成全部离线开发（用 FakePorts 做单测），拿到账号后运行 `probe.py` 补做基准核对。
> - **Q2 LLM**：`deepseek-flash` 这个模型名能否用于 `response_format={"type":"json_object"}`？默认：启动时探测一次，失败则降级为纯规则路径，并标注 `strategy=fallback`。
> - **Q3 范围**：按你的默认决策执行——一期完成 4 个剧本；严谨模式不盲猜（未命中时说明边界，并提供“一键切到探索模式”）；同一端点按 `Accept` 头做 NDJSON 内容协商；同步更新绑定旧 DOM 结构的测试断言。

---

## 1. 总体架构

### 1.1 端到端数据流
```mermaid
flowchart LR
  subgraph FE["前端 /chat"]
    C["Composer + ModeToggle"] --> ST["chatThread store"]
    ST --> SC["api/chat.ts NDJSON 读取"]
    SC --> SP["StageProgress"]
    SC --> AP["AgentPausePanel"]
    SC --> RV["ResultView：变体条 + 编码架 + ChartCanvas"]
    RV --> QM["QuestionMap 空间联动"]
  end
  SC -- "POST /api/v1/chat/turn，Accept: application/x-ndjson" --> API
  subgraph BE["后端"]
    API["chat.py 内容协商"] --> ORC["AgentOrchestrator"]
    ORC --> G["LangGraph StateGraph + MemorySaver"]
    G --> SEM["semantic：parser → QuerySpec → compiler"]
    G --> PB["playbooks ×4"]
    SEM --> GD["guard：sqlglot 六道检查"]
    PB --> GD
    GD --> T["4 个工具"]
    T --> AD["hive/mysql_ro.py：AgentPorts"]
    AD --> DB[("MySQL cpw_app 18 表，cpw_ro 账号")]
    G -.-> LLM["llm.py：JSON 输出，可降级"]
  end
```

### 1.2 LangGraph 状态机与澄清回路
```mermaid
stateDiagram-v2
  [*] --> understand
  understand --> clarify_gate
  clarify_gate --> paused: 有歧义或缺槽位，调用 interrupt()
  paused --> clarify_gate: Command(resume=选择)
  clarify_gate --> route: 槽位完备，或已澄清 2 次后按默认值继续
  route --> execute_tools: 语义 / 剧本 / 点查 / 探索 SQL
  route --> present: 边界（严谨模式未命中）
  execute_tools --> analyze
  analyze --> verify
  verify --> execute_tools: 可修复，最多重试 1 次
  verify --> present
  present --> [*]
```

### 1.3 Data Thread 分支模型
```mermaid
flowchart TD
  t1["t1 杨浦区长海路街道 9月7日负荷曲线（hbase_lookup）"] --> t2["t2 最新窗口与历史差多少？下一时段风险（剧本4）"]
  t1 --> t3["t3 分叉：改看 9月6日"]
  t2 --> t4["t4 只看过载网格前 5"]
```
- 每个节点就是一轮 turn，对应 LangGraph 线程 `session:turn`。新一轮默认 `parent_turn_id` 指向当前正在查看的节点；也可以从任意历史节点“分叉追问”。
- 图表变体、排序、TopN 等调整**纯前端完成，不生成新 turn**。
- 后端重启导致父线程丢失时，退回使用请求里的 `context`，并在步骤里注明“上下文已过期”；缺少关键槽位时转为澄清。

## 2. 前后端统一契约

### 2.1 请求（向后兼容，新增字段都有默认值）
```python
class ChatResume(BaseModel):
    turn_id: str
    choice_id: str | None = None
    text: str | None = Field(default=None, max_length=200)

class ChatTurnRequest(BaseModel):          # 原有 3 个字段不变
    session_id: str; message: str; context: ChatTurnContext | dict | None = None
    parent_turn_id: str | None = None
    mode: Literal["strict", "explore"] = "strict"
    resume: ChatResume | None = None       # 恢复澄清时，message 填所选文本
```

### 2.2 响应 `ChatTurnData`（保留 §10.6 全部字段，只追加可选字段）
| 新字段 | 类型 | 用途 |
|---|---|---|
| `parent_turn_id`、`mode` | str / 枚举 | 分支关系与模式回显 |
| `status` | `answered \| clarify \| boundary` | 前端据此决定渲染哪类视图 |
| `clarify` | `{question, reason, slot, options[{id,label,hint}], allow_free_text}` | 驱动 AgentPausePanel |
| `table` | `{columns[{key,label,unit,role:time\|dimension\|measure}], rows, row_count, truncated}` | 前端零 SQL 重绘的数据源 |
| `chart_spec` | `{mark, encoding{x,y,color}, sort, top_n, unit, title, highlights[{field,from,to,label}], alternatives[]}` | 声明式图表 |
| `semantic` | `{metrics[{key,label,formula,unit}], filters, grain, tables, playbook, certified}` | 口径说明；探索模式下 `certified=false` |
| `steps` | `[{stage, status, elapsed_ms, detail}]` | 7 个阶段的步骤记录 |
| `checks` | `[{name, passed, detail}]` | 核查结果 |

`chart_type` + `chart` **始终按 §10.6 的固定结构生成**，由 `chart.legacy_chart()` 从 `table` 派生，保证与旧前端、契约测试兼容。前端 `models.ts` 中新增 `ChatTurnData` 类型，原 `Answer` 改为它的别名。

### 2.3 NDJSON 流式协议（同一端点，`Accept: application/x-ndjson`）
| type | 载荷 | 说明 |
|---|---|---|
| `start` | request_id, session_id, turn_id, parent_turn_id, mode | 首行 |
| `step` | stage, status(running/ok/failed/skipped), elapsed_ms, detail | 阶段：understand → compile/playbook → guard → query → analyze → verify → present |
| `plan` / `trace` | PlanStep[] / TraceStep | 与最终 data 中的同名字段一致 |
| `partial` | table, chart_spec | 查询完成后可提前出图 |
| `heartbeat` | t | 空闲时每 5 秒发一次 |
| `final` | `{meta, data}` | **终止**，内容与 JSON 模式响应完全一致；澄清时 `data.status=clarify` |
| `error` | `{error:{code,message,request_id,retryable}}` | **终止**，结构同统一错误信封 |

规则：每个流**有且只有一个**终止事件。参数校验失败仍按原方式返回 422 信封。不带该 `Accept` 头时，返回标准 `{meta, data}`，27 路由不变。

---

## 3. 后端分层改动与核心模块

### 3.1 文件清单（全部位于 Role C 目录，另有两个共享依赖文件各加一行）
| 状态 | 文件 | 职责 |
|---|---|---|
| NEW | `agents/settings.py` | `AgentSettings`：用 `AliasChoices` 同时读取 `LLM_*` 和 `DEEPSEEK_*`；新增 `CHAT_TURN_TIMEOUT_SEC=60`、`CHAT_MAX_CONCURRENCY=4`、`CHAT_DEFAULT_MODE` |
| NEW | `agents/semantic/{catalog,metrics,dimensions,synonyms,dsl,router,compiler,parser}.py` | 语义层（见 3.2） |
| NEW | `agents/playbooks/{base,fault_window,data_quality,supply_gap,realtime_risk}.py` | 4 个剧本 |
| NEW | `agents/graph/{state,builder,memory,events}.py`、`graph/nodes/*.py` | LangGraph 主管图 |
| NEW | `agents/hive/mysql_ro.py`、`agents/hive/probe.py` | 临时只读适配器、库表探测脚本 |
| MODIFY | `guard.py` | 换成 sqlglot AST 实现；`WHITELIST_TABLES` 和 `validate_sql_ast` 的签名保持不变 |
| MODIFY | `lexicon.py`、`context.py`、`templates.py`、`llm.py`、`chart.py`、`tools.py`、`orchestrator.py` | 把原来的桩实现补全 |
| MODIFY | `schemas/chat.py`、`api/v1/chat.py` | 契约扩展、内容协商 |
| MODIFY | `requirements.txt`、`pyproject.toml` | 追加 `langgraph` |

### 3.2 语义层
- **catalog**：按 §7.1 登记 18 张表的“列白名单 + 键 + 口径备注”，护栏和 `context.retrieve_relevant_tables` 都从这里读取。
- **metrics**：受控指标注册表 `MetricDef(key, label, unit, agg_expr, grains→table, formula)`。区域负载率统一编译为 `SUM(load)/NULLIF(SUM(capacity_kw),0)`，分母为 0 时得到 NULL，不会出现 NaN。
- **lexicon / synonyms**：区、街道（226 条，先从 `dim_grid` 加载并缓存，取不到时用静态表）、日期（如“9月7日”）、时刻换算（18 点→73，17:45→72）、TopN（上限 20）、百分数转比值。
- **dsl `QuerySpec`**：`intent`（6 种）、`metrics`、`group_by`、`filters`、`measure_filters`、`date`、`slot`、`order`、`limit`、`count_of`。
- **router**：按“粒度最粗且能满足查询”的原则选表：全市→`ads_kpi`/维表，区→`ads_district_supply`，街道→`ads_street_daily`，网格→`ads_grid_heatmap`，分时→`dws_panel JOIN dim_grid ON grid_id`。
- **compiler**：用 sqlglot 构造 AST，参数一律是 `:p1` 占位符，以 `dialect='mysql'` 生成，标识符加反引号。另外输出一份 `display_sql`（字面量内联），作为“可复跑 SQL”，这份 SQL 也要再过一遍护栏。
- **parser**：先走规则；规则置信度低时，让 LLM 输出 QuerySpec JSON，再用 Pydantic 和注册表校验。即使用了 LLM，产出的仍然是受控 DSL，所以严谨模式下也允许。

T07 九问的编译目标（单测按这些 SQL 做黄金对比）：全市桩数→`COUNT(*) dim_pile_info`；有桩格→`COUNT(DISTINCT grid_id) dim_grid_pile_profile WHERE pile_count>0`；区桩数前五；街道电量前十；杨浦负载率；负载率超过 1% 的格数→`load_ratio > :p`（0.01）；18 点全市负荷→`SUM(charge_load_kw) dws_panel slot=73`；最高电量日→`ads_kpi ORDER BY energy_kwh DESC LIMIT 1`；浦东与杨浦桩数对比→`district IN (...)`。

### 3.3 AST 护栏六道检查与只读适配器
1. `sqlglot.parse(read='mysql')` 结果恰好 1 条语句，且不含注释。
2. 根节点是 `Select`；CTE 和子查询内部也必须是 Select。
3. 每个 `exp.Table` 的库名只能为空或 `cpw_app`，表名必须在白名单内（CTE 别名视为合法）。
4. 列白名单：先解析别名映射，再逐列核对。拒绝 `SELECT *`，`COUNT(*)` 除外。
5. 禁止项：`SLEEP`、`BENCHMARK`、`LOAD_FILE` 等函数按函数名拦截（包括 `Anonymous` 类型）；`INTO`、`information_schema`、用户变量都拒绝；没有 `ON`/`USING` 的 JOIN 和逗号连接一律拒绝。
6. 非聚合查询或带 GROUP BY 的查询，如果没有 LIMIT 就补 `LIMIT 500`；超过 500 的 LIMIT 截到 500。

`mysql_ro.py` 中的 `AgentPorts` 完整实现 `DataSourcePorts` 的 5 个方法：
- 每次查询前设置 `SET SESSION TRANSACTION READ ONLY` 和 `MAX_EXECUTION_TIME=10000`，用 `asyncio.to_thread` 执行，并用信号量限制并发。
- `:p` 占位符转成 `%(p)s` 绑定参数。
- `street_scan` / `grid_get` 回退到 MySQL 查询，来源标注“HBase 未启用，回退 MySQL”。
- 数据源不可用时返回 `mode` 和明确的不可用状态，**不伪造数据**。

`probe.py`（运行方式：`python -m app.agents.hive.probe [--json out]`）：检查连通性和只读权限（`SHOW GRANTS`）；逐表核对 18 张表是否存在、列有无差异、行数、日期范围；再按 §11.2 / §11.7 核对基准值：28,110 / 5,000 / 56,708 / 7,176,144 kW / 2,465,487.45 kWh / 峰值 slot 72 为 204,550.6 kW / 网格 125_120 在 slot 73 为 138.8 kW。**基准值只出现在 probe 和测试里，运行时代码一个都不写。**

### 3.4 分析剧本（都由 QuerySpec 和工具调用组合而成）
| 剧本 | 触发示例 | 步骤 | 图表 |
|---|---|---|---|
| 负荷异常与故障窗口诊断 | “9月7日傍晚负荷为何异常” | 当日 96 时段全市曲线 → 09-02 至 09-06 同时段基线（子查询内先求和、外层再取均值）→ slot 69–80 内 `missing_power` 统计 → 偏差最大的前几个区 | 折线加基线，slot 69–80 红色区域标注 |
| 缺测与数据质量诊断 | “数据缺测情况如何” | `ads_quality` 三种缺测率（含分子与分母）→ 分时缺测分布 → 各区缺测排名 | 柱状图（故障窗口标红）+ 口径表 |
| 供需缺口与扩容选址 | “哪里最该扩容” | `ads_grid_gap` 前 N 名关联 `dim_grid` → 各区高缺口网格数 → 闲置候选 | 条形图前 10 + 散点图（需求 vs 供给），地图定位到第 1 名 |
| 实时偏差与未来四窗风险预判 | 指南 §8.2 第二轮问法 | `realtime_stats` 取最新完整窗口 → 同日同时段离线值（窗口不一致时拒绝相减）→ `forecast_lookup` 取未来 4 个时段，按 F-OVERLOAD 0.9 / F-QUEUE 0.8 判定 | KPI 差值 + 风险网格表 |

### 3.5 图节点与编排
- `TurnState`：`session_id, turn_id, parent_turn_id, mode, message, context, inherited, slots, candidates, clarify_count, route, query_specs, playbook, plan, trace(Annotated add), results, facts, table, chart_spec, checks, retry, data`。
- **understand**：词典和规则抽取槽位，与继承槽位合并，优先级为“本轮输入 > 显式页面筛选 > 父链继承”。
- **clarify_gate**：发现阻断性歧义时调用 `interrupt(payload)`，例如指标有歧义（“负荷”是日均还是某个时段）、街道重名、点查缺少街道或网格、对比只给了一个对象。节点逻辑保持幂等，然后通过条件边回到自身，直到没有歧义或已澄清 2 次。
- **route**：semantic / playbook / lookup / realtime / forecast / explore_sql / boundary。严谨模式未命中时直接走 boundary：说明边界、给出改问建议，并附“切换探索模式”。
- **execute_tools**：只调用 4 个已注册工具；`hive_query` 内部会**再校验一次**护栏。
- **analyze**：从结果行计算事实（峰值、占比、偏差），构建 `table` 和 `chart_spec`。
- **verify**：空结果时回答“没有找到相关数据”；NaN / inf 一律转成 None；检查 slot 在 1–96；检查窗口是否对齐；每个结论事实都要能从返回行复算。
- **present**：回答由模板生成（LLM 不生成数字），同时组装 follow-ups、link、sources、semantic、steps。
- 每个节点通过 `get_stream_writer()` 推送 `step` / `trace` / `partial` 事件。`orchestrator.stream_turn()` 消费 `astream(stream_mode=["custom","updates"])`，遇到 `__interrupt__` 时输出 clarify 类型的 `final`。`handle_turn()` 走同一条流，只取最终结果，所以 JSON 和 NDJSON 是**一套代码路径**。
- **memory**：会话索引用 LRU，最多 200 个会话、每个会话 30 轮；淘汰时调用 `delete_thread`。`lineage()` 从 `get_state` 沿父链最多回溯 10 层。
- **探索模式**：把检索到的 4–6 张表的 schema 交给 LLM，要求输出 `{"sql","explanation"}`。生成的 SQL 过护栏，被拒时带上拒绝原因重试 1 次，仍失败就走 boundary。这种结果标 `strategy=llm`、`certified=false`。

### 3.6 API 内容协商
```python
@router.post("/turn", response_model=None)
async def post_chat_turn(payload: ChatTurnRequest, request: Request):
    orc = get_default_orchestrator()
    rid = getattr(request.state, "request_id", None) or new_request_id()
    if "application/x-ndjson" in request.headers.get("accept", ""):
        return StreamingResponse(with_heartbeat(orc.stream_turn(payload, rid), every=5),
                                 media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return (await orc.handle_turn(payload, rid)).model_dump()
```
仍然只有 1 个 operation，27 路由测试不受影响。整轮超时 60 秒，超时后在流中输出 `error`，`code=QUERY_TIMEOUT`、`retryable=true`。

---

## 4. 前端组件、状态管理与 ECharts 渲染引擎

### 4.1 文件清单
| 状态 | 文件 | 职责 |
|---|---|---|
| MODIFY | `api/client.ts` | `apiPost(path, body, {timeoutMs, signal})`，默认仍是 20 秒，其他页面不受影响 |
| NEW | `api/chat.ts` | `streamChatTurn()`：fetch 加逐行 NDJSON 读取（`TextDecoder` 流式解码，按 `\n` 切分）；任意一行都会重置 30 秒看门狗，单轮总上限 120 秒，支持 `AbortController`；如果响应不是 ndjson，就按 JSON 当作 `final` 处理；**失败不自动重试、不静默回落到 mock** |
| MODIFY | `api/models.ts` | 新增 `ChatTurnData`、`ChartSpec`、`ResultTable`、`ClarifyPayload`、`StageStep`、`SemanticSummary`；原 `Answer` 改为别名 |
| NEW | `stores/chatThread.ts` | Data Thread 状态（见 4.2） |
| MODIFY | `pages/chat/ChatPage.vue` | 精简为容器，保留 `.chat` 网格、`.map-slot`、`.chat-stage`、`.evidence`、`.dialogue` 等结构类名 |
| NEW | `pages/chat/components/` 下 `DataThread`、`ThreadNode`、`StageProgress`、`EvidencePanel`、`AgentPausePanel`、`ResultView`、`ChartVariantStrip`、`ChartQuickConfig`、`ChartCanvas`、`KpiCard`、`DataTable`、`ModeToggle` | 组件拆分 |
| NEW | `pages/chat/charting/` 下 `spec.ts`、`compat.ts`、`transform.ts`、`echartsOption.ts`、`export.ts`、`theme.ts` | 渲染引擎 |
| DELETE | `pages/chat/AnswerChart.vue` | 由 `ChartCanvas` + `KpiCard` + `DataTable` 取代 |
| MODIFY | `pages/chat/chat.css`、`questions.ts` | 新布局；保留 4 个快捷问题，另加 4 个剧本入口 `.playbook-chips` |
| MODIFY / NEW | `mocks/questions.ts`、`mocks/chatStream.ts` | Mock 同步（见 4.5） |

### 4.2 状态管理 `useChatThreadStore`
```ts
type TurnNode = { id: string; session: string; parentId: string | null; question: string;
  result: ChatTurnData; date: string; mode: 'strict' | 'explore'; favorite: boolean; time: string;
  view?: { mark?: Mark; encoding?: Encoding; sort?: Sort; topN?: number; fault?: boolean } };
state: { nodes: Record<string, TurnNode>; session; activeId; mode;
  pending: { question; parentId; steps: StageStep[]; partial?: Partial<ChatTurnData> } | null;
  pause: { turnId; clarify: ClarifyPayload } | null }
```
- **getters**：`tree(session)`、`path(activeId)`、`children(id)`、`shown`（当前展示结果）。
- **actions**：`ask(text, parentId = activeId)`、`resume(choice)`、`fork(id)`（定位到该节点并聚焦输入框）、`open`、`toggleFavorite`、`startOver`、`setView`。
- 节点 id 直接使用后端返回的 `turn_id`。请求 `context` 由父节点的 `link` 推导，后端父线程丢失时仍能恢复。
- **持久化**：保留最近 30 轮、收藏，以及它们的全部祖先节点，保证树结构完整；旧键 `evcharging.chat.*` 自动迁移；仍然同步写入 `dashboard.lastQuestion`，历史页的问数入口卡要用。

### 4.3 交互组件
- **StageProgress**：流式展示 7 个阶段的状态和耗时，失败的阶段标红；回答完成后折叠进 `EvidencePanel`。
- **EvidencePanel**：放在 `<details>` 里，包含三块：口径说明（指标、公式、粒度、表）、取数链路（plan + trace，每步的来源、行数、耗时）、可复跑 SQL（附复制按钮）。探索模式额外标注“模型生成 SQL，口径未经认证”。
- **AgentPausePanel**：停靠在输入框上方，显示问题、原因、选项芯片和自由补充输入框，另有“按默认继续”。处于澄清状态时禁止发起新问题，只能作答或取消。
- **DataThread**：宽度 ≥1440px 时作为工作区右侧栏的缩进树；更窄时折叠成原来的 `.conversation-log` 下拉。节点保持 `.turn > button` 结构（第一个按钮是“查看”），“分叉”按钮排在后面。
- **ModeToggle**：严谨 / 探索切换；后端返回 `status=boundary` 时提供“用探索模式重问”按钮。
- **空间联动**：`QuestionMap` 继续接收当前节点的 `link`。点击图表中带 `grid_id`、`district` 或 `street` 的数据项时，临时覆盖地图定位。

### 4.4 ECharts 渲染引擎（按需引入 `echarts/core`，不引入 React 或 Vega）
1. `spec.ts`：`normalizeSpec(result)` 优先使用 `chart_spec` + `table`；只有旧的 `chart_type` / `chart` 时，就从旧结构推导出 spec 和 table（mock 及旧版后端都能用）。
2. `compat.ts`：根据字段角色判断哪些图形可用：
   - 单行单度量：KPI、表；
   - 时间轴 + 度量：折线 / 面积（默认）、柱状、表；有 2 个度量时可选散点；
   - 维度 + 度量：条形（≤15 行时默认）、柱状、饼环（≤8 行、全部非负、且指标可加——比值类不可用）、表。
   不可用的变体按钮置灰，并在提示中说明原因。
3. `transform.ts`：排序、TopN（只有可加指标才汇总出“其他”）、按颜色维度透视。
4. `echartsOption.ts`：输入 spec、table、view，输出 `EChartsOption`。比值类在格式化时 ×100；空值不连线（`connectNulls:false`）；故障窗口高亮用 `markArea` 将 slot 69–80 标为红色。后端会下发高亮区间；mock 场景下，如果是 09-07 且横轴是 slot，前端自行推导。配色以 `#087c78` 为主色，整体为暖白主题。
5. `export.ts`：PNG 用 `getDataURL({pixelRatio:2})` 导出；CSV 带 BOM，比值保留原精度。
6. `ChartCanvas`：配合 `ResizeObserver` 使用，卸载时调用 dispose；同时渲染一张视觉隐藏的 `table.sr-table` 供无障碍访问和测试断言使用。KPI 卡沿用 `.single` 类名。

### 4.5 `mocks/questions.ts` 同步
- 保留现有 5 条演示路径；每条结果都补齐 `table`、`chart_spec`、`semantic`、`steps`、`status`，`mode` 标为 `mock`。
- 新增两个演示：澄清（“杨浦区的负荷是多少？”→ 选择“日均功率”或“某时段负荷”）、故障窗口剧本（加载 09-07 及基线日的 `curves.city`）。
- `chatStream.ts` 把 `sampleAnswer` 包装成带少量延迟的 `step` → `partial` → `final` 事件序列。`api/chat.ts` 在 `canMock && mockEnabled` 时走这条 mock 路径。

### 4.6 `dashboard.test.ts` 处理策略
| 原断言 | 处理 |
|---|---|
| `.single` 中出现 138.8、`article a` 的 href 含 `grid=125_120` | **保留**；KpiCard 继续使用 `.single`；保证 article 内第一个 `<a>` 是“定位到大屏” |
| `.chat-stage>.dialogue .composer`、`.evidence .analysis details`、`.result-actions a` | **保留**这些结构 |
| `.evidence button` 首按钮点击后出现“已收藏” | **更新**为 `.result-actions button.favorite`（新界面前面多了变体条按钮） |
| `.questions button` 共 4 个 | **保留**；剧本入口单独放在 `.playbook-chips` |
| `.bars > div` 共 5 个 | **更新**为 `.result-chart .sr-table tbody tr` 共 5 行，并断言当前选中的变体是“条形图” |
| `.record`、`.follow button`、`.turn` 共 2 个、`.turn button` | **保留**；追问会生成当前节点的子节点，同一会话内仍是 2 个 `.turn` |
| `.map-slot` 的 caption / note / mini-load | 不改 |

新增单测：NDJSON 解析（行被截断、心跳、只有一个终止事件）、`echartsOption` / `transform` / `compat`、store 的分叉与持久化迁移、AgentPausePanel 的恢复流程。

---

## 5. 分阶段实施与验证计划

### 5.1 实施顺序（每个阶段结束都要跑一遍回归：现有 14 个后端测试 + 27 路由）
| 阶段 | 内容 | 完成标准 |
|---|---|---|
| P0 环境 | 在 `.venv` 安装 langgraph；前端 `npm ci`、`npm run demo:data`；记录基线 | 后端 14 passed；前端测试**不跳过**且通过 |
| P1 基础 | catalog、guard（AST）、lexicon、settings、mysql_ro、probe | 护栏和词典单测通过；拿到账号后 probe 报告通过 |
| P2 语义层 | dsl、router、compiler、parser、templates、context | T07 九问的黄金 SQL 对比通过，且全部能过护栏 |
| P3 工具与剧本 | 补全 4 个工具和 4 个剧本 | 基于 FakePorts 的剧本单测通过（无 NaN、slot 69–80 高亮正确） |
| P4 图 | state、nodes、builder、memory、orchestrator | 澄清→恢复、分叉继承、严谨边界、探索 SQL（LLM 用桩替代）全部通过 |
| P5 API | schemas、chat.py、心跳 | JSON / NDJSON 双模式测试通过，27 路由不变 |
| P6 前端底座 | client、chat.ts、models、chatThread store | 解析器和 store 单测通过 |
| P7 前端界面 | 组件和 charting 引擎 | `typecheck` 与 `build` 通过 |
| P8 Mock 与测试 | mocks 同步，更新 `dashboard.test.ts` | `npm test` 全部通过 |
| P9 联调 | 实库联调（取决于 Q1）、截图、walkthrough | 端到端清单逐项给出结论 |

### Verification Plan

#### Automated Tests
```powershell
# 后端（项目根）
.\.venv\Scripts\python.exe -m pip install "langgraph>=1.0,<2.0"
.\.venv\Scripts\python.exe -m pytest tests backend/tests -q            # 27 路由、4 工具、slot、白名单 + 新增单测
.\.venv\Scripts\python.exe -m pytest backend/tests -m integration -q   # 实库（不可用时自动跳过）
cd backend; ..\.venv\Scripts\python.exe -m app.agents.hive.probe --json ..\tmp\probe.json
# 前端
cd frontend; npm ci; npm run demo:data; npm test; npm run typecheck; npm run build
```
新增的后端测试文件：`test_guard_ast.py`、`test_lexicon.py`、`test_semantic_compiler.py`、`test_playbooks.py`、`test_graph_flow.py`、`test_chat_api.py`（逐行解析 NDJSON，断言只有一个终止事件，并与 JSON 模式结果对比）。

#### Manual Verification（启动后端和 `npm run dev`，关闭 Mock）
1. 用 `curl.exe -N -H "Accept: application/x-ndjson"` 调用 `/api/v1/chat/turn`，确认能看到逐行事件和心跳。
2. T07 九问逐题核对：执行的 SQL 与 probe 基准值一致；“18 点”落在 slot 73；比值类显示为百分数。
3. 执行指南 §8.2 两轮验收例：第一轮走点查（MySQL 回退要有标注）；第二轮继承区和街道，窗口对不上时拒绝相减。
4. 澄清流程：“杨浦区的负荷是多少？”→ 弹出面板 → 选一项后继续出结果。
5. 分叉：从 t1 分叉出 t3，两个分支各自正确继承上下文；刷新后树结构和收藏都还在。
6. 变体切换：KPI、柱状、条形、折线 / 面积、散点、饼环、表来回切换，不产生网络请求；调整 TopN、排序、编码；导出 PNG 和 CSV；9 月 7 日的 slot 69–80 显示为红色。
7. 严谨模式下问超范围问题，得到边界说明；点“切换探索模式”后，结果标注为 llm / 未认证；用非授权问法（例如涉及 mysql.user）验证会被拒绝。
8. 断开 MySQL 或 LLM：回答如实说明不可用或已降级，没有 NaN，也不伪造数据；“定位到大屏”能跳到正确的 `grid=125_120&slot=73`。
