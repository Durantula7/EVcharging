"""P3 realtime service (Role B, v1.2 §10.4 & §11.5).

Covers:
- reading rt_grid_15min / rt_alert / rt_rule_config / rt_stream_state for 7 realtime APIs
- consuming Flink window messages -> rt_grid_15min (5,000 piled-grid skeleton)
- rule evaluation & recomputation (R-OVERLOAD p0, R-CITY-PEAK p1, R-MISSING p1)
- stale semantics based on rt_stream_state heartbeat/window updates only
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any

from fastapi import HTTPException

from app.config import get_settings
from app.data_sources.mysql_repo import MySQLRepository
from app.schemas.common import SHANGHAI_TZ

from .stream import STATE_SQL, StreamCursor, StreamStatus, classify_stream_status, finish_marker

REALTIME_METRICS: dict[str, dict[str, str]] = {
    "charge_load_kw": {"unit": "kW", "label": "充电负荷"},
    "veh_count": {"unit": "辆", "label": "车辆数"},
    "charging_veh_count": {"unit": "辆", "label": "充电车辆数"},
    "load_ratio": {"unit": "ratio", "label": "负载率"},
    "online_pile_count": {"unit": "根", "label": "在线桩数"},
}
RULE_ORDER = ("R-OVERLOAD", "R-CITY-PEAK", "R-MISSING", "R-UTIL-LOW")


def _local_now() -> datetime:
    return datetime.now(SHANGHAI_TZ).replace(tzinfo=None)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.replace(microsecond=0).isoformat() + "+08:00"


def _slot_from_dt(dt: datetime) -> int:
    return 1 + (dt.hour * 60 + dt.minute) // 15


def _time_label(slot: int) -> str:
    m = (slot - 1) * 15
    return f"{m // 60:02d}:{m % 60:02d}"


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def _parse_flink_ts(value: str) -> datetime:
    """Parse Flink JSON timestamp ('2026-09-07 09:00:00Z' UTC) to Asia/Shanghai naive datetime."""
    s = str(value).strip()
    if s.endswith("Z"):
        dt = datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc)
        return dt.astimezone(SHANGHAI_TZ).replace(tzinfo=None)
    # tolerate space/ISO strings without explicit timezone: treat as local
    return datetime.fromisoformat(s.replace("T", " "))


def _build_alert_event(
    kind: str, row: dict[str, Any], state: str, published_at: datetime, **extra: Any
) -> dict[str, Any]:
    """Build one cpw-alert event (shared by recompute_alerts and API ack_alert)."""
    event: dict[str, Any] = {
        "event": kind,
        "alert_id": row.get("alert_id"),
        "rule_id": row.get("rule_id"),
        "level": row.get("level"),
        "state": state,
        "grid_id": row.get("grid_id"),
        "district": row.get("district"),
        "street": row.get("street"),
        "window_start": _iso(row.get("window_start")),
        "window_end": _iso(row.get("window_end")),
        "value": _num(row.get("value")),
        "threshold": _num(row.get("threshold")),
        "unit": row.get("unit"),
        "title": row.get("title"),
        "message": row.get("message"),
        "published_at": _iso(published_at),
    }
    event.update(extra)
    return event


def _alert_value_changed(old: Any, new: Any) -> bool:
    if old is None or new is None:
        return old is not new
    try:
        return abs(float(old) - float(new)) > 1e-12
    except (TypeError, ValueError):
        return str(old) != str(new)


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    arr = sorted(values)
    if len(arr) == 1:
        return float(arr[0])
    pos = (len(arr) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(arr[lo])
    return float(arr[lo] + (arr[hi] - arr[lo]) * (pos - lo))


def _read_snapshot(method):
    """Read run markers, data and alerts on the same InnoDB snapshot."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        if not isinstance(self.repo, MySQLRepository) or self.repo.in_transaction:
            return method(self, *args, **kwargs)
        with self.repo.transaction() as tx:
            return method(RealtimeService(tx), *args, **kwargs)
    return wrapped


