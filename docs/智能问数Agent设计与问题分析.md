# P2 智能问数 Agent 设计与问题分析

**主线是让用户问的对象、数据库查的对象、最后展示的对象一致。** 例子是“杨浦区负载率超过 1% 的网格有几个”。第一问能得到 230 个。接着问“那浦东新区呢”，当前系统会给出 0.62%。这个百分比可以是准确的区级指标，可用户要的是符合条件的网格数，按相同口径应为 610 个。理解这个错答，就能理解为什么 Agent 要记录完整查询意图。

本文对应代码版本 `efb937e`、[任务书第三章](../任务书.md#L174)和《车桩网充电服务运行监测大屏-P1~P4系统讲解》P2 相关内容。先看第 1、2 节了解设计，再看第 3 节学习关键技术。第 4、5 节给出复现证据和修复顺序，第 6 节可用于答辩准备。

**证据范围**　`backend/tests/agents` 的 98 项测试通过。另用课程原始 CSV 构造只读内存 SQLite 表，向真实 `AgentOrchestrator` 注入查询端口，关闭外部模型，观察词典、状态图、SQL、结果和链接。实时窗口、异常模型输出、重启恢复另用模拟输入。预测误差按仓库工件复算。没有连接真实 MySQL、Hive、HBase、Kafka 或外部模型，离线数字只能用于核对口径和程序行为。下面的改动均为建议。

## 1　先完整走一遍查询

### 第一步　前端把问题和上下文一起交给后端

[会话管理](../frontend/src/stores/chatThread.ts#L771) 组织请求，[请求客户端](../frontend/src/api/chat.ts#L179) 调用 `POST /api/v1/chat/turn`。下面是首问的精简请求。

```json
{
  "session_id": "demo-1",
  "message": "杨浦区负载率超过1%的网格有几个",
  "context": {"date": "2026-09-07"}
}
```

`session_id` 标识整段会话。服务端创建 `turn_id` 标识这轮。下次追问要带 `parent_turn_id`，明确从哪条回答继续。若后端要求澄清，则用 `resume` 指向刚才暂停的轮次。

**调试先看数据源。** 开发环境下 [Mock 开关](../frontend/src/stores/dashboard.ts#L26) 默认开启，可受本地保存的选择影响。开启后客户端直接调用 `streamMockChatTurn`，断点不会进入 Python。通过[顶栏开关](../frontend/src/components/layout/NavBar.vue#L70)切到“后端接口”，再看网络面板有没有上述 POST 请求。后端连接和最终数据来源还需分别确认。

### 第二步　把口语翻译成查询条件

[understand](../backend/app/agents/graph/nodes/understand.py#L994) 先调用[领域词典](../backend/app/agents/lexicon.py#L296)抽取槽位。槽位是从自然语言提取出的结构化信息。这个例子最容易混淆的是“用什么筛选”和“最终返回什么”。

| 用户表达 | 程序表示 | 对查询的影响 |
|---|---|---|
| 杨浦区 | `district = 杨浦区` | 只要这个区的网格 |
| 负载率超过 1% | `load_ratio > 0.01` | 每个网格分别判断，严格大于，等于 1% 不计入 |
| 网格有几个 | `count_of = grid_id` | 结果是去重网格数，单位为个 |
| 问句未写日期 | 本例上下文为 2026-09-07 | 限定这一天，避免跨日混算 |

[语义解析器](../backend/app/agents/semantic/parser.py#L176)据此构造 [QuerySpec](../backend/app/agents/semantic/dsl.py#L98)。它是业务问题和 SQL 之间的结构化对象。下面保留了这次运行里影响结果的字段。

```json
{
  "intent": "filter",
  "metrics": ["grid_count"],
  "filters": [{"field": "district", "op": "=", "value": "杨浦区"}],
  "measure_filters": [{"metric": "load_ratio", "op": ">", "value": 0.01}],
  "date": "2026-09-07",
  "count_of": "grid_id"
}
```

`filters` 放地区等维度条件，`measure_filters` 放数值条件，`metrics` 指明要输出的指标。三者分离后，程序可以校验字段、复用同一口径，也能对比两轮查询到底改了什么。

### 第三步　选对表，生成参数化 SQL

[语义路由器](../backend/app/agents/semantic/router.py#L23)按能回答问题的粒度选表。全市日总量可直接读 `ads_kpi`，按区汇总读 `ads_district_supply`，街道日排名读 `ads_street_daily`，分时通常读 `dws_panel`。本题需要逐网格判断，区汇总表已经丢了每个网格的差异，所以必须保留网格粒度。

[编译器](../backend/app/agents/semantic/compiler.py#L97)结合[指标注册表](../backend/app/agents/semantic/metrics.py#L25)生成 SQL。这里把实际 SQL 的表名缩写成别名，方便阅读。

```sql
SELECT COUNT(DISTINCT h.grid_id) AS grid_count
FROM ads_grid_heatmap AS h
JOIN dim_grid AS g ON h.grid_id = g.grid_id
WHERE h.date = :p1
  AND g.district = :p2
  AND h.load_ratio > :p3
```

参数为 `p1 = 2026-09-07`、`p2 = 杨浦区`、`p3 = 0.01`。网格日表提供负载率，网格维表提供行政区。SQL 先过滤再去重计数。把 `p2` 换成浦东新区并保持其余条件不动，就得到这次追问应执行的查询。

### 第四步　查库、整形、核验、呈现

[工具执行](../backend/app/agents/graph/nodes/execute_tools.py#L338)对 SQL 做语法树校验，再把校验后的 SQL 和参数传给 `hive_query`。离线复核返回 `[{"grid_count": 230}]`。[analyze](../backend/app/agents/graph/nodes/analyze.py#L183)生成表格、图表配置和用于结论的事实。[verify](../backend/app/agents/graph/nodes/verify.py#L28)检查结果。[present](../backend/app/agents/graph/nodes/present.py#L586)生成回答、推荐追问和定位参数。这个例子应得到一张单值卡。

一条更完整的模板句可以写成“2026 年 9 月 7 日，杨浦区有 230 个网格的日均负载率超过 1%”。当前模板只说“杨浦区 2026-09-07 的网格数为 230 个”，省掉了阈值。**应让用户在结论里也能确认筛选条件**，尤其在连续追问时。

## 2　Agent 的主要设计

### 2.1　一个编排器、七个节点、四个工具

[AgentOrchestrator](../backend/app/agents/orchestrator.py#L305) 管理模型客户端、工具注册表、会话记忆和编译后的 LangGraph 状态图。项目里“主 Agent”指这套控制流程。四个工具是提供确定能力的 Python 对象，共用调用约定。它们无须各自运行一个大模型。

| [状态图](../backend/app/agents/graph/builder.py#L19)中的节点 | 要做的决定 | 调试时看什么 |
|---|---|---|
| `understand` | 这轮问什么，是否沿用历史条件 | `slots`、`inherited`、`supervisor_route` |
| `clarify_gate` | 缺信息会改变结果吗，需要追问吗 | `candidates`、中断内容和恢复选项 |
| `route` | 用预设分析流程、专用工具、语义查询还是探索 SQL | `route`、`intent`、`query_specs`、`compiled_query` |
| `execute_tools` | 查询是否允许执行，数据从哪里来 | SQL、参数、`results`、`sources`、`trace` |
| `analyze` | 哪列是指标，应该画什么图，能直接算出什么 | `facts`、`table`、`chart_spec` |
| `verify` | 非法数值、时段范围、空集和部分单值是否合理 | `checks`、`should_retry` |
| `present` | 用户最终看到哪句话、哪张图、点击后去哪里 | `answer`、`sql`、`link`、`follow_up_questions` |

[TurnState](../backend/app/agents/graph/state.py#L9) 是各节点共享的类型化字典。每个节点返回自己修改的字段，图负责合并。`trace` 用加法合并，后一个工具的记录可以追加到前面的记录后。`plan` 是计划，`steps` 是界面阶段进度，`trace` 记录执行情况。判断数据是否查到要进一步看来源、行数、状态和实际查询。

图的几处分支值得单独看。

- **澄清。** 问“杨浦区的负荷是多少”时，[clarify_gate](../backend/app/agents/graph/nodes/clarify.py#L237) 可以暂停并给出日均负荷、18 点负荷、96 点曲线。用 `interrupt` 保存暂停位置，选择后通过 `Command(resume=...)` 继续同一轮。还有街道重名、点查缺范围、对比对象不足等分支，最多澄清两次后应用默认处理。
- **直答。** 闲聊、指标解释和超范围提示可从路由直接去呈现，跳过数据查询。遇到日期超界时应告知可用范围。
- **重试。** 图声明了 `verify → execute_tools` 这条边，当前 [verify](../backend/app/agents/graph/nodes/verify.py#L186) 返回的 `should_retry` 为假。实际有一次修正机会的是探索 SQL 在语法树校验被拒后的重新生成。两条机制分属不同阶段。

### 2.2　路由为什么有两层

第一层由 [graph/nodes/route.py](../backend/app/agents/graph/nodes/route.py#L129) 选择处理方式。通过范围检查、直答判断后，依次考虑预设分析流程、网格或街道点查、实时或预测工具、常规语义查询、模型探索与无法回答的提示。第二层只在受控查询里工作，由 `semantic/router.py` 决定具体查哪张表、需不需要关联、是否重新聚合。

| [注册工具](../backend/app/agents/tools.py#L1085) | 示例用途 | 默认实现需要注意的地方 |
|---|---|---|
| `hive_query` | 全市桩数、分区对比、Top N | 常规语义查询默认用只读 MySQL。工具名称不足以证明请求经过 Hive |
| `hbase_lookup` | 网格最新快照、指定街道的日值和曲线 | 默认 Agent 端口在 HBase 关闭时读 MySQL，启用开关后点查方法仍报告适配器未启用 |
| `realtime_stats` | 实时窗口、趋势、告警、规则 | 读取 P3 产出的窗口和告警表，必须对齐窗口时间 |
| `forecast_lookup` | 预测曲线、误差、预警 | 读取 P4 结果。部分测试日预测表或批次缺失时可回退历史同段均值，需显示来源 |

实际连接要从 [tools.py](../backend/app/agents/tools.py#L107) 跟到 [AgentPorts](../backend/app/agents/hive/mysql_ro.py#L292)。应用里还有另一套[数据源端口](../backend/app/data_sources/ports.py)。其他接口连通某个引擎，不能据此推断问数也连通了。任务书允许 Hive 或 MySQL，验收更关心实际执行和可复算性。

四个分析流程分别处理故障窗口、数据质量、供需缺口、实时风险。以[故障窗口分析](../backend/app/agents/playbooks/fault_window.py#L99)为例，先查目标日曲线，再把 9 月 2—6 日的数据按“天、时段”分别汇总全市功率，然后对相同时段跨日取均值，接着检查第 69—80 段的缺测和各区偏差。先加总再平均，可以保留“全市功率”的含义。这个流程的参考日期和窗口来自课程场景，不能直接声称模型自动发现了任意日期的故障原因。

### 2.3　大模型参与哪几步

模型能力由[配置](../backend/app/agents/settings.py#L41)和 [LLMClient](../backend/app/agents/llm.py#L61)控制，`.env.example` 默认 `LLM_ENABLED=false`。模型可用时，同一个问题可能产生多次调用。

| 位置 | 输入和输出 | 控制手段 |
|---|---|---|
| [理解与规划](../backend/app/agents/graph/nodes/understand.py#L818) | 问句、抽出的槽位、继承信息、最近最多三轮摘要和页面日期 → 建议路由、是否继承、直答等 | 先有规则判断。即使问题很常见，只要模型配置可用且没有触发硬边界，也可能调用规划模型 |
| [补全语义](../backend/app/agents/semantic/parser.py#L369) | 规则置信度不足或编译失败时，尝试让模型给出结构化查询 | 规则置信度至少 0.7 且可编译时走模板。模型输出仍要检查指标、过滤条件和字段类型 |
| [生成探索 SQL](../backend/app/agents/graph/nodes/execute_tools.py#L74) | 选取最多 6 张相关表的结构说明，把问题和槽位交给模型生成 SQL | [表检索](../backend/app/agents/context.py#L29)使用领域信息和关键词评分。SQL 需通过语法树检查，校验失败可修正一次 |
| [回答改写](../backend/app/agents/graph/nodes/present.py#L446) | 问题、范围、模板句、统计事实、前 8 行 → 解释与追问 | 没有有效改写时保留模板。现有数字校验在改写前，仍有遗漏 |

模型不可用时，支持的常见问题仍可用规则和数据库回答。无可执行语义且无法探索时，系统可以返回能力边界。任务书还要求模型不可用时明确标注降级。离线普通模板答案中没有统一出现“未使用模型，按规则生成”。需要区分正常命中规则、模型调用失败和探索被拒三种情况。

## 3　需要真正掌握的技术细节

### 3.1　指标口径决定 SQL 是否正确

| 业务概念 | 应掌握的计算 | 常见误差 |
|---|---|---|
| 充电负荷 | 某个 15 分钟时段把各网格的功率相加，单位 kW | 把 96 个时段的直接加和当成日均功率 |
| 日充电量 | 各时段功率之和乘以 0.25 小时，单位 kWh | 把功率和电量混用 |
| 日均负荷 | 日充电量除以 24 小时，需说明缺测处理 | 把全区网格逐条求均值当成全区总功率的日均值 |
| 区域日均负载率 | 区域日充电量 ÷ 24 ÷ 区域额定容量。分母为零时应按空值处理 | 直接平均各网格百分比会让小网格与大网格权重相同 |
| 超阈值网格数 | 每个网格先计算负载率，筛选后对编号去重计数 | 直接查询区的负载率，回答单位变成百分比 |
| 有桩网格数 | 限定 `pile_count > 0` 再对网格去重，也可用桩表中的不重复网格数复核 | 对全部网格直接计数 |

例如 A 网格容量 100 kW、平均负荷 10 kW，B 网格容量 900 kW、平均负荷 45 kW。区域负载率为 (10 + 45) ÷ (100 + 900) = 5.5%。两个网格百分比的算术平均为 7.5%。两个数字回答不同问题。项目把这类公式集中维护在 [metrics.py](../backend/app/agents/semantic/metrics.py#L201)。

**18 点对应哪个时段需要解释。** [任务书 §3.4](../任务书.md#L214) 举例写 72，[§6.2](../任务书.md#L398) 规定 1 到 96 从 00:00 开始，0 表示全天快照。[词典](../backend/app/agents/lexicon.py#L4)及原始数据与后一种一致。按开始时间计算，`slot = 1 + floor((小时 × 60 + 分钟) / 15)`。9 月 7 日的第 72 段从 17:45 开始，为 204,550.6 kW，第 73 段从 18:00 开始，为 170,906 kW。建议答辩时同时展示标签、编号与原始数据，统一问数、前端和测例。

### 3.2　SQL 合规、查询含义和答案准确是三项独立检查

1. **执行前的结构检查。** [guard.py](../backend/app/agents/guard.py#L382) 用 sqlglot 把 SQL 解析成抽象语法树，即把查询拆成表、列、条件、连接、限制等结构。检查单条语句、只读 SELECT、18 张表白名单、列白名单、禁用项与连接条件、行数限制。外层非聚合查询缺少 LIMIT 时补上限，默认 500 行。缺失 `pile_count > 0` 的 SQL 同样可能合法。
2. **执行时的保护。** [只读执行器](../backend/app/agents/hive/mysql_ro.py#L196) 将编译器的命名占位符转换为数据库驱动可用的参数，使用只读账号和只读会话，设置查询时限。同步 PyMySQL 交给 `asyncio.to_thread`，避免占住异步事件循环。信号量默认每个端口实例、每个事件循环并发 4。SQL 默认 10 秒，整轮默认 60 秒，两者包含的工作不同。
3. **执行后的事实检查。** 数据库结果能核对“查出来是多少”。还要核对“问题里的条件有没有全部进入查询”和“最终中文是否仍对应这些行”。尤其是单位、地区、窗口、比较方向、排名对象和统计口径，单看返回行数无法检验。

### 3.3　多轮记忆、暂停与持久化

- [内存检查点](../backend/app/agents/graph/memory.py#L15)使用 `session_id:turn_id` 标识每轮，支持暂停和恢复。内存索引默认最多 200 个会话，每个 30 轮。根据父轮向上找上下文最多 10 层。
- [SQLite 会话存储](../backend/app/agents/storage.py)保存问题、已返回的结果、收藏与界面设置等。[重启恢复](../backend/app/agents/orchestrator.py#L143)取最近 6 条重建部分槽位，按轮次顺序合并。它无法完整重放停在澄清节点上的执行过程，也可能混入同一会话里另一条分支的条件。
- [前端状态](../frontend/src/stores/chatThread.ts#L781)管理用户可见的消息、当前视图、日期以及定位上下文。展示历史、从某条历史继续追问、恢复中断中的计算是三种不同能力，验收时要分开测。

### 3.4　前端为何能逐步显示进度

[FastAPI 接口](../backend/app/api/v1/chat.py#L282) 根据请求头返回普通 JSON 或逐行 JSON。前端使用 `Accept: application/x-ndjson`，一行是一个独立事件。典型事件有 `start`、`step`、`plan`、`trace`，空闲时约 5 秒一次 `heartbeat`，最后收一个 `final` 或 `error`。这是处理阶段的进度流。HTTP 连接成功后仍可能发生查询失败，前端需读到终止事件并检查状态、来源和表格内容。

[响应对象](../backend/app/agents/graph/nodes/present.py#L651)同时携带 `answer`、`table`、`chart_spec`、`sql`、`link`、`checks` 等。`table.rows` 是对账起点，`chart_spec` 决定图怎么画，`link` 指向大屏。图表与文字正确、跳转参数错误也会让用户误解数据。

## 4　按任务书逐题核对

下表对应[任务书 §3.8](../任务书.md#L263)的九道题。除跨日最高值外，使用 2026-09-07。每题单独开启会话，避免前题干扰。临时表来自桩、网格和 7 天的功率文件，分时表只装入复核用的几个时段。这里记录离线结果，不计算集群验收通过率。

| 问题 | 本次观察 | 判读 |
|---|---|---|
| 上海市总共有多少根充电桩 | 56,708 根 | 与桩表总行数一致，展示 SQL 缺少执行时补上的 LIMIT |
| 有桩的网格有多少个 | **28,110 个** | 错算全部网格。桩表去重得到 **5,000 个** |
| 充电桩数量最多的 5 个区 | 返回 5 行，浦东新区 17,754 根居首 | 排名和返回条数符合预期 |
| 日充电量最高的 10 个街道 | 返回 10 行，普陀区桃浦镇约 70,192 kWh 居首 | 街道排名，链接指向桃浦镇 |
| 杨浦区的平均负载率是多少 | 3.17% | 区级日均口径 |
| 负载率超过 1% 的网格有几个 | 2,345 个 | 阈值转换为 0.01，按网格计数 |
| 18 点的全市充电负荷是多少 | 第 73 段，170,906 kW | 与原始时段一致，任务书例子有歧义，见第 3.1 节 |
| 哪一天的电量最高 | 9 月 2 日，2,569,595.98 kWh | 排名正确，后端 `link.date` 却为 9 月 7 日 |
| 浦东新区和杨浦区的桩数对比 | 17,754 根与 4,939 根 | 返回横向条形图。按 §3.5 的“对比”要求应优先表格，当前更接近“类目 + 数值”规则 |

## 5　故障定位与建议修复顺序

优先级按“能否悄悄答错、是否影响必答题、是否影响复算”给出，供 P2 开发排期参考。以下测试保留了问题原句，便于加入回归集。

### 第一批　先阻止看上去正常的错答

**1．限定词被忽略，问题范围扩大。** 课程数据复现。

- “有桩的网格有多少个”识别成 `grid_count`，SQL 缺少有桩条件。“有多少个有桩网格”识别成 `piled_grid_count`，正确返回 5,000。[词典](../backend/app/agents/lexicon.py#L317)和[同义词表](../backend/app/agents/semantic/synonyms.py#L26)偏向连续短语。[解析器](../backend/app/agents/semantic/parser.py#L163)已有正确分支，问题发生在进入该分支之前。
- “全市有多少根正常充电桩”也命中了总桩数 56,708，原始 `pile_info.csv` 中 `status=正常` 的只有 54,987。实际 SQL 选了全市日汇总桩数，没有状态条件。
- 建议把“有桩”“正常”“至少”“只看”等会改变答案的限定词记录为必须落实的条件，编译前核对它们是否进入了过滤条件或专用指标。缺少目标维度时改选明细表，仍无法支持时明确提示。回归用例同时覆盖有桩、无桩、全部网格，避免修一类又误伤另一类。

**2．追问只继承部分槽位，丢失原始操作。** 课程数据和真实状态图复现。

| 对话 | 当前结果 | 应保留的语义 |
|---|---|---|
| 杨浦区负载率超过 1% 的网格有几个 → 那浦东新区呢 | 230 个 → **0.62%** | 仅替换行政区，仍应输出 **610 个** |
| 杨浦区日充电量最高的 3 个街道 → 那浦东新区呢 | 第二轮变成浦东全区 366,101.83 kWh | 仍查街道，按日充电量降序，取 3 行 |
| 杨浦区的日充电量是多少 → 全市日充电量是多少 → 那充电桩数呢 | 第三轮查回杨浦区 4,939 根 | 全市范围继续有效，应为 56,708 根 |

[记忆合并](../backend/app/agents/graph/memory.py#L101)仅从祖先轮次累加部分非空字段，缺少阈值、比较符、分组、计数对象、排序和条数。[上下文继承](../backend/app/agents/graph/nodes/understand.py#L637)拿到的也只是片段。当“全市”使本轮地区变空时，旧的杨浦区仍有机会被重新带回来。

**建议的最小设计改动**是每轮保存已经生效的查询条件。语义查询保存完整 `QuerySpec`，实时和预测保存工具名与有效参数。对“那浦东新区呢”从指定父轮复制条件，只替换地区并清理失效的街道、网格。对“全市”显式清空空间范围。对“另一个问题”重新解析。保存时区分“没提到”“设为新值”“明确清空”。继承后重新检查指标和维度能否组合。

**3．模型改写之后缺少最终事实校验。** 模拟模型输出复现。

查询行与 `facts.single_value` 均为 56,708。我将模型 JSON 返回值替换成“上海市共有 99,999 根充电桩。”真实状态图最终接受了这句话，`no_nan_or_inf`、`slot_range_valid`、`non_empty_or_honest`、`facts_match_rows` 四项仍然全部通过。此测试验证错误输出能否被拦住，无法估计真实模型出错概率。

根因在执行顺序和覆盖范围。[verify](../backend/app/agents/graph/nodes/verify.py#L138)只在特定条件下把单值与首行主指标比较，其他情况可保持默认通过。[present](../backend/app/agents/graph/nodes/present.py#L599)随后用非空的模型答案替换模板。核验节点看不到最终文案。

建议答辩前先让数值句由代码填充，模型只选择措辞或提出后续问题。若允许自由润色，在最终返回前新增校验，约束“对象、指标、值、单位、时段”组合。兼容千分位、百分比和规定精度的舍入，失败时回退模板，校验标记要反映最终输出。还要测“两个区都用真实数字但互换归属”，仅检查数字集合会漏掉这类错误。

### 第二批　让查询、展示和定位一致

**4．历史定位与 SQL 展示有偏差。** 课程数据复现。

- “哪一天的电量最高”的首行是 9 月 2 日，[链接生成](../backend/app/agents/graph/nodes/present.py#L173)却优先用了槽位里的默认日期 9 月 7 日。跨日期排名应优先取选中结果行的日期。用户点其他行时也需同步区、街道和时段。
- 全市桩数实际执行的查询补了 `LIMIT 500`，返回的展示 SQL 没有这个限制。[执行节点](../backend/app/agents/graph/nodes/execute_tools.py#L371)执行 `guard.rewritten_sql`，展示优先用校验前的 `display_sql`。应使用最终 SQL 和同一组绑定参数生成一份可复算的展示副本。
- 对比题应让 `intent=compare` 优先于通用的两列自动选图规则。可保留手动图表切换，单独核验默认视图。

**5．澄清和历史恢复可能改变问题。** 模拟重启和历史分支复现。

问“杨浦区的负荷是多少”，选日均负荷。正常延续查询杨浦区，模拟进程重启后只剩选项文字，结果变成全市。[前端提交澄清](../frontend/src/stores/chatThread.ts#L975)和[后端恢复](../backend/app/agents/orchestrator.py#L362)需要保留原问题和有效范围。找不到检查点时应重新请求澄清或用保存的原题重建，避免把选项当成完整新题。另需覆盖从旧回答开分支、切换日期后追问和超过 6 条历史后的重启恢复。

**6．模型模式与实际执行方式要对齐。** 源码确认。

[路由判断](../backend/app/agents/graph/nodes/route.py#L450)允许模型已配置且 JSON 能力可用时自动探索，即使请求写着 `strict`。这是代码中明确存在的自动路由策略，探索分支仍执行 AST 检查。[探索查询](../backend/app/agents/graph/nodes/execute_tools.py#L161)传入的 `params` 为空，与常规分支绑定用户取值的方式有差异。应明确 strict 的对外含义，若承诺仅执行受控语义就限制自动切换。探索 SQL 也需要核对用户取值的绑定、模型失败提示和实际来源。模型名称应来自配置或调用记录，当前呈现层有固定的 DeepSeek 标签。

### 第三批　联调 P3 和 P4 时核对范围

| 现象及证据 | 原因和修复方向 |
|---|---|
| 模拟 00:00 为 100 kW、00:15 为 200 kW。问“全市实时负荷曲线”，回答 00:15 为 **100 kW** | [工具](../backend/app/agents/tools.py#L546)从最后一行取时间，[回答模板](../backend/app/agents/graph/nodes/present.py#L368)从第一行取值。应从同一条窗口记录取时间、值和定位参数 |
| 问“9 月 7 日 18 点实时负荷是多少”，工具收到 `overview` 和空过滤条件，模拟结果返回 00:15 的值，链接仍为第 73 段 | [实时路由](../backend/app/agents/graph/nodes/route.py#L311)漏传日期和时段。保留明确时间，无法查询该窗口时说明缺失，区分“最新”和“指定窗口” |
| 全市级实时告警可能在问数中消失，源代码检查 | [告警生成](../backend/app/services/realtime/__init__.py#L942)可写入空网格号，[问数查询](../backend/app/agents/hive/mysql_ro.py#L437)使用网格内连接。全市查询需保留空网格号的记录，分区查询单独处理归属 |
| 问“杨浦区 9 月 7 日预测 WAPE 是多少”，模拟读取真实批次的全量统计，模板把 **42.09%** 标作杨浦区。按仓库预测工件复算，杨浦区同口径约 **37.01%** | [预测服务](../backend/app/services/forecast/service.py#L293)的 `overview` 返回整批指标，未按请求地区重算。应对筛选后的有效网格与时段重新计算，或明确只支持全市。WAPE 为绝对误差之和除以实际值绝对值之和，不能简单平均各区百分比 |

以上跨模块问题宜和 P3、P4 负责人一起对账。P2 负责把用户指定的条件传完整，并确保回答与返回数据的实际范围一致。上游若只提供全市统计，P2 应如实标明可用范围。

## 6　从哪里读代码，如何证明修好了

### 建议的断点顺序

| 断点 | 需要回答的问题 | 最快的判断办法 |
|---|---|---|
| [前端发起请求](../frontend/src/api/chat.ts#L185) → [API](../backend/app/api/v1/chat.py#L282) | 有没有到后端 | 看数据源开关、请求正文、父轮 ID |
| [理解](../backend/app/agents/graph/nodes/understand.py#L1004) → [历史合并](../backend/app/agents/graph/memory.py#L101) | 用户条件在哪一步丢失 | 比对本轮提取、父轮条件、最终槽位 |
| [解析](../backend/app/agents/semantic/parser.py#L369) → [选表](../backend/app/agents/semantic/router.py#L23) → [编译](../backend/app/agents/semantic/compiler.py#L97) | 是否仍在回答原问题 | 检查返回指标、筛选、分组、排序、限制和参数 |
| [执行](../backend/app/agents/graph/nodes/execute_tools.py#L338) → [数据库端口](../backend/app/agents/hive/mysql_ro.py#L271) | 实际执行了什么 | 对照改写后的 SQL、绑定值、来源、行数和首行 |
| [核验](../backend/app/agents/graph/nodes/verify.py#L138) → [回答](../backend/app/agents/graph/nodes/present.py#L599) | 数据有没有在展示时改变 | 并排看 `rows`、`facts`、模板句、最终句及 `link` |

### 建议补进回归集的断言

1. [词典测试](../backend/tests/agents/test_lexicon.py)同时覆盖“有桩网格”“有桩的网格”“有充电桩的网格”“全部网格”。既断言指标，还要断言是否真的带了对应条件。
2. [语义编译测试](../backend/tests/agents/test_semantic_compiler.py)用一小份有桩、无桩、正常桩和非正常桩并存的数据，验证最终执行结果。阈值测试增加恰好 1%、略低于和略高于 1% 三行。
3. [完整状态图测试](../backend/tests/agents/test_graph_flow.py)比较“追问”与“完整重问”两种路径的查询条件、结果和单位，覆盖换区、切回全市、日期控件变化、排名和清空时段。
4. [模型路由测试](../backend/tests/agents/test_supervisor_routing.py)模拟返回错数、错单位、错地区、空文本和超时。验证最终答案、降级说明和检查标记，避免只断言模型被调用。
5. [历史恢复测试](../backend/tests/agents/test_sqlite_history.py)加入在澄清时重启、从旧回答追问、同一会话并列分支。核验恢复后的条件与中断前一致。
6. 真实联调时关闭前端 Mock，在只读 MySQL 上重放九题，记录问题、参数、实际 SQL、结果、图表和跳转。模型关闭和开启各跑一轮。额外检查空结果、超时、模型故障与无可用数据源，四者应给出不同说明。

**答辩可以按这个顺序讲。** 先展示“杨浦区负载率超过 1% 的网格有几个”，解释选网格表的理由，并展开 SQL。再说明切换到浦东时哪些字段应该保留。最后展示一条需要澄清的“负荷”问题，以及一条没有数据的问题。这样可以把自然语言理解、业务口径、工具执行、上下文管理和结果可信度连成一个完整例子。修复前应把失效的追问明确作为已知问题展示。
