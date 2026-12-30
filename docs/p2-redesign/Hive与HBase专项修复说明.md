# Hive / HBase 专项修复说明

日期：2026-12-30 · 分支：`fix/hive-hbase-routing-errors`（基线 `feat/c-react@96647ca`）
范围：除 D11（零 LLM 高频快路径，属性能优化、不影响结果）外的 Hive / HBase 与相关可诊断性问题。

## 1. 修复内容

| 原编号 | 修改 |
|---|---|
| D01 / X04 | `SqlQueryTool`（兼容别名 `HiveQueryTool`）将 Hive 超时/不可达/未配置转为结构化安全错误（`error_kind`、真实 `elapsed_ms`、具体 host:port 与未改用 MySQL 的说明）；`display_error` 保留已翻译的安全 Hive 消息，不再用异常类名泛化 |
| D02 | `sql_timeout` 区分引擎：MySQL 维持 10 秒硬上限；Hive 遵循 `hive_query_timeout_sec`（默认 30 秒，受整轮剩余预算限制）；`SqlQueryTool` schema 上限改为 60 秒，默认超时取 Hive 配置 |
| D10 | `query_data` 在 MySQL/Hive 均可用时传 `source_hint="auto"`，使标准题走 MySQL、多日同期自动偏好 Hive 的规则与业务 `Reader` 一致；Hive 暂不可用时回退 MySQL 会写入 `source_note`（trace/limitations），显式 `hive` 不静默改源 |
| X05 | 显式 Hive 查询遇到来源 `unavailable`/`timeout` 且本轮无有效结果时，返回 `clarify`（`slot="source_fallback"`），选项“改用 MySQL 重试 / 不切换”。用户确认后由宿主用原委派条件重放查询（`source=mysql, exclude=[hive]`），在 trace 中记录真实来源；拒绝则不读 MySQL。`history.py` 保存 `pending_source_switch` 以支持跨 turn resume |
| D12 | 新增确定性点查路由：单网格 + 最新快照（`date` 缺省或 `2026-09-07`）+ `grid_latest` 支持的日粒度指标 → HBase `cpw:grid_latest`；显式 MySQL 或无 HBase 权限时保持原路径；HBase 不可用且未显式要求时由 `HBaseLookupTool` 回退 MySQL 并披露 |
| D13 | 新增 `cpw:grid_15min`（rowkey `grid_id\|date\|slot(2位)`）：`hbase_repo` 增加 `scan_grid_15min`（单点或按日前缀扫描）；`ports`/`AuthorizedPorts`/`AgentPorts`/`SamplePorts` 增加 `grid_scan`；`HBaseLookupTool` 与 MySQL 回退支持 `grid_15min`；`load_hbase.py` 增加 `--with-grid-15min`（可用 `--grid-15min-grid` 限定单网格）装载 `dws_panel`。单网格 + 指定日期 + slot 点查、以及单网格单日 `charge_load_kw` 96 段曲线可确定性走 HBase；缺失观测保留为空并支持“实测值缺失”核验，不按零填充 |
| X03 兼容 | 初版为兼容旧 trace 暂沿用 `hive_query` 内部名；后续已正名为 `sql_query`（`HiveQueryTool`/`SqlQueryTool` 类与旧 registry key 保留兼容别名），展示与执行仍按实际 `engine/source` 区分 |

## 2. 测试

- 新增 `backend/tests/agents/test_hive_hbase_routing.py`：显式 Hive 不可达 → clarify → 拒绝不切换 / 确认后 MySQL 重放；单网格最新快照走 `grid_latest`；单网格日期+slot 点查走 `grid_15min`；单网格单日 96 段曲线走 `grid_15min` 前缀扫描；Hive 超时安全消息与真实耗时。
- 调整旧断言：Hive 超时上限从 10 秒改为配置值（`test_dual_runtime.py`、`test_p2_adapters.py`）；显式 Hive 超时现在返回可确认切换的 `clarify`（`test_conversation.py`）；实时旧窗浏览接受 `review` 视图状态（`test_realtime_api.py`）。
- 本地回归：`backend/tests/agents` 703 passed（新增 5 项）、`backend/tests/realtime` 27 passed、`backend/tests/forecast backend/tests/history tests/test_p2_release_gates.py` 30 passed；`compileall` 通过。

