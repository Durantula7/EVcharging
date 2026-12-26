# 前后端与跨模块 API 契约规范 (`api-contract.md`)

> **文档定位**：成员 A（前端）、成员 B（预测接口）、成员 C（Agent 问数接口）与三人共建公共底座之间的**唯一接口协议**。所有接口均由 FastAPI 在 `/api` 前缀下统一提供，支持自动生成 OpenAPI 文档（`http://127.0.0.1:8000/docs`）。

---

## 一、全局统一约定

### 1.1 成功响应信封（Envelope）
所有 JSON 接口均携带 `meta` 追溯头：
```json
{
  "meta": {
    "data_time": "2026-09-07T23:45:00Z",
    "source": "cpw_app.ads_kpi",
    "placeholder": false
  },
  "data": {}
}
```
- `placeholder: true`：当 P4 预测处于占位模式（`FORECAST_MODE=placeholder`）时必须显式置 `true`，前端据此渲染占位标识。

### 1.2 统一错误响应体（4xx / 5xx）
```json
{
  "code": "HTTP_422",
  "message": "人类可读中文或明确错误描述（严禁暴露底层 Python 堆栈）",
  "detail": null
}
```

### 1.3 统一响应头与缓存策略
- 响应头必带：`X-Request-Id`、`X-Elapsed-Ms`。
- 进程内 TTL 缓存：历史/离线类端点 **60 秒**（键含全部 query 参数）；实时类端点 **5 秒**。

---

## 二、健康检查与历史离线接口（P1 · 公共底座共建）

路由文件：`backend/app/api/v1/health.py`、`backend/app/api/v1/history.py`

| 方法与路径 | 查询参数 | 返回核心字段 (`data`) | 来源表 / 降级说明 |
|---|---|---|---|
| `GET /api/healthz` | 无 | `status`, `run_mode`, `realtime_source_mode`, `forecast_mode`, `llm_enabled`, `hbase_enabled`, `raw_data_available`, `cache_entries` | 无 DB 依赖，冷启动必通 |
| `GET /api/overview` | `data_date`（默认 `2026-09-07`） | `kpi`（7 张卡含公式/来源表）、`districts`（16 区排名）、`daily_trend`（7 日趋势） | `ads_kpi`, `ads_district_supply` |
| `GET /api/timeseries` | `data_date`, `district?`, `street?` | `slots[1..96]`（`p96`, `charge_load`, `veh`, `chg_veh`, `missing_ratio`）+ `outage_window: [69, 80]` | `ads_street_15min` / `dws_panel` |
| `GET /api/pile/structure` | 无 | `groups`（`ac`/`dc`/`v2g`/`inf` 四组的 `pile_cnt`, `cnt_ratio`, `capacity_kw`, `cap_ratio`） | `dim_pile_info` |
| `GET /api/heatmap` | `slot`（`0..96`）, `metric`, `mode`（`grid`/`district`） | `slot=0` 返回全量 28,110 格快照（6 指标）；`slot=1..96` 返回 5,000 有桩格分时（6 指标）+ `p99_vmax` | `ads_grid_latest`, `ads_grid_heatmap` |
| `GET /api/grid/{grid_id}` | 路径参数 `grid_id` | 网格编号、区、街道 + ≥8 字段（日充电量、日均功率、装机容量、平均负载率 `÷96`、桩数、日均车流、日均充电车、车桩比） | `ads_grid_latest` + `dim_grid` |
| `GET /api/streets` | `district?`, `top_n`（默认 10） | 街道 TopN 列表（日充电量、峰值、桩数、所属区） | `ads_street_daily` |
| `GET /api/street/{district}/{street}` | 路径参数 | 该街道 96 时段分时曲线 + 7 日汇总 | 优先 HBase `cpw:street_15min` 前缀扫描，不可用自动降级 MySQL |
| `GET /api/supply/gap` | 无 | `top50_gap`、`idle_grids`、`degeneracy_note`（旧公式 `25.0` 退化与修正说明） | `ads_grid_gap` |
| `GET /api/quality` | 无 | 双口径容量差 `2.83%`、故障窗口 `slot 69–80` 缺测率、脏数据审计计数、三侧对账中位差 `0.0 kW` | `ads_quality_audit` |

---

## 三、实时流与告警接口（P3 · 公共底座共建）

路由文件：`backend/app/api/v1/realtime.py`

