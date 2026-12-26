# 团队关键技术决策记录 (`decisions.md`)

> 唯一 HTTP API 契约（27 个操作）、内部调用接口（§7）与指标口径（§11）以根目录 **[`开发与协作指南.md`](../开发与协作指南.md)（v1.2 定稿版）** 为准。

---

## ADR-01：v1.2 三人分工与目录边界
- **决策**：严格按指南 v1.2 §3 划界——**A** 负责 `frontend/`（4 独立页 `src/pages/{history,realtime,forecast,chat}` 与 `src/components/{map,charts,layout}`）；**B** 负责公共基座、18 个公共/历史/实时 API、`data_sources/ports.py`、`sql/{warehouse,serving,realtime}`、`infra/`、`realtime/` 与 Docker Compose；**C** 负责 9 个预测/问数 API、`agents/{master,hive,hbase,realtime,forecast}`、`services/forecast/`、`sql/forecast/` 与 `scripts/forecast/`。

## ADR-02：27 个 `/api/v1` 操作与统一信封
- **决策**：总路由 `backend/app/api/router.py` 只挂一次 `/api/v1`，暴露精确 27 个业务操作（B 18 个 + C 9 个），含 v1.2 新增的 `GET /api/v1/meta/metrics`、`GET /api/v1/realtime/timeseries`、`GET /api/v1/forecast/grid/{grid_id}` 以及按规则 ID 更新的 `PUT /api/v1/forecast/rules/{rule_id}`；`POST /api/v1/chat/turn` 同时返回 `plan`（任务步骤）与 `trace`（真实执行记录）。

## ADR-03：时间时段与 18 表白名单口径锁定
- **决策**：全系统统一 `slot = 1 + floor((hour * 60 + minute) / 15)`（`18:00 -> slot 73`、`17:45 -> slot 72`）；Agent 只读白名单严格锁定指南 v1.2 §7.1 的 18 张逻辑表/视图（`01–15` 由 B 交付，`16–18` 由 C 交付）。

## ADR-04：Kafka 双 Listener 与分侧窗口输出
- **决策**：`docker-compose.yml` 采用服务名 `broker`（对外 `localhost:9092`，对容器内 `broker:19092`）与 `jobmanager`/`taskmanager`（挂载 `./infra/flink:/opt/flink/sql:ro`）；Flink SQL 采用车/网分侧独立输出至 `cpw-window-agg`，避免 `INNER JOIN` 丢弃单侧有效网格。

## ADR-05：3.54 GB 原始数据目录联接与双层路径兼容
- **决策**：`01-数据/` 经目录联接挂载至仓库根并在 `.gitignore` 同时屏蔽 `01-数据` 与 `01-数据/`；`path_resolver.py` 与 `realtime/gen_10s_stream.py` 均兼容 `ods/vehicle/dt=20260903~20260907` 双层目录。
