"""Backend internal data-access port contract between Role B and Role C (v1.2 §7.2).

Role B implements concrete adapters behind `DataSourcePorts`; Role C writes sub-agents
against this protocol and implements test doubles with the identical async signatures.
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, Protocol, Sequence, TypedDict

from app.schemas.common import MetaMode

# History.valid checks ports.version before reusing any archived receipt.
SOURCE_SEMANTICS_VERSION = "grid-quality-and-population-v1"

SqlEngine = Literal["hive", "mysql"]
RealtimeReadKind = Literal["overview", "timeseries", "alerts", "rules", "completed"]
ForecastReadKind = Literal["overview", "series", "heatmap", "grid", "alerts", "rules", "published"]


class PortQueryResult(TypedDict):
    """Unified return structure defined in 开发与协作指南.md v1.2 §7.2."""

    rows: list[dict[str, Any]]
    source: str
    data_time: str | None
    mode: MetaMode
    elapsed_ms: float
    read_ms: NotRequired[float | None]
    connect_ms: NotRequired[float | None]
    connection_reused: NotRequired[bool | None]
    engine: NotRequired[SqlEngine]
    sql: NotRequired[str]
    truncated: NotRequired[bool]
    stream_state: NotRequired[str]
    live_state: NotRequired[str]
    finalization: NotRequired[str | None]
    run_id: NotRequired[str | None]


class DataSourcePorts(Protocol):
    """In-process async data ports owned by Role B (except `forecast_read` owned by Role C)."""

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        """Execute pre-validated read-only SELECT on Hive or MySQL using `cpw_ro`."""
        ...

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        """Point lookup against HBase `cpw:grid_latest` (last day only; fallback documented)."""
        ...

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
        slot: int | None = None,
    ) -> PortQueryResult:
        """Point/slot lookup or prefix scan against `cpw:street_15min`, or `cpw:street_daily`."""
        ...

    async def grid_scan(
        self,
        grid_id: str,
        date: str,
        *,
        slot: int | None = None,
    ) -> PortQueryResult:
        """Point/prefix read against HBase `cpw:grid_15min` (one grid, date, optional slot)."""
        ...

    async def realtime_read(
        self,
        kind: RealtimeReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        """Read-only access to realtime overview, timeseries, or alerts preserving stale state."""
        ...

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        """Read-only access to forecast service (implemented by Role C)."""
        ...


class LocalDataSourcePorts:
    """Role B concrete implementation of DataSourcePorts (MySQL serving layer).

    - `select(engine='mysql')` uses the read-only `cpw_ro` account with 10s timeout / 500-row cap.
    - `select(engine='hive')` raises 503 when Hive is not configured; it never silently
      swaps in MySQL (v1.2 §8.2).
    - `grid_get` / `street_scan` query MySQL serving tables (HBase fallback path);
      when HBase is wired later the same signatures remain.
    - `realtime_read` delegates to RealtimeService read-only methods.
    """

    version = SOURCE_SEMANTICS_VERSION

    def __init__(self, settings: Any = None) -> None:
        from app.config import get_settings
        from app.data_sources.hbase_repo import HBaseRepository
        from app.data_sources.mysql_repo import MySQLRepository

        self.settings = settings or get_settings()
        self.ro_repo = MySQLRepository(settings=self.settings, readonly=True)
        self.hbase = HBaseRepository(
            enabled=bool(self.settings.hbase_enabled),
            host=self.settings.hbase_thrift_host,
            port=int(self.settings.hbase_thrift_port),
            namespace=self.settings.hbase_namespace,
        )

    @staticmethod
    def _now() -> str:
        from app.schemas.common import shanghai_now_iso

        return shanghai_now_iso()

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        import time

        import pymysql
        from fastapi import HTTPException

        import re

        started = time.perf_counter()
        if engine not in ("hive", "mysql"):
            raise HTTPException(status_code=422, detail=f"不支持的查询引擎：{engine}")
        cleaned = sql.strip()
        if not cleaned.lower().startswith("select"):
            raise HTTPException(status_code=403, detail="只读校验拒绝：仅允许 SELECT")
        if engine == "hive":
            if not self.settings.hive_enabled:
                raise HTTPException(
                    status_code=503,
                    detail="Hive 数据源未连接（HIVE_ENABLED=false），不可静默改用 MySQL",
                )
            try:
                from pyhive import hive  # type: ignore

                conn = hive.Connection(
                    host=self.settings.hive_host,
                    port=int(self.settings.hive_port),
                    username="root",
                    database=self.settings.hive_database or "default",
                    auth="NOSASL",
                )
                try:
                    cur = conn.cursor()
                    if params:
                        cur.execute(cleaned, tuple(params))
                    else:
                        cur.execute(cleaned)
                    raw_rows = cur.fetchall()
                    col_names = [d[0].split(".")[-1] for d in (cur.description or [])]
                    rows = [dict(zip(col_names, r)) for r in raw_rows]
                    cur.close()
                finally:
                    conn.close()
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=503, detail=f"Hive 数据源不可用：{type(exc).__name__}") from exc
            if len(rows) > int(limit):
                rows = rows[: int(limit)]
            m = re.search(r"\b(?:FROM|JOIN)\s+([`\"A-Za-z0-9_.]+)", cleaned, re.IGNORECASE)
            table_ref = m.group(1).replace("`", "").replace('"', "").strip() if m else "cpw_ods"
            return {
                "rows": rows,
                "source": f"hive.{table_ref}",
                "data_time": self._now(),
                "mode": "real",
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }
        try:
            with self.ro_repo._connect() as conn, conn.cursor() as cur:
                try:
                    cap_ms = max(1, int(getattr(self.settings, "mysql_max_execution_time_ms", 10000)))
                    limit_ms = max(1, min(int(timeout_s * 1000), cap_ms))
                    cur.execute(f"SET SESSION MAX_EXECUTION_TIME={limit_ms}")
                except Exception:  # noqa: BLE001
                    pass
                cur.execute(cleaned, tuple(params))
                rows = list(cur.fetchall())
        except pymysql.err.OperationalError as exc:
            code = exc.args[0] if exc.args else 0
            if code in (3024, 1317):
                raise HTTPException(status_code=504, detail="查询超时，请缩小范围") from exc
            raise HTTPException(status_code=503, detail="MySQL 数据源不可用") from exc
        if len(rows) > int(limit):
            rows = rows[: int(limit)]
        return {
            "rows": rows,
            "source": "mysql.cpw_app",
            "data_time": self._now(),
            "mode": "real",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        import time

        started = time.perf_counter()
        if self.hbase.enabled:
            try:
                rows = self.hbase.get_grid_latest(grid_id)
                d = rows[0].get("date") if rows else None
                return {
                    "rows": rows,
                    "source": "hbase.cpw:grid_latest",
                    "data_time": f"{d}T23:45:00+08:00" if d else self._now(),
                    "mode": "real",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                }
            except Exception:  # noqa: BLE001 - automatic MySQL fallback
                pass
        row = self.ro_repo.fetch_one("SELECT MAX(date) AS d FROM ads_grid_heatmap")
        latest = str(row["d"]) if row and row.get("d") else None
        rows: list[dict[str, Any]] = []
        if latest:
            rows = self.ro_repo.fetch_all(
                "SELECT h.*, g.district, g.street, g.lng, g.lat FROM ads_grid_heatmap h"
                " JOIN dim_grid g ON g.grid_id=h.grid_id WHERE h.date=%s AND h.grid_id=%s",
                (latest, grid_id),
            )
        return {
            "rows": rows,
            "source": "mysql.ads_grid_heatmap",
            "data_time": f"{latest}T23:45:00+08:00" if latest else self._now(),
            "mode": "real",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
        slot: int | None = None,
    ) -> PortQueryResult:
        import time

        started = time.perf_counter()
        if self.hbase.enabled:
            try:
                rows = (
                    self.hbase.get_street_daily(district, street, date)
                    if daily
                    else self.hbase.scan_street_15min(district, street, date, slot=slot)
                )
                return {
                    "rows": rows,
                    "source": "hbase.cpw:street_daily" if daily else "hbase.cpw:street_15min",
                    "data_time": f"{date}T23:45:00+08:00",
                    "mode": "real",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                }
            except Exception:  # noqa: BLE001 - automatic MySQL fallback
                pass
        if daily:
            rows = self.ro_repo.fetch_all(
                "SELECT * FROM ads_street_daily WHERE date=%s AND district=%s AND street=%s",
                (date, district, street),
            )
            source = "mysql.ads_street_daily"
        else:
            # street-level 96-slot curve (same grain as HBase cpw:street_15min: street x date x slot)
            slot_clause = " AND p.slot=%s" if slot is not None else ""
            params = (date, district, street, int(slot)) if slot is not None else (date, district, street)
            rows = self.ro_repo.fetch_all(
                "SELECT p.slot, SUM(p.charge_load_kw) AS charge_load_kw, SUM(p.station_load_kw) AS station_load_kw,"
                " SUM(p.pv_gen_kw) AS pv_gen_kw, SUM(p.veh_count) AS veh_count,"
                " SUM(p.charging_veh_count) AS charging_veh_count, SUM(p.pile_occupied) AS pile_occupied,"
                " SUM(p.capacity_kw) AS capacity_kw, SUM(p.missing_power) AS missing_power,"
                " SUM(p.missing_vehicle) AS missing_vehicle, SUM(p.missing_pile) AS missing_pile,"
                " COUNT(*) AS grid_count"
                " FROM dws_panel p JOIN dim_grid g ON g.grid_id=p.grid_id"
                " WHERE p.date=%s AND g.district=%s AND g.street=%s" + slot_clause +
                " GROUP BY p.slot ORDER BY p.slot LIMIT 96",
                params,
            )
            source = "mysql.dws_panel"
        return {
            "rows": rows,
            "source": source,
            "data_time": f"{date}T23:45:00+08:00",
            "mode": "real",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def grid_scan(
        self, grid_id: str, date: str, *, slot: int | None = None
    ) -> PortQueryResult:
        import time

        started = time.perf_counter()
        if self.hbase.enabled:
            try:
                rows = self.hbase.scan_grid_15min(grid_id, date, slot)
                return {
                    "rows": rows,
                    "source": "hbase.cpw:grid_15min",
                    "data_time": f"{date}T23:45:00+08:00",
                    "mode": "real",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                }
            except Exception:  # noqa: BLE001 - automatic MySQL fallback
                pass
        params: tuple[Any, ...] = (grid_id, date)
        slot_clause = ""
        if slot is not None:
            slot_clause = " AND p.slot=%s"
            params = (grid_id, date, int(slot))
        rows = self.ro_repo.fetch_all(
            "SELECT p.date, p.slot, p.grid_id, g.district, g.street, p.charge_load_kw, "
            "p.station_load_kw, p.pv_gen_kw, p.charge_load_kw * 0.25 AS energy_kwh, "
            "p.veh_count, p.charging_veh_count, p.pile_occupied, p.capacity_kw, "
            "CASE WHEN p.capacity_kw > 0 THEN p.charge_load_kw / p.capacity_kw END AS load_ratio, "
            "p.missing_power, p.missing_vehicle, p.missing_pile "
            "FROM dws_panel p JOIN dim_grid g ON p.grid_id=g.grid_id "
            "WHERE p.grid_id=%s AND p.date=%s" + slot_clause + " ORDER BY p.slot LIMIT 96",
            params,
        )
        return {
            "rows": rows,
            "source": "mysql.dws_panel",
            "data_time": f"{date}T23:45:00+08:00",
            "mode": "real",
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def realtime_read(
        self,
        kind: RealtimeReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        import time

        from app.services.realtime import RealtimeService

        started = time.perf_counter()
        f = filters or {}
        svc = RealtimeService(repo=self.ro_repo)
        if kind == "overview":
            rows = [svc.get_overview(f.get("date"), f.get("slot"), f.get("scope", "city"), f.get("id"))]
            source = "kafka-flink.rt_grid_15min"
            data = rows[0]
            data_time = (data.get("connection") or {}).get("last_update") or self._now()
        elif kind == "timeseries":
            data = svc.get_timeseries(
                f.get("metric", "charge_load_kw"), int(f.get("limit", 12)),
                f.get("scope", "city"), f.get("id"),
            )
            rows = data["points"]
            source = "kafka-flink.rt_grid_15min"
            data_time = self._now()
        elif kind == "alerts":
            data = svc.get_alerts(
                f.get("date"), f.get("slot"), f.get("scope", "city"), f.get("id"),
                f.get("state", "all"), int(f.get("limit", 50)),
            )
            rows = data["items"]
            source = "kafka-flink.rt_alert"
            data_time = self._now()
        else:
            raise ValueError(f"Unsupported realtime_read kind: {kind}")
        return {
            "rows": rows,
            "source": source,
            "data_time": data_time,
            "mode": "replay",  # course replay processed through real Kafka/Flink (v1.2 §10.1)
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        raise NotImplementedError("forecast_read is implemented by Role C")


def get_default_ports() -> LocalDataSourcePorts:
    """Factory used by the FastAPI app / Role C tools to obtain B's concrete ports."""
    return LocalDataSourcePorts()