| 方法与路径 | 参数 / 请求体 | 返回核心字段与行为约束 |
|---|---|---|
| `GET /api/realtime/overview` | 无 | `status`（`running`/`stale`/`waiting`，统一按 `last_update > 8s` 判 `stale`）、`window_start`, `window_end`, `last_update`, `realtime`（实时聚合值）、`offline_compare`（离线同窗口并排值与差值） |
| `GET /api/realtime/heatmap` | 无 | 当前窗口 5,000 有桩格实时热力帧（与 `/api/heatmap` 同构） |
| `GET /api/realtime/alerts` | `limit?`, `acked?` | 告警列表（含 `alert_id`, `rule_id`, `grid_id`, `slot`, `level`, `acked`, `created_at`） |
| `POST /api/realtime/alerts/{alert_id}/ack` | 路径参数 `alert_id` | 标记单条告警已读并返回最新状态 |
| `GET /api/realtime/rules` | 无 | 返回 `rt_rule_config` 全部规则（`R-OVERLOAD` p0、`R-CITY_PEAK` p1、`R-MISSING` p1、`R-UTIL_LOW` p2） |
| `PUT /api/realtime/rules/{rule_id}` | `{ "threshold": number, "enabled"?: bool }` | 修改 `p1` 规则阈值后立即重算告警；**试图关闭或修改 `R-OVERLOAD` (p0) 必须返回 HTTP 400/422 拒绝** |
| `GET /api/realtime/state` | 无 | 轻量状态心跳（供前端断流检测） |
| `GET /api/realtime/stream` | SSE 长连接 | `text/event-stream` 推送窗口指标与告警增量事件 |

---

## 四、预测与预警接口（P4 · 成员 B 负责）

路由文件：`backend/app/api/v1/forecast.py` · 服务层：`backend/app/services/forecast/`

| 方法与路径 | 参数 / 请求体 | 返回核心字段与行为约束 |
|---|---|---|
| `GET /api/forecast` | `data_date`, `slot`（`1..96`） | `series`（96 点 `pred_sum` vs `actual_sum` + `ci_low`/`ci_high` 误差带）、`lookahead_4slots`（未来 4 个时段 `overload`/`queue`/`normal`/`missing` 预警等级）、`alerts`（预警列表）；`meta.placeholder` 如实声明 |
| `GET /api/forecast/metrics` | 无 | 主线 Swin-MoE（`WAPE 51.77%`, `MAE 10.32`, `RMSE 30.41`）、`_no_gap`（`47.17%`）、三条基线（`grid_slot_mean 56.95%` / `lag96` / `global_mean`）与误差带计算方法说明 |
| `GET /api/forecast/heatmap` | `slot`（`1..96`） | 指定时段 5,000 有桩格预测负荷（与历史/实时热力同构，支持地图三源同框） |
| `PUT /api/forecast/rules` | `{ "overload_ratio": 0.9, "queue_ratio": 0.8 }` | 动态更新过载/排队阈值并立刻重算未来 4 时段预警等级与告警列表 |
| `POST /api/forecast/alerts/{alert_id}/ack` | 路径参数 `alert_id` | 确认/消除预测预警条目 |

---

## 五、智能问数与 Agent 接口（P2 · 成员 C 负责）

路由文件：`backend/app/api/v1/chat.py` · 引擎层：`backend/app/agents/`

| 方法与路径 | 请求体 | 返回契约 |
|---|---|---|
| `GET /api/chat/health` | 无 | `{ status, llm_enabled, llm_model, whitelist_tables: 18, max_rows: 500 }` |
| `POST /api/chat` | `{ "question": "17:45 负荷最高的网格", "session_id"?: "..." }` | 返回 `{ meta, sql, rows, chart_type, conclusion, link, trace }` |

`POST /api/chat` 响应示例：
```json
{
  "meta": { "data_time": "2026-09-07T23:45:00Z", "source": "cpw_app.ads_grid_heatmap", "placeholder": false },
  "sql": "SELECT grid_id, xzq_name, charge_load FROM ads_grid_heatmap WHERE slot = %s ORDER BY charge_load DESC LIMIT 1",
  "rows": [{ "grid_id": "107_157", "xzq_name": "杨浦区", "charge_load": 1784.0 }],
  "chart_type": "single",
  "conclusion": "17:45（slot 72）负荷最高的网格为杨浦区 107_157，充电负荷 1,784.0 kW。",
  "link": { "focus": "杨浦区", "slot": 72, "grid": "107_157" },
  "trace": { "path": "template", "intent": "ranking", "elapsed_ms": 14.2, "fallback_notice": null }
}
```
- **安全与无幻觉硬约束**：`sql` 必须经过 6 道 AST 校验并在只读账号 `cpw_ro` 上真实执行；空结果时 `rows=[]` 且 `conclusion` 如实回复「没有找到相关数据」；LLM 不可用时 `trace.fallback_notice = "未使用模型，按规则生成"`。
- **P2 → P1 联动约定**：前端点击「定位到大屏」使用 `link` 跳转 `/?focus=<区>&street=<街道>&slot=<时段>&grid=<网格>`。
