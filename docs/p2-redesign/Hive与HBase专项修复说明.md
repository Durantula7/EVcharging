# Hive / HBase 专项修复说明

日期：2026-12-30 · 分支：`fix/hive-hbase-routing-errors`（基线 `feat/c-react@96647ca`）
范围：除 D11（零 LLM 高频快路径，属性能优化、不影响结果）外的 Hive / HBase 与相关可诊断性问题。

## 1. 修复内容

| 原编号 | 修改 |
|---|---|
| D01 / X04 | `HiveQueryTool` 将 Hive 超时/不可达/未配置转为结构化安全错误（`error_kind`、真实 `elapsed_ms`、具体 host:port 与未改用 MySQL 的说明）；`display_error` 保留已翻译的安全 Hive 消息，不再用异常类名泛化 |
| D02 | `sql_timeout` 区分引擎：MySQL 维持 10 秒硬上限；Hive 遵循 `hive_query_timeout_sec`（默认 30 秒，受整轮剩余预算限制）；`HiveQueryTool` schema 上限改为 60 秒，默认超时取 Hive 配置 |
| D10 | `query_data` 在 MySQL/Hive 均可用时传 `source_hint="auto"`，使标准题走 MySQL、多日同期自动偏好 Hive 的规则与业务 `Reader` 一致；Hive 暂不可用时回退 MySQL 会写入 `source_note`（trace/limitations），显式 `hive` 不静默改源 |
| X05 | 显式 Hive 查询遇到来源 `unavailable`/`timeout` 且本轮无有效结果时，返回 `clarify`（`slot="source_fallback"`），选项“改用 MySQL 重试 / 不切换”。用户确认后由宿主用原委派条件重放查询（`source=mysql, exclude=[hive]`），在 trace 中记录真实来源；拒绝则不读 MySQL。`history.py` 保存 `pending_source_switch` 以支持跨 turn resume |
| D12 | 新增确定性点查路由：单网格 + 最新快照（`date` 缺省或 `2026-09-07`）+ `grid_latest` 支持的日粒度指标 → HBase `cpw:grid_latest`；显式 MySQL 或无 HBase 权限时保持原路径；HBase 不可用且未显式要求时由 `HBaseLookupTool` 回退 MySQL 并披露 |
| D13 | 新增 `cpw:grid_15min`（rowkey `grid_id\|date\|slot(2位)`）：`hbase_repo` 增加 `scan_grid_15min`（单点或按日前缀扫描）；`ports`/`AuthorizedPorts`/`AgentPorts`/`SamplePorts` 增加 `grid_scan`；`HBaseLookupTool` 与 MySQL 回退支持 `grid_15min`；`load_hbase.py` 增加 `--with-grid-15min`（可用 `--grid-15min-grid` 限定单网格）装载 `dws_panel`。单网格 + 指定日期 + slot 点查、以及单网格单日 `charge_load_kw` 96 段曲线可确定性走 HBase；缺失观测保留为空并支持“实测值缺失”核验，不按零填充 |
| X03 兼容 | 工具内部沿用 `hive_query` 名以兼容旧 trace/归档，展示与执行按实际 `engine/source` 区分 |

## 2. 测试

- 新增 `backend/tests/agents/test_hive_hbase_routing.py`：显式 Hive 不可达 → clarify → 拒绝不切换 / 确认后 MySQL 重放；单网格最新快照走 `grid_latest`；单网格日期+slot 点查走 `grid_15min`；单网格单日 96 段曲线走 `grid_15min` 前缀扫描；Hive 超时安全消息与真实耗时。
- 调整旧断言：Hive 超时上限从 10 秒改为配置值（`test_dual_runtime.py`、`test_p2_adapters.py`）；显式 Hive 超时现在返回可确认切换的 `clarify`（`test_conversation.py`）；实时旧窗浏览接受 `review` 视图状态（`test_realtime_api.py`）。
- 本地回归：`backend/tests/agents` 703 passed（新增 5 项）、`backend/tests/realtime` 27 passed、`backend/tests/forecast backend/tests/history tests/test_p2_release_gates.py` 30 passed；`compileall` 通过。

## 3. 环境前提与未关闭事项

- **真实 Hive/HBase 联验**仍需启动对应容器/集群（`docker compose --profile hive/hbase ...`），运行 `python -m app.agents.hive.probe` 与健康检查；当前环境这两个服务均未运行，因此测试使用 SamplePorts/mock 与单元替身。
- `cpw:grid_15min` 默认不装载以保持脚本轻量；需要网格分时/历史点查时执行：
  `.\\.venv\\Scripts\\python.exe infra\\etl\\load_hbase.py --with-grid-15min`（或加 `--grid-15min-grid 125_120` 只装单网格）。
- D11 按用户确认忽略（不新增零 LLM 快路径，不影响结果正确性）。
- D04 的人工签核、Q26 缺字段样例（保留 partial，另有正例）、H2 舍入差异（495,763.025 → .03 与旧清单 .02）不在本次代码修改范围。