## 3. 真实 Hive / HBase 联验（2026-12-30 晚）

Hive/HBase 容器之前只是处于 `Exited` 状态（镜像、卷与数据都在）：

```powershell
docker compose --profile hive --profile hbase up -d
```

启动后实际联验结果：

- `/api/v1/health`：`hive connected=true`（`127.0.0.1:10010 reachable (HiveServer2 NOSASL)`）。`hbase` 探针在 `db_mgr` 初始化时缓存，后端进程需重启后才会显示 `connected=true`；直连 Thrift 9090 已正常。
- `python -m app.agents.hive.probe`：`connected=true`、`read_only_verified=true`、`missing_tables_count=0`（18 个 `cpw_app` 视图都在；6 项列差异为视图兼容提示）。
- 真实 Hive（经 `AgentPorts` 与编排器固定决策）：
  - `SELECT COUNT(*) FROM cpw_app.dim_grid` = 28,110，约 14.9 秒；7 天 `dws_panel` 全市车流量合计 139,209,436 辆次（Hive 约 13.9–22.8 秒，trace `engine=hive`、`source=HiveServer2 cpw_app.dws_panel`）；9/1 单日 20,832,904 辆（12.38 秒）。
  - 以前 10 秒硬上限下这些查询必然 `TIMEOUT`；本次 30 秒 Hive 预算调整后真实查询成功。
- 真实 HBase（Thrift 9090）：
  - 现有表 `cpw:grid_latest`（125_120 一条）、`cpw:street_daily`（长海路街道一条）、`cpw:street_15min`（96 段）读取正常。
  - 使用本分支新增参数执行 `load_hbase.py --with-grid-15min --grid-15min-grid 125_120` 创建并装载 `cpw:grid_15min`（672 行 = 7 天 × 96 段）。
  - `AgentPorts.grid_scan("125_120","2026-09-02",slot=79)` 返回 1 行（`charge_load_kw=143.8`）；同日全天下缀扫描返回 96 行。
  - 经编排器固定决策：单网格最新快照命中 `hbase_lookup / engine=hbase / source=HBase cpw:grid_latest`（73.12 kW）；单网格 2026-09-02 19:30 命中 `hbase_lookup / engine=hbase / source=HBase cpw:grid_15min`（143.80 kW，约 0.07 秒）。

## 4. 环境前提与未关闭事项

- 本次真实联验已覆盖 Hive 探针、Hive 聚合查询与 HBase 现有表 + 新 `grid_15min` 点查/曲线；`cpw:grid_15min` 只装载了 `125_120` 作为联验样本，完整网格装载使用 `load_hbase.py --with-grid-15min`（3,360,000 行，耗时较长）。
- 若 `/api/v1/health` 仍显示 hbase 未连接，重启后端进程即可刷新启动时缓存的 `hbase_ready`。
- D11 按用户确认忽略（不新增零 LLM 快路径，不影响结果正确性）。
- D04 的人工签核、Q26 缺字段样例（保留 partial，另有正例）、H2 舍入差异（495,763.025 → .03 与旧清单 .02）不在本次代码修改范围。

## 5. 后续实现：SQL 工具正名与 Spark 自动导入（2026-12-30）

### 5.1 `sql_query` 正名与兼容