class RealtimeService:
    """Realtime read/write service shared by FastAPI routes and the Kafka consumer."""

    def __init__(self, repo: MySQLRepository | None = None, alert_sink: Any | None = None) -> None:
        self.settings = get_settings()
        self.repo = repo or MySQLRepository(readonly=False)
        # Optional callback(list[dict]) invoked after alert recomputation with created/updated/deleted
        # alert events; the realtime consumer uses it to publish to Kafka cpw-alert.
        self.alert_sink = alert_sink

    def _emit_events(self, events: list[dict[str, Any]]) -> None:
        """Best-effort publish through alert_sink; Kafka failure never breaks MySQL writes."""
        if self.alert_sink is not None and events:
            try:
                self.alert_sink(events)
            except Exception as exc:  # noqa: BLE001
                print(f"[realtime] alert sink failed: {type(exc).__name__}: {exc}", flush=True)

    # ---------------------------------------------------------------- state
    def cursor(self) -> StreamCursor:
        return StreamCursor.read(self.repo.fetch_all(STATE_SQL))

    def _connection(self, selected: datetime | None = None) -> tuple[dict[str, Any], str]:
        conn = self.cursor().connection(_local_now(), self.settings.realtime_stale_threshold_sec, selected, partial=True)
        return conn, conn["state"]

    def get_connection_state(self, selected: datetime | None = None) -> tuple[dict[str, Any], str]:
        """Public accessor for the stream heartbeat state (same data as overview.connection)."""
        return self._connection(selected)

    def touch_heartbeat(self, detail: str = "heartbeat", *, run_id=None, event_ts=None, last_end_ms=None,
                        window_count=None) -> None:
        now = datetime.fromtimestamp(event_ts / 1000, SHANGHAI_TZ).replace(tzinfo=None) if event_ts else _local_now()
        if detail == "finished" and run_id and last_end_ms:
            detail = finish_marker(last_end_ms, window_count)
        self.repo.execute(
            "INSERT INTO rt_stream_state (state_key,state_value,last_update,detail) VALUES ('heartbeat',%s,%s,%s)"
            " ON DUPLICATE KEY UPDATE state_value=IF(last_update>VALUES(last_update),state_value,VALUES(state_value)),"
            " detail=IF(last_update>VALUES(last_update),detail,VALUES(detail)),"
            " last_update=GREATEST(COALESCE(last_update,VALUES(last_update)),VALUES(last_update))",
            (run_id or "alive", now, detail[:255]),
        )

    def _mark(self, kind, start, run_id):
        if run_id:
            self.repo.execute(
                "INSERT INTO rt_stream_state (state_key,state_value,last_update) VALUES (%s,%s,%s)"
                " ON DUPLICATE KEY UPDATE state_value=VALUES(state_value), last_update=VALUES(last_update)",
                (kind + "/" + start.isoformat(), run_id, _local_now()),
            )

    def _view(self, date, slot):
        cursor = self.cursor()
        if cursor.run_id:
            if slot and not date:
                raise HTTPException(status_code=422, detail="指定 slot 时必须同时提供 date")
            ws = cursor.select(date, slot, partial=True)
            we = ws + timedelta(minutes=15) if ws else None
            phase = "provisional" if ws in cursor.partial else "final"
        else:
            ws, we, exists = self._resolve_window(date, slot, allow_missing=True, include_partial=True)
            ws = ws if exists else None
            phase = self._window_phase(ws) if ws else None
        conn = cursor.connection(_local_now(), self.settings.realtime_stale_threshold_sec, ws, partial=True)
        return conn, ws, we, phase or "final"

    def _window_phase(self, ws: datetime) -> str | None:
        """Return 'final' if completed window exists, else 'provisional' if partial exists."""
        if self.repo.fetch_one("SELECT 1 AS x FROM rt_grid_15min WHERE window_start=%s LIMIT 1", (ws,)):
            return "final"
        if self.repo.fetch_one("SELECT 1 AS x FROM rt_grid_15min_partial WHERE window_start=%s LIMIT 1", (ws,)):
            return "provisional"
        return None

    def _resolve_window(
        self, date: str | None = None, slot: int | None = None, *,
        allow_missing: bool = False, include_partial: bool = False,
    ) -> tuple[datetime | None, datetime | None, bool]:
        """Resolve a window. With include_partial=True the latest open (provisional) window
        is also considered; alerts/timeseries/rule recompute use completed windows only."""
        if slot is not None and not date:
            raise HTTPException(status_code=422, detail="指定 slot 时必须同时提供 date")
        if date and slot is not None:
            if date not in {f"2026-09-{d:02d}" for d in range(1, 8)}:
                raise HTTPException(status_code=422, detail="date 非法，可用范围 2026-09-01 ~ 2026-09-07")
            ws = datetime.fromisoformat(date) + timedelta(minutes=15 * (slot - 1))
            row = self.repo.fetch_one("SELECT MAX(window_end) AS we FROM rt_grid_15min WHERE window_start=%s", (ws,))
            exists = bool(row and row.get("we") is not None)
            we = row.get("we") if exists else ws + timedelta(minutes=15)
            if not exists and include_partial:
                prow = self.repo.fetch_one(
                    "SELECT MAX(window_end) AS we FROM rt_grid_15min_partial WHERE window_start=%s", (ws,)
                )
                if prow and prow.get("we") is not None:
                    return ws, ws + timedelta(minutes=15), True
            if not exists and not allow_missing:
                raise HTTPException(status_code=404, detail=f"窗口 {date} slot {slot} 没有实时数据")
            return ws, we, exists
        union = (
            "SELECT window_start FROM rt_grid_15min UNION SELECT window_start FROM rt_grid_15min_partial"
            if include_partial else "SELECT window_start FROM rt_grid_15min"
        )
        if date and slot is None:
            row = self.repo.fetch_one(
                f"SELECT MAX(t.window_start) AS ws FROM ({union}) t WHERE DATE(t.window_start)=%s", (date,)
            )
        else:
            row = self.repo.fetch_one(f"SELECT MAX(t.window_start) AS ws FROM ({union}) t")
        if not row or row.get("ws") is None:
            return None, None, False
        ws = row["ws"]
        if self._window_phase(ws) == "final":
            we_row = self.repo.fetch_one("SELECT MAX(window_end) AS we FROM rt_grid_15min WHERE window_start=%s", (ws,)) or {}
            return ws, we_row.get("we") or ws + timedelta(minutes=15), True
        # provisional window: contract window_end is the full 15-minute window end
        return ws, ws + timedelta(minutes=15), True

    def _scope_filter(self, scope: str, id: str | None, alias: str = "g") -> tuple[str, list[Any]]:
        if scope == "city":
            return "", []
        if not id:
            raise HTTPException(status_code=422, detail="scope 非 city 时必须提供 id")
        col = {"district": "district", "street": "street", "grid": "grid_id"}[scope]
        return f" AND {alias}.{col}=%s", [id]

    # ---------------------------------------------------------------- overview
    @_read_snapshot
    def get_overview(self, date: str | None = None, slot: int | None = None, scope: str = "city", id: str | None = None) -> dict[str, Any]:
        conn, ws, we, phase = self._view(date, slot)
        empty_metric = lambda k: {"value": None, "unit": REALTIME_METRICS[k]["unit"], "quality": "missing"}
        if ws is None:
            return {
                "date": date,
                "window": None,
                "connection": conn,
                "metrics": {k: empty_metric(k) for k in REALTIME_METRICS},
                "comparison": [],
                "comparison_note": None,
            }
        provisional = phase == "provisional"
        table = "rt_grid_15min_partial" if provisional else "rt_grid_15min"
        miss_power_expr = "0" if provisional else "SUM(r.missing_power)"
        miss_veh_expr = "0" if provisional else "SUM(r.missing_vehicle)"
        scope_sql, scope_params = self._scope_filter(scope, id, "g")
        scope_join = " JOIN dim_grid g ON g.grid_id=r.grid_id" if scope != "city" else ""
        row = self.repo.fetch_one(
            f"SELECT COUNT(*) AS n, COUNT(r.charge_load_kw) AS n_power, {miss_power_expr} AS miss_power,"
            f" SUM(r.charge_load_kw) AS charge_load_kw, COUNT(r.veh_count) AS n_veh, {miss_veh_expr} AS miss_veh,"
            " SUM(r.veh_count) AS veh_count, COUNT(r.charging_veh_count) AS n_chg,"
            " SUM(r.charging_veh_count) AS charging_veh_count, COUNT(r.online_pile_count) AS n_online,"
            " SUM(r.online_pile_count) AS online_pile_count,"
            " SUM(r.charge_load_kw) / NULLIF(SUM(CASE WHEN r.charge_load_kw IS NOT NULL"
            " THEN c.cap ELSE 0 END), 0) AS load_ratio"
            f" FROM {table} r{scope_join} LEFT JOIN {self._capacity_subquery()} ON c.grid_id=r.grid_id"
            f" WHERE r.window_start=%s{scope_sql}",
            (ws, *scope_params),
        ) or {}

        def quality(valid: int, miss: int) -> str:
            if valid == 0:
                return "missing"
            if provisional:
                return "partial"
            return "partial" if miss > 0 else "ok"

        p_q = quality(int(row.get("n_power") or 0), int(row.get("miss_power") or 0))
        v_q = quality(int(row.get("n_veh") or 0), int(row.get("miss_veh") or 0))
        c_q = quality(int(row.get("n_chg") or 0), int(row.get("miss_veh") or 0))
        n_total = int(row.get("n") or 0)
        n_online = int(row.get("n_online") or 0)
        online_valid = n_online > 0
        online_val = _num(row.get("online_pile_count")) if online_valid else None
        if n_online == 0:
            online_quality = "missing"
        elif provisional or n_online < n_total:
            online_quality = "partial"
        else:
            online_quality = "ok"

        # alerts are final-only: provisional windows never report alert count as final
        if provisional:
            alert_count = 0
            alert_quality = "undefined"
        else:
            alert_where = ["a.window_start=%s", "a.state='open'"]
            alert_params: list[Any] = [ws]
            if scope != "city":
                if not id:
                    raise HTTPException(status_code=422, detail="scope 非 city 时必须提供 id")
                col = {"district": "a.district", "street": "a.street", "grid": "a.grid_id"}[scope]
                alert_where.append(f"{col}=%s")
                alert_params.append(id)
            alert_row = self.repo.fetch_one(
                f"SELECT COUNT(*) AS n FROM rt_alert a WHERE {' AND '.join(alert_where)}", tuple(alert_params)
            ) or {}
            alert_count = int(alert_row.get("n") or 0)
            alert_quality = "ok"

        metrics = {
            "charge_load_kw": {"value": _num(row.get("charge_load_kw")) if p_q != "missing" else None,
                               "unit": "kW", "quality": p_q},
            "load_ratio": {"value": _num(row.get("load_ratio")), "unit": "ratio",
                           "quality": p_q if row.get("load_ratio") is not None else "missing"},
            "veh_count": {"value": _num(row.get("veh_count")) if v_q != "missing" else None,
                          "unit": "辆", "quality": v_q},
            "charging_veh_count": {"value": _num(row.get("charging_veh_count")) if c_q != "missing" else None,
                                   "unit": "辆", "quality": c_q},
            "online_pile_count": {"value": online_val, "unit": "根", "quality": online_quality},
            "alert_count": {"value": alert_count, "unit": "条", "quality": alert_quality},
        }
        # 充电比例 = chg_veh ÷ veh（§6.2 聚合口径；veh=0 时无定义）
        veh_val = metrics["veh_count"]["value"]
        chg_val = metrics["charging_veh_count"]["value"]
        if veh_val is None or chg_val is None:
            ratio_val, ratio_q = None, "missing"
        elif float(veh_val) <= 0:
            ratio_val, ratio_q = None, "undefined"
        else:
            ratio_val = _num(float(chg_val) / float(veh_val))
            ratio_q = "partial" if (provisional or v_q != "ok" or c_q != "ok") else "ok"
        metrics["charge_ratio"] = {"value": ratio_val, "unit": "ratio", "quality": ratio_q}

        # offline same window (all-grid dws_panel; scoped)
        off_join = " JOIN dim_grid g ON g.grid_id=p.grid_id" if scope != "city" else ""
        off = self.repo.fetch_one(
            "SELECT SUM(p.charge_load_kw) AS charge_load_kw, SUM(p.veh_count) AS veh_count,"
            " SUM(p.charging_veh_count) AS charging_veh_count"
            f" FROM dws_panel p{off_join}"
            f" WHERE p.date=%s AND p.slot=%s{scope_sql}",
            (ws.date().isoformat(), _slot_from_dt(ws), *scope_params),
        ) or {}
        comparison = []
        for mk, unit in (("charge_load_kw", "kW"), ("veh_count", "辆"), ("charging_veh_count", "辆")):
            rv = metrics[mk]["value"]
            ov = _num(off.get(mk))
            # provisional window: offline can be shown side-by-side but difference must stay null
            diff = None if provisional else ((rv - ov) if (rv is not None and ov is not None) else None)
            comparison.append({
                "metric": mk, "realtime_value": rv, "offline_value": ov,
                "difference": diff, "unit": unit,
            })

        return {
            "date": ws.date().isoformat(),
            "window": {"start": _iso(ws), "end": _iso(we), "slot": _slot_from_dt(ws), "phase": phase},
            "connection": conn,
            "metrics": metrics,
            "comparison": comparison,
            "comparison_note": "窗口未结束" if provisional else None,
        }

    # ---------------------------------------------------------------- heatmap
    def _capacity_subquery(self) -> str:
        return "(SELECT grid_id, SUM(rated_power_kw) AS cap FROM dim_pile_info GROUP BY grid_id) c"

    def _window_grid_rows(
        self, ws: datetime, *, partial: bool = False, need_capacity: bool = False
    ) -> list[dict[str, Any]]:
        table = "rt_grid_15min_partial" if partial else "rt_grid_15min"
        miss_cols = "0 AS missing_power, 0 AS missing_vehicle" if partial else "r.missing_power, r.missing_vehicle"
        capacity_expr = "COALESCE(c.cap, 0) AS capacity_kw" if need_capacity else "NULL AS capacity_kw"
        capacity_join = (
            f" LEFT JOIN {self._capacity_subquery()} ON c.grid_id=r.grid_id"
            if need_capacity
            else ""
        )
        return self.repo.fetch_all(
            "SELECT r.grid_id, r.charge_load_kw, r.veh_count, r.charging_veh_count, r.online_pile_count,"
            f" {miss_cols}, g.lng, g.lat, g.district, g.street,"
            f" {capacity_expr}"
            f" FROM {table} r JOIN dim_grid g ON g.grid_id=r.grid_id"
            f"{capacity_join}"
            " WHERE r.window_start=%s ORDER BY r.grid_id",
            (ws,),
        )

    def _metric_from_grid_row(self, r: dict[str, Any], metric: str) -> tuple[float | None, str]:
        if metric == "charge_load_kw":
            if r["missing_power"] == 1 or r["charge_load_kw"] is None:
                return None, "missing"
            return _num(r["charge_load_kw"]), "ok"
        if metric in ("veh_count", "charging_veh_count"):
            if r["missing_vehicle"] == 1 or r[metric] is None:
                return None, "missing"
            return _num(r[metric]), "ok"
        if metric == "online_pile_count":
            if r["online_pile_count"] is None:
                return None, "missing"
            return _num(r["online_pile_count"]), "ok"
        if metric == "load_ratio":
            cap = _num(r["capacity_kw"]) or 0.0
            if cap <= 0:
                return None, "undefined"
            if r["missing_power"] == 1 or r["charge_load_kw"] is None:
                return None, "missing"
            return _num(r["charge_load_kw"]) / cap, "ok"
        return None, "missing"

    @_read_snapshot
    def get_heatmap(
        self, date: str | None = None, slot: int | None = None, metric: str = "charge_load_kw",
        mode: str = "grid", zoom: float | None = None, bbox: str | None = None, limit: int = 28110,
    ) -> dict[str, Any]:
        if metric not in REALTIME_METRICS:
            raise HTTPException(status_code=422, detail=f"metric 非法；允许：{', '.join(REALTIME_METRICS)}")
        unit = REALTIME_METRICS[metric]["unit"]
        conn, ws, we, phase = self._view(date, slot)
        if ws is None:
            return {
                "date": date, "slot": slot, "metric": metric, "unit": unit, "mode": mode,
                "aggregation": "grid_center" if mode == "grid" else "district",
                "color_domain": {"min": 0, "max": 0, "method": "p99_sqrt"},
                "points": [], "returned_count": 0, "total_count": 0,
                "window": None, "connection": conn,
            }
        provisional = phase == "provisional"
        rows = self._window_grid_rows(
            ws, partial=provisional, need_capacity=(metric == "load_ratio")
        )

        def prov_q(q: str) -> str:
            return "partial" if (provisional and q == "ok") else q

        if mode == "grid":
            points = []
            for r in rows:
                val, q = self._metric_from_grid_row(r, metric)
                points.append({
                    "grid_id": r["grid_id"], "lng": _num(r["lng"]), "lat": _num(r["lat"]),
                    "district": r["district"], "street": r["street"], "value": val,
                    "unit": unit, "quality": prov_q(q),
                })
            aggregation, total_count = "grid_center", (5000 if provisional else len(rows))
            if bbox:
                try:
                    min_lng, min_lat, max_lng, max_lat = [float(x) for x in bbox.split(",")]
                except ValueError:
                    raise HTTPException(status_code=422, detail="bbox 格式应为 min_lng,min_lat,max_lng,max_lat")
                points = [
                    p for p in points if p["lng"] is not None and p["lat"] is not None
                    and min_lng <= p["lng"] <= max_lng and min_lat <= p["lat"] <= max_lat
                ]
        else:
            grouped: dict[str, dict[str, Any]] = {}
            for r in rows:
                val, q = self._metric_from_grid_row(r, metric)
                g = grouped.setdefault(r["district"], {"count": 0, "sum": 0.0, "valid": 0,
                                                       "num": 0.0, "cap": 0.0})
                g["count"] += 1
                if val is not None:
                    g["valid"] += 1
                    if metric == "load_ratio":
                        g["num"] += _num(r["charge_load_kw"]) or 0.0
                        g["cap"] += _num(r["capacity_kw"]) or 0.0
                    else:
                        g["sum"] += val
            points = []
            for d in sorted(grouped):
                g = grouped[d]
                if g["valid"] == 0:
                    val, q = None, "missing"
                elif metric == "load_ratio":
                    val = (g["num"] / g["cap"]) if g["cap"] > 0 else None
                    q = "ok" if val is not None else "undefined"
                else:
                    val, q = g["sum"], "ok"
                points.append({"district": d, "count": g["count"], "value": val, "unit": unit, "quality": prov_q(q)})
            aggregation, total_count = "district", len(points)
        if len(points) > limit:
            points = points[:limit]
        vals = [float(p["value"]) for p in points if p.get("value") is not None]
        vmax = _percentile(vals, 0.99) if vals else 0.0
        return {
            "date": ws.date().isoformat(),
            "slot": _slot_from_dt(ws),
            "metric": metric,
            "unit": unit,
            "mode": mode,
            "aggregation": aggregation,
            "color_domain": {"min": 0, "max": round(max(0.0, vmax), 4), "method": "p99_sqrt"},
            "points": points,
            "returned_count": len(points),
            "total_count": total_count,
            "window": {"start": _iso(ws), "end": _iso(we), "slot": _slot_from_dt(ws), "phase": phase},
            "connection": conn,
        }

    # ---------------------------------------------------------------- timeseries
    @_read_snapshot
    def get_timeseries(self, metric: str = "charge_load_kw", limit: int = 12, scope: str = "city", id: str | None = None) -> dict[str, Any]:
        if metric not in REALTIME_METRICS:
            raise HTTPException(status_code=422, detail=f"metric 非法；允许：{', '.join(REALTIME_METRICS)}")
        unit = REALTIME_METRICS[metric]["unit"]
        if scope not in ("city", "district", "street", "grid"):
            raise HTTPException(status_code=422, detail="scope 非法")
        scope_sql, scope_params = self._scope_filter(scope, id, "g")
        cursor = self.cursor()
        conn = cursor.connection(_local_now(), self.settings.realtime_stale_threshold_sec, partial=True)
        if cursor.run_id:
            windows = sorted(cursor.final)[-int(limit):]
        else:
            win_rows = self.repo.fetch_all(
                "SELECT DISTINCT window_start FROM rt_grid_15min ORDER BY window_start DESC LIMIT %s", (int(limit),)
            )
            windows = sorted([r["window_start"] for r in win_rows])
        if not windows:
            return {"metric": metric, "unit": unit, "scope": scope, "scope_id": id, "points": [], "connection": conn}

        is_vehicle = metric in ("veh_count", "charging_veh_count")
        if metric == "load_ratio":
            val_expr = (
                "SUM(r.charge_load_kw) / NULLIF(SUM(CASE WHEN r.missing_power=0 THEN c.cap ELSE 0 END),0)"
            )
            valid_expr = "COUNT(r.charge_load_kw)"
            miss_expr = "SUM(r.missing_power)"
        elif metric == "online_pile_count":
            val_expr = "SUM(r.online_pile_count)"
            valid_expr = "COUNT(r.online_pile_count)"
            miss_expr = "0"
        else:
            val_expr = f"SUM(r.{metric})"
            valid_expr = f"COUNT(r.{metric})"
            miss_expr = "SUM(r.missing_vehicle)" if is_vehicle else "SUM(r.missing_power)"

        ph = ",".join(["%s"] * len(windows))
        from_clause = " FROM rt_grid_15min r"
        if scope != "city":
            from_clause += " JOIN dim_grid g ON g.grid_id=r.grid_id"
        capacity_join = (
            f" LEFT JOIN {self._capacity_subquery()} ON c.grid_id=r.grid_id"
            if metric == "load_ratio"
            else ""
        )
        rows = self.repo.fetch_all(
            f"SELECT r.window_start, MAX(r.window_end) AS window_end, {val_expr} AS value,"
            f" {valid_expr} AS valid_count, {miss_expr} AS miss_count, COUNT(*) AS total_rows"
            f"{from_clause}{capacity_join}"
            f" WHERE r.window_start IN ({ph}){scope_sql}"
            " GROUP BY r.window_start ORDER BY r.window_start",
            (*windows, *scope_params),
        )
        by_win = {r["window_start"]: r for r in rows}
        points = []
        for ws in windows:
            r = by_win.get(ws)
            val = None
            quality = "missing"
            if r is not None:
                val = _num(r["value"])
                valid = int(r["valid_count"] or 0)
                miss = int(r["miss_count"] or 0)
                if valid == 0 or val is None:
                    quality = "missing"
                    val = None
                elif metric == "online_pile_count" and valid < int(r.get("total_rows") or 0):
                    quality = "partial"
                elif miss > 0:
                    quality = "partial"
                else:
                    quality = "ok"
            we = (r.get("window_end") if r else None) or (ws + timedelta(minutes=15))
            points.append({
                "start": _iso(ws), "end": _iso(we), "slot": _slot_from_dt(ws),
                "phase": "final", "value": val, "quality": quality,
            })
        return {"metric": metric, "unit": unit, "scope": scope, "scope_id": id, "points": points, "connection": conn}

    # ---------------------------------------------------------------- alerts
    def _format_alert(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "alert_id": r["alert_id"], "rule_id": r["rule_id"], "level": r["level"],
            "title": r.get("title"), "message": r.get("message"),
            "grid_id": r.get("grid_id"), "district": r.get("district"), "street": r.get("street"),
            "window_start": _iso(r.get("window_start")), "window_end": _iso(r.get("window_end")),
            "value": _num(r.get("value")), "threshold": _num(r.get("threshold")),
            "unit": r.get("unit"), "state": r.get("state"),
            "created_at": _iso(r.get("created_at")),
            **({"acknowledged_by": r.get("acknowledged_by")} if r.get("acknowledged_by") else {}),
        }

    @_read_snapshot
    def get_alerts(
        self, date: str | None = None, slot: int | None = None, scope: str = "city",
        id: str | None = None, state: str = "all", limit: int = 50,
    ) -> dict[str, Any]:
        if slot is not None and not date:
            raise HTTPException(status_code=422, detail="指定 slot 时必须同时提供 date")
        # A provisional dashboard must never display the previous window's alerts.
        conn, ws, we, phase = self._view(date, slot)
        window = dict(start=_iso(ws), end=_iso(we), slot=_slot_from_dt(ws), phase=phase) if ws else None
        if not ws or phase == "provisional":
            return {"items": [], "total": 0, "connection": conn, "window": window}
        where = ["window_start=%s"]
        params: list[Any] = [ws]
        if scope != "city":
            if not id:
                raise HTTPException(status_code=422, detail="scope 非 city 时必须提供 id")
            col = {"district": "district", "street": "street", "grid": "grid_id"}[scope]
            where.append(f"{col}=%s")
            params.append(id)
        if state in ("open", "acknowledged"):
            where.append("state=%s")
            params.append(state)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        total_row = self.repo.fetch_one(f"SELECT COUNT(*) AS n FROM rt_alert{where_sql}", tuple(params)) or {}
        rows = self.repo.fetch_all(
            f"SELECT * FROM rt_alert{where_sql}"
            " ORDER BY created_at DESC, FIELD(level,'p0','p1','p2'), alert_id ASC LIMIT %s",
            (*params, int(limit)),
        )
        return {"items": [self._format_alert(r) for r in rows], "total": int(total_row.get("n") or 0),
                "connection": conn, "window": window}

    def ack_alert(self, alert_id: str, acknowledged_by: str) -> dict[str, Any]:
        row = self.repo.fetch_one("SELECT * FROM rt_alert WHERE alert_id=%s", (alert_id,))
        if not row:
            raise HTTPException(status_code=404, detail=f"告警不存在：{alert_id}")
        if row.get("state") != "acknowledged":
            ack_at = _local_now()
            self.repo.execute(
                "UPDATE rt_alert SET state='acknowledged', acknowledged_by=%s, acknowledged_at=%s WHERE alert_id=%s",
                (acknowledged_by, ack_at, alert_id),
            )
            row = self.repo.fetch_one("SELECT * FROM rt_alert WHERE alert_id=%s", (alert_id,))
            self._emit_events([_build_alert_event(
                "acknowledged", row, "acknowledged", ack_at,
                acknowledged_by=acknowledged_by, acknowledged_at=_iso(ack_at),
            )])
        return self._format_alert(row)

    # ---------------------------------------------------------------- rules
    def _format_rule(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "rule_id": r["rule_id"], "level": r["level"], "enabled": bool(r["enabled"]),
            "threshold": _num(r["threshold"]), "unit": r["unit"], "comparison": r["comparison"],
            "description": r["description"], "adjustable": bool(r["adjustable"]),
        }

    def get_rules(self) -> dict[str, Any]:
        rows = self.repo.fetch_all("SELECT * FROM rt_rule_config")
        by_id = {r["rule_id"]: r for r in rows}
        ordered = [by_id[k] for k in RULE_ORDER if k in by_id] + [r for k, r in by_id.items() if k not in RULE_ORDER]
        return {"rules": [self._format_rule(r) for r in ordered]}

    def update_rule(
        self, rule_id: str, threshold: float, enabled: bool | None = None,
        date: str | None = None, slot: int | None = None,
    ) -> dict[str, Any]:
        normalized = rule_id.upper().replace("R-CITY_PEAK", "R-CITY-PEAK")
        if normalized == "R-OVERLOAD":
            raise HTTPException(status_code=422, detail="安全限制：p0 规则 R-OVERLOAD 固定，不可修改或关闭")
        row = self.repo.fetch_one("SELECT * FROM rt_rule_config WHERE rule_id=%s", (normalized,))
        if not row:
            raise HTTPException(status_code=404, detail=f"规则不存在：{rule_id}")
        threshold = float(threshold)
        if not math.isfinite(threshold):
            raise HTTPException(status_code=422, detail="threshold 必须为有限数值")
        if normalized == "R-MISSING" and not (0.0 < threshold <= 1.0):
            raise HTTPException(status_code=422, detail="R-MISSING 阈值必须位于 (0, 1] 区间")
        if normalized == "R-CITY-PEAK" and threshold <= 0.0:
            raise HTTPException(status_code=422, detail="R-CITY-PEAK 阈值必须大于 0")
        if normalized == "R-UTIL-LOW" and not (0.0 < threshold <= 1.0):
            raise HTTPException(status_code=422, detail="R-UTIL-LOW 阈值必须位于 (0, 1] 区间")
        old_threshold = float(row["threshold"])
        old_enabled = bool(row["enabled"])
        new_enabled = bool(row["enabled"]) if enabled is None else bool(enabled)
        now = _local_now()
        self.repo.execute(
            "UPDATE rt_rule_config SET threshold=%s, enabled=%s, updated_at=%s WHERE rule_id=%s",
            (threshold, 1 if new_enabled else 0, now, normalized),
        )
        cursor = self.cursor()
        if cursor.run_id:
            ws = cursor.select(date, slot)
            we, exists = (ws + timedelta(minutes=15), True) if ws else (None, False)
        else:
            ws, we, exists = self._resolve_window(date, slot, allow_missing=True)
        changed = threshold != old_threshold or new_enabled != old_enabled
        if changed:
            self._emit_events([{
                "event": "rule_updated",
                "rule_id": normalized,
                "level": row.get("level"),
                "enabled": new_enabled,
                "threshold": threshold,
                "previous_enabled": old_enabled,
                "previous_threshold": old_threshold,
                "unit": row.get("unit"),
                "comparison": row.get("comparison"),
                "window_start": _iso(ws) if ws is not None and exists else None,
                "window_end": _iso(we) if ws is not None and exists else None,
                "published_at": _iso(now),
            }])
        if ws is not None and exists:
            self.recompute_alerts(ws)
        row = self.repo.fetch_one("SELECT * FROM rt_rule_config WHERE rule_id=%s", (normalized,))
        return self._format_rule(row)

    # ---------------------------------------------------------------- window processing / alerts
    def publish_window(self, start, end, rows, piles, run_id):
        """Atomically make verified final rows, pile counts and alerts visible."""
        events = []
        with self.repo.transaction() as tx:
            writer = RealtimeService(tx, alert_sink=events.extend)
            if run_id:
                active = tx.fetch_one("SELECT state_value FROM rt_stream_state WHERE state_key='heartbeat' FOR UPDATE")
                if not active or active["state_value"] != run_id:
                    raise RuntimeError("回放运行编号已变化，停止发布旧窗口。")
                if start in writer.cursor().final:
                    return {"skipped": "already_published"}
            if piles:
                writer.process_pile_rows(start, end, piles, run_id=run_id)
            stats = writer.process_window_rows(start, end, rows, run_id=run_id)
        self._emit_events(events)
        return stats

    def process_window_rows(self, window_start: datetime, window_end: datetime, rows: list[dict[str, Any]],
                            *, run_id: str | None = None) -> dict[str, Any]:
        """Upsert one completed 15-min window (5,000 piled-grid skeleton) and recompute alerts."""
        piled = self.repo.fetch_all(
            "SELECT grid_id FROM dim_grid_pile_profile GROUP BY grid_id HAVING SUM(pile_count) > 0 ORDER BY grid_id"
        )
        piled_ids = [r["grid_id"] for r in piled]
        if not piled_ids:
            raise RuntimeError("dim_grid_pile_profile has no piled grids; run ETL dims first")
        # Flink emits power-side and vehicle-side final rows as separate sink streams and they
        # may be consumed in separate batches (idle gap between them). Merge with any existing
        # final rows for this window so one side batch never wipes the other side.
        power_map: dict[str, float] = {}
        veh_map: dict[str, tuple[float, float]] = {}
        cursor = self.cursor() if run_id else None
        merge = not cursor or window_start in cursor.final
        for r in self.repo.fetch_all(
            "SELECT grid_id, charge_load_kw, veh_count, charging_veh_count, missing_power, missing_vehicle"
            " FROM rt_grid_15min WHERE window_start=%s", (window_start,)
        ) if merge else ():
            if int(r.get("missing_power") or 0) == 0 and r.get("charge_load_kw") is not None:
                power_map[r["grid_id"]] = float(r["charge_load_kw"])
            if int(r.get("missing_vehicle") or 0) == 0 and r.get("veh_count") is not None:
                veh_map[r["grid_id"]] = (
                    float(r["veh_count"]),
                    float(r["charging_veh_count"]) if r.get("charging_veh_count") is not None else 0.0,
                )
        for m in rows:
            side = str(m.get("side") or "").lower()
            gid = str(m.get("grid_id") or "")
            if not gid:
                continue
            if side == "power":
                cl = m.get("charge_load", m.get("charge_load_kw"))
                if cl is not None:
                    power_map[gid] = float(cl)
            elif side == "vehicle":
                veh = m.get("veh", m.get("veh_count"))
                chg = m.get("chg_veh", m.get("charging_veh_count"))
                veh_map[gid] = (float(veh) if veh is not None else 0.0, float(chg) if chg is not None else 0.0)
        now = _local_now()
        # pile side (cpw-pile) may have been processed before or after this window;
        # merge both rt_pile_15min and any existing online_pile_count values.
        pile_map: dict[str, int] = {
            r["grid_id"]: int(r["pile_total"])
            for r in self.repo.fetch_all(
                "SELECT grid_id, pile_total FROM rt_pile_15min WHERE window_start=%s", (window_start,)
            )
        } if not cursor or window_start in cursor.pile else {}
        for r in self.repo.fetch_all(
            "SELECT grid_id, online_pile_count FROM rt_grid_15min"
            " WHERE window_start=%s AND online_pile_count IS NOT NULL",
            (window_start,),
        ) if merge else ():
            pile_map.setdefault(r["grid_id"], int(r["online_pile_count"]))
        out_rows: list[tuple[Any, ...]] = []
        for gid in piled_ids:
            has_power = gid in power_map
            has_veh = gid in veh_map
            veh_val, chg_val = veh_map.get(gid, (None, None))
            out_rows.append((
                gid, window_start, window_end,
                power_map.get(gid) if has_power else None,
                veh_val if has_veh else None,
                chg_val if has_veh else None,
                pile_map.get(gid),
                0 if has_power else 1,
                0 if has_veh else 1,
                now,
            ))
        self.repo.execute(
            "DELETE FROM rt_grid_15min WHERE window_start=%s", (window_start,)
        )
        self.repo.execute_many(
            "INSERT INTO rt_grid_15min (grid_id,window_start,window_end,charge_load_kw,veh_count,"
            "charging_veh_count,online_pile_count,missing_power,missing_vehicle,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            out_rows, chunk_size=2000,
        )
        self.repo.execute(
            "INSERT INTO rt_stream_state (state_key,state_value,last_update,detail) VALUES ('window_agg',%s,%s,%s)"
            " ON DUPLICATE KEY UPDATE state_value=VALUES(state_value), last_update=VALUES(last_update), detail=VALUES(detail)",
            (window_start.strftime("%Y-%m-%dT%H:%M"), now, f"processed window {window_start} rows={len(piled_ids)}"),
        )
        # window is now final: provisional snapshot for this window is no longer needed
        self.repo.execute("DELETE FROM rt_grid_15min_partial WHERE window_start=%s", (window_start,))
        alert_stats = self.recompute_alerts(window_start)
        self._mark("final", window_start, run_id)
        return {
            "window_start": _iso(window_start), "window_end": _iso(window_end),
            "grids": len(piled_ids), "power_rows": len(power_map), "vehicle_rows": len(veh_map),
            "pile_grids": len(pile_map), "alerts": alert_stats,
        }

    def process_partial_rows(self, window_start: datetime, window_end: datetime, rows: list[dict[str, Any]],
                             *, run_id: str | None = None) -> dict[str, Any]:
        """Merge CUMULATE partial snapshots into rt_grid_15min_partial (provisional, open window).

        Rows are cumulative per (grid_id, side) from Flink CUMULATE; this method merges them
        with any previously stored partial snapshot for the same window (both sides preserved).
        Final alerts/missing judgments are NOT computed here.
        """
        # A completed (final) window must never be overwritten/duplicated by late partial messages.
        cursor = self.cursor() if run_id else None
        if (not cursor or window_start in cursor.final) and self.repo.fetch_one(
            "SELECT 1 AS x FROM rt_grid_15min WHERE window_start=%s LIMIT 1", (window_start,)
        ):
            self.repo.execute("DELETE FROM rt_grid_15min_partial WHERE window_start=%s", (window_start,))
            return {
                "window_start": _iso(window_start), "window_end": _iso(window_end),
                "partial_grids": 0, "rows": 0, "touched": 0, "skipped": "final_exists",
            }
        merged: dict[str, dict[str, Any]] = {}
        for r in self.repo.fetch_all(
            "SELECT grid_id, charge_load_kw, veh_count, charging_veh_count, online_pile_count"
            " FROM rt_grid_15min_partial WHERE window_start=%s", (window_start,)
        ) if not cursor or window_start in cursor.partial else ():
            merged[r["grid_id"]] = {
                "charge_load_kw": r["charge_load_kw"], "veh_count": r["veh_count"],
                "charging_veh_count": r["charging_veh_count"], "online_pile_count": r["online_pile_count"],
            }
        touched: set[str] = set()
        for m in rows:
            gid = str(m.get("grid_id") or "")
            side = str(m.get("side") or "").lower()
            if not gid:
                continue
            ent = merged.setdefault(gid, {"charge_load_kw": None, "veh_count": None,
                                          "charging_veh_count": None, "online_pile_count": None})
            if side == "power":
                val = m.get("charge_load", m.get("charge_load_kw"))
                if val is not None:
                    ent["charge_load_kw"] = float(val)
                    touched.add(gid)
            elif side == "vehicle":
                veh = m.get("veh", m.get("veh_count"))
                chg = m.get("chg_veh", m.get("charging_veh_count"))
                if veh is not None or chg is not None:
                    ent["veh_count"] = float(veh) if veh is not None else 0.0
                    ent["charging_veh_count"] = float(chg) if chg is not None else 0.0
                    touched.add(gid)
        if not merged:
            return {"window_start": _iso(window_start), "partial_grids": 0, "rows": 0}
        now = _local_now()
        out_rows = [
            (gid, window_start, window_end, e["charge_load_kw"], e["veh_count"],
             e["charging_veh_count"], e["online_pile_count"], now)
            for gid, e in merged.items()
        ]
        self.repo.execute("DELETE FROM rt_grid_15min_partial WHERE window_start=%s", (window_start,))
        self.repo.execute_many(
            "INSERT INTO rt_grid_15min_partial (grid_id,window_start,window_end,charge_load_kw,"
            "veh_count,charging_veh_count,online_pile_count,updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            out_rows, chunk_size=2000,
        )
        self._mark("partial", window_start, run_id)
        return {
            "window_start": _iso(window_start), "window_end": _iso(window_end),
            "partial_grids": len(merged), "rows": len(rows), "touched": len(touched),
        }

    def process_pile_rows(self, window_start: datetime, window_end: datetime, rows: list[dict[str, Any]],
                          *, run_id: str | None = None) -> dict[str, Any]:
        """Upsert pile-side online counts from cpw-pile messages (last value per grid/pile_type)."""
        latest: dict[tuple[str, str], int] = {}
        for m in rows:
            gid = str(m.get("grid_id") or "")
            ptype = str(m.get("pile_type") or "")
            if not gid:
                continue
            try:
                total = int(float(m.get("pile_total") or 0))
            except (TypeError, ValueError):
                total = 0
            latest[(gid, ptype)] = total
        by_grid: dict[str, int] = {}
        for (gid, _ptype), total in latest.items():
            by_grid[gid] = by_grid.get(gid, 0) + total
        if not by_grid:
            return {"window_start": _iso(window_start), "pile_grids": 0, "total": 0}
        now = _local_now()
        out_rows = [(gid, window_start, window_end, total, now) for gid, total in by_grid.items()]
        self.repo.execute("DELETE FROM rt_pile_15min WHERE window_start=%s", (window_start,))
        self.repo.execute_many(
            "INSERT INTO rt_pile_15min (grid_id,window_start,window_end,pile_total,updated_at)"
            " VALUES (%s,%s,%s,%s,%s)",
            out_rows, chunk_size=2000,
        )
        self._mark("pile", window_start, run_id)
        # If the window was already materialized by process_window_rows / process_partial_rows, update in place.
        # Single JOIN update against rt_pile_15min (no per-grid roundtrips): looping 4k+ UPDATEs took
        # ~25-30s per live pile tick and starved heartbeat processing (>8s -> false stale).
        self.repo.execute(
            "UPDATE rt_grid_15min r JOIN rt_pile_15min p"
            " ON p.grid_id=r.grid_id AND p.window_start=r.window_start"
            " SET r.online_pile_count=p.pile_total, r.updated_at=%s"
            " WHERE r.window_start=%s",
            (now, window_start),
        )
        self.repo.execute(
            "UPDATE rt_grid_15min_partial r JOIN rt_pile_15min p"
            " ON p.grid_id=r.grid_id AND p.window_start=r.window_start"
            " SET r.online_pile_count=p.pile_total, r.updated_at=%s"
            " WHERE r.window_start=%s",
            (now, window_start),
        )
        return {
            "window_start": _iso(window_start), "window_end": _iso(window_end),
            "pile_grids": len(by_grid), "total": int(sum(by_grid.values())),
        }

    def recompute_alerts(self, window_start: datetime) -> dict[str, int]:
        rows = self.repo.fetch_all(
            "SELECT r.grid_id, r.window_end, r.charge_load_kw, r.missing_power, g.district, g.street,"
            f" COALESCE(c.cap, 0) AS capacity_kw"
            " FROM rt_grid_15min r JOIN dim_grid g ON g.grid_id=r.grid_id"
            f" LEFT JOIN {self._capacity_subquery()} ON c.grid_id=r.grid_id"
            " WHERE r.window_start=%s",
            (window_start,),
        )
        rules = {r["rule_id"]: r for r in self.repo.fetch_all("SELECT * FROM rt_rule_config")}
        now = _local_now()
        stamp = window_start.strftime("%Y%m%d%H%M")
        desired: dict[str, dict[str, Any]] = {}
        window_end = window_start + timedelta(minutes=15)
        if rows:
            window_end = max((r.get("window_end") or window_end) for r in rows)

        def add_alert(rule_id: str, grid_id: str | None, district: str | None, street: str | None,
                      title: str, message: str, value: float, threshold: float, unit: str) -> None:
            rule = rules[rule_id]
            aid = f"{rule_id}:{stamp}:{grid_id or 'CITY'}"
            desired[aid] = {
                "alert_id": aid, "rule_id": rule_id, "window_start": window_start, "window_end": window_end,
                "grid_id": grid_id, "district": district, "street": street,
                "level": rule["level"], "title": title, "message": message,
                "value": value, "threshold": threshold, "unit": unit,
            }

        rule_over = rules.get("R-OVERLOAD")
        if rule_over and int(rule_over["enabled"]) == 1:
            th = float(rule_over["threshold"])
            for r in rows:
                cl = _num(r["charge_load_kw"])
                cap = _num(r["capacity_kw"]) or 0.0
                if cl is None or cap <= 0:
                    continue
                ratio = cl / cap
                if ratio > th:
                    add_alert(
                        "R-OVERLOAD", r["grid_id"], r["district"], r["street"],
                        "单网格过载", f"网格 {r['grid_id']} 窗口负荷/额定容量 {ratio:.4f} > 阈值 {th:.4f}",
                        ratio, th, "ratio",
                    )

        rule_city = rules.get("R-CITY-PEAK")
        city_total = sum(_num(r["charge_load_kw"]) or 0.0 for r in rows)
        if rule_city and int(rule_city["enabled"]) == 1:
            th = float(rule_city["threshold"])
            if city_total > th:
                add_alert(
                    "R-CITY-PEAK", None, None, None, "全市峰值负荷",
                    f"全市有桩网格窗口功率和 {city_total:.1f} kW > 阈值 {th:.1f} kW",
                    city_total, th, "kW",
                )

        rule_miss = rules.get("R-MISSING")
        total_grids = len(rows)
        missing = sum(int(r.get("missing_power") or 0) for r in rows)
        miss_ratio = (missing / total_grids) if total_grids else 0.0
        if rule_miss and int(rule_miss["enabled"]) == 1:
            th = float(rule_miss["threshold"])
            if miss_ratio > th:
                add_alert(
                    "R-MISSING", None, None, None, "缺测告警",
                    f"有桩网格网侧缺测率 {miss_ratio:.4f} > 阈值 {th:.4f}（缺测 {missing}/{total_grids}）",
                    miss_ratio, th, "ratio",
                )

        rule_util = rules.get("R-UTIL-LOW")
        if rule_util and int(rule_util["enabled"]) == 1:
            th = float(rule_util["threshold"])
            cap_total = sum(_num(r["capacity_kw"]) or 0.0 for r in rows)
            util = (city_total / cap_total) if cap_total > 0 else 0.0
            if util > th:
                add_alert(
                    "R-UTIL-LOW", None, None, None, "低负载提示",
                    f"全市加权负载率 {util:.4f} > 阈值 {th:.4f}", util, th, "ratio",
                )

        existing_rows = self.repo.fetch_all("SELECT * FROM rt_alert WHERE window_start=%s", (window_start,))
        existing = {r["alert_id"]: r for r in existing_rows}
        inserted = updated = deleted = 0
        events: list[dict[str, Any]] = []

        def _alert_event(kind: str, row: dict[str, Any], state: str) -> None:
            events.append(_build_alert_event(kind, row, state, now))

        for aid, a in desired.items():
            if aid in existing:
                old = existing[aid]
                row_view = {**a, "alert_id": aid, "window_start": window_start}
                material_change = (
                    old.get("rule_id") != a["rule_id"]
                    or old.get("window_end") != a["window_end"]
                    or old.get("grid_id") != a["grid_id"]
                    or old.get("district") != a["district"]
                    or old.get("street") != a["street"]
                    or old.get("level") != a["level"]
                    or old.get("title") != a["title"]
                    or old.get("message") != a["message"]
                    or old.get("unit") != a["unit"]
                    or _alert_value_changed(old.get("value"), a["value"])
                    or _alert_value_changed(old.get("threshold"), a["threshold"])
                )
                need_update = material_change or old.get("window_end") is None
                if need_update:
                    self.repo.execute(
                        "UPDATE rt_alert SET rule_id=%s, window_end=%s, grid_id=%s, district=%s, street=%s,"
                        " level=%s, title=%s, message=%s, value=%s, threshold=%s, unit=%s WHERE alert_id=%s",
                        (a["rule_id"], a["window_end"], a["grid_id"], a["district"], a["street"], a["level"],
                         a["title"], a["message"], a["value"], a["threshold"], a["unit"], aid),
                    )
                    updated += 1
                # Acknowledged state is preserved; only emit "updated" when something actually changed.
                if material_change:
                    _alert_event("updated", row_view, str(old.get("state") or "open"))
            else:
                self.repo.execute(
                    "INSERT INTO rt_alert (alert_id,rule_id,window_start,window_end,grid_id,district,street,"
                    "level,title,message,value,threshold,unit,state,created_at)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',%s)",
                    (aid, a["rule_id"], a["window_start"], a["window_end"], a["grid_id"], a["district"],
                     a["street"], a["level"], a["title"], a["message"], a["value"], a["threshold"],
                     a["unit"], now),
                )
                inserted += 1
                _alert_event("created", {**a, "alert_id": aid, "window_start": window_start}, "open")
        for aid, r in existing.items():
            if aid not in desired and r.get("state") == "open":
                self.repo.execute("DELETE FROM rt_alert WHERE alert_id=%s", (aid,))
                deleted += 1
                _alert_event("deleted", r, str(r.get("state") or "open"))
        self._emit_events(events)
        return {"inserted": inserted, "updated": updated, "deleted": deleted,
                "open_or_kept": len(desired), "alert_events": len(events)}