- `backend/app/agents/tools.py`：新增 `SqlQueryTool`（`tool_name="sql_query"`），`HiveQueryTool = SqlQueryTool`、`HiveQueryTool` 导入名保留为兼容别名；`build_default_tool_registry` 仍严格返回 4 个工具，key 为 `sql_query / hbase_lookup / realtime_stats / forecast_lookup`。新增 `canonical_tool_name`、`is_sql_tool`、`resolve_sql_tool`，兼容旧 `hive_query` registry / 旧状态中的工具名。
- `strategies.py`、`business/reader.py`：所有新执行与 trace 统一写 `tool="sql_query"`、`engine=mysql|hive`；旧 `hive_query` 状态/registry 可执行但 trace 归一为 `sql_query`。`hive_query_timeout_sec` 配置名保持不变。
- 前端 `EvidencePanel.vue`：由 `toolLabel(tool, engine)` 按实际 engine 优先展示；`sql_query` 与归档 `hive_query` 在无 engine 时均显示“SQL 查询”，不暴露原始工具名。mocks 改为 `sql_query`，测试同时覆盖新旧工具名兼容。

### 5.2 Spark 自动导入与幂等

- `infra/spark/sync_hive_to_mysql.py`：去掉整表 `mode=overwrite, truncate=true`，改为：
  1. 读取 Hive ADS ORC，校验非空、日期/业务主键非空、业务主键唯一；
  2. Spark JDBC 写入 `CREATE TABLE ... LIKE` 的 staging 表（同列类型与主键）；
  3. 单 MySQL 事务内按 staging 中出现的 `date` 删除目标对应日期并插入，逐日核对行数后提交，失败回滚并清理 staging；
  4. Hive 未包含的日期保持不变，重复同步同一快照的校验和一致。
- `setup.ps1` 的 `-WithHive` 流程新增 `Invoke-SparkAdsSync`：Hive 校验/构建通过后自动执行 Spark JDBC 回写，并复核 MySQL 7 天 ADS 完整性；`dws_panel`、4 张 DIM 仍由 Python ETL 写入，HBase 三表仍由 `load_hbase.py` 投影装载（75 秒级全量 Spark 同步不进入默认 `start.ps1`）。
- 真实联验（2026-12-30，真实 Hive/Spark/MySQL）：
  - 独立全量运行两次：7 表 395,381 行，耗时 35.4s / 37.4s；两次 7 表 `CHECKSUM TABLE` 完全一致，无 staging 残留。
  - 日期隔离：在 `ads_kpi` 临时加入 `2026-09-08` 行后只同步 `ads_kpi`，该行保留，Hive 7 天数据替换正确；清理后校验和恢复。
  - 自动路径：实际执行 `powershell -File setup.ps1 -WithHive`，退出码 0；Spark 回写 7 表耗时 68.9s，随后 `[OK] Spark JDBC 回写完成，MySQL 7 天 ADS 完整性复核通过`，并启动 `evcharging-spark` 常驻容器。
- 回归结果（2026-12-30）：`pytest backend/tests -q` **763 passed, 15 skipped**；`unittest discover -s tests -q` **15 passed**；`npm test` **128 passed**；`npm run typecheck` 通过；`compileall` 通过。

## 6. Hive 查询性能优化（2026-12-30）

### 6.1 原因定位

- HiveServer2 日志显示 `read_hive()` 每次新建 PyHive 连接、查询结束立即关闭；连接关闭时非默认 Tez Session 被销毁（`Closing tez session if not default ... isDefault=false`），下一条查询重新 `Opening new Tez Session` 并启动 YARN AM/容器。
- `dws_panel` 7 天 ORC 压缩后约 30MB（单日约 4.3MB），`dim_grid` 仅 2.8 万行；10–20 秒耗时主要来自反复启动 Tez 会话与任务容器，不是扫描计算。
- `hive-site.xml` 原先 `hive.server2.tez.initialize.default.sessions=false`、`hive.vectorized.execution.enabled=false`。
- `EXPLAIN FORMATTED` 验证单日 `date` 过滤的 `HiveTableScan` 统计仅 480,000 行（已裁到 1 个 `dt` 分区），分区裁剪已生效，无需改写 SQL 加 `dt`。

### 6.2 已实现修改

- `backend/app/agents/hive/warehouse.py`：
  - 新增 `HiveSessionPool`：每个 `AgentPorts` 一个池（`HIVE_SESSION_POOL_SIZE` 默认 1、范围 0–4；`HIVE_SESSION_IDLE_SEC` 默认 600s，0 表示不保留空闲连接）；成功查询归还连接以复用 HiveServer2 Session 和 Tez Session；超时/取消/异常丢弃连接；复用连接遇到会话失效等传输错误自动换新连接重试一次；按每次查询剩余预算调整底层 socket 超时；会话 `hive.query.timeout.seconds` 固定为配置最大值，客户端仍按剩余预算轮询/取消；`close_all_hive_pools()` 在应用退出时关闭空闲连接。
  - `read_hive(..., pool=None)` 兼容直接调用（不传池时仍单次连接）；`_connect` 记录底层 socket 供复用连接调整超时。
- `backend/app/agents/hive/mysql_ro.py`：`AgentPorts` 持有 `HiveSessionPool` 并在 `select('hive')` 传入；不改变 SQL 护栏、超时错误、显式 Hive 失败 clarify、自动 Hive 回退 MySQL 等契约。
- `backend/app/agents/settings.py`、`.env.example`：新增 `HIVE_SESSION_POOL_SIZE=1`、`HIVE_SESSION_IDLE_SEC=600`。
- `backend/app/main.py`：FastAPI shutdown 时调用 `close_all_hive_pools()`。
- `infra/hive/conf-cluster/hive-site.xml`：`hive.server2.tez.initialize.default.sessions=true`、`hive.server2.tez.default.queues=default`（保留 `sessions.per.default.queue=1`）、`hive.vectorized.execution.enabled=true`、`hive.vectorized.execution.reduce.enabled=true`。修改后需 `docker compose restart hive`；启动日志出现 `Created new tez session for queue: default` / `Opening new Tez Session`。

### 6.3 真实联验结果

真实 Hive/Tez/YARN/MySQL 环境，同一 `AgentPorts` 池先热身 1 次，再连续运行 3 轮：

| 查询 | 优化前（每查询新连接） | 优化后（3 轮，中位数/范围） | 结果 |
|---|---:|---:|---|
| `SELECT COUNT(*) FROM cpw_app.dim_grid` | 10.72s | 4.41s（4.19–4.84s） | 28,110 |
| 9/1 单日 `SUM(veh_count)` | 15.17s | 1.42s（1.15–5.04s） | 20,832,904 |
| 9/1–9/7 `SUM(veh_count)` | 19.03s | 3.14s（1.19–7.23s） | 139,209,436 |

- HiveServer2 日志确认连续多条查询共用同一个默认 Tez Session（`application_1798625997602_0015` 的 `dag_..._1..6`），不再逐查询销毁重建。
- 冷启动首条 Hive 查询约 8.2s（优化前约 12–15s）；后续稳定窗口约 1–5s，YARN 任务容器复用后连续查询可降至约 1.2s。
- 编排器端到端：`用 hive 查询 2026年9月1日全市车流量的总量` 5.71s，`长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？` 9.28s，trace 仍为 `sql_query / engine=hive`，答案口径不变。
- 超时恢复：`timeout_s=0.2` 查询在 0.22s 返回 `Hive 查询执行超时` 并丢弃连接；随后正常查询重建会话并成功返回 28,110（约 5.16s），未复用半取消连接。
- 回归（2026-12-30）：新增 `backend/tests/agents/test_hive_session_pool.py`（复用、陈旧连接重试、超时丢弃、禁用池、`AgentPorts` 集成与关闭）；`pytest backend/tests -q` **768 passed, 15 skipped**；`unittest discover -s tests -q` **15 passed**；`compileall` 通过。
