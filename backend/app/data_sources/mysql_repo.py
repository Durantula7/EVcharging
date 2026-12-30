"""MySQL cpw_app repository adapter (Role B).

Connection-reusing PyMySQL helper used by B's ETL, history/realtime services and the
internal `ports.py` adapter. C's Agent must execute SELECTs through the read-only
`cpw_ro` account (readonly=True).
"""

from __future__ import annotations

from contextlib import contextmanager
import queue
import re
import threading
from typing import Any, Iterator, Sequence

from app.config import Settings, get_settings

FORECAST_TABLES: frozenset[str] = frozenset(
    {
        "ads_forecast",
        "ads_forecast_series",
        "ads_forecast_metrics",
        "ads_forecast_alerts",
    }
)
FORECAST_MISSING_TABLE_SOURCE = "cpw_app.dws_panel (历史同段均值基线)"
FORECAST_MISSING_TABLE_NOTE = "预测表缺失（MySQL 1146），已自动降级为历史同段均值基线"
_FORECAST_TABLE_RE = re.compile(
    r"\b(?:cpw_app\.)?`?(ads_forecast(?:_series|_metrics|_alerts)?)`?\b",
    re.IGNORECASE,
)


def is_mysql_missing_table_error(exc: BaseException | None) -> bool:
    """Return True when `exc` (or its causal chain) represents MySQL Error 1146 (missing table)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        errno = getattr(cur, "errno", None)
        if errno == 1146:
            return True
        args = getattr(cur, "args", ())
        if args and args[0] == 1146:
            return True
        msg = str(cur).lower()
        if "1146" in msg or "doesn't exist" in msg:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def is_forecast_table_sql(sql: str) -> bool:
    """Return True when a SQL statement references any `ads_forecast*` table."""
    return bool(_FORECAST_TABLE_RE.search(sql or ""))


_POOL_TIMEOUT_SEC = 10.0
_pools: dict[tuple[Any, ...], "_ConnectionPool"] = {}
_pools_lock = threading.Lock()


def _safe_close(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _open_connection(settings: Settings, readonly: bool, *, use_root: bool = False) -> Any:
    """Open one PyMySQL connection for the rw/ro account (or root when explicitly requested)."""
    import pymysql
    from pymysql.cursors import DictCursor

    s = settings
    if use_root:
        import os
        from dotenv import dotenv_values

        env_file = s.model_config.get("env_file") or []
        file_values = dotenv_values(env_file) if env_file else {}
        pwd = os.environ.get("MYSQL_ROOT_PASSWORD") or str(file_values.get("MYSQL_ROOT_PASSWORD") or "change_me_dev")
        user = "root"
    elif readonly:
        user, pwd = s.mysql_ro_user, s.mysql_ro_password
    else:
        user, pwd = s.mysql_user, s.mysql_password
    return pymysql.connect(
        host=s.mysql_host,
        port=int(s.mysql_port),
        user=user,
        password=pwd,
        database=s.mysql_database,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=True,
        connect_timeout=5,
        read_timeout=300,
        write_timeout=300,
    )


class _ConnectionPool:
    """Small bounded pool: reuse authenticated connections and avoid per-request handshakes."""

    def __init__(self, settings: Settings, readonly: bool, max_size: int) -> None:
        self._settings = settings
        self._readonly = readonly
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=max_size)
        self._slots = threading.BoundedSemaphore(max_size)
        self._closed = False

    def acquire(self) -> Any:
        if self._closed:
            raise RuntimeError("MySQL connection pool is closed")
        if not self._slots.acquire(timeout=_POOL_TIMEOUT_SEC):
            raise TimeoutError("MySQL connection pool exhausted")
        try:
            while True:
                try:
                    conn = self._idle.get_nowait()
                except queue.Empty:
                    break
                try:
                    # ping(reconnect=False) only verifies liveness; stale idle sockets are
                    # replaced below with a fresh connection without PyMySQL's deprecated reconnect.
                    conn.ping(reconnect=False)
                    return conn
                except Exception:  # noqa: BLE001 - stale idle connection, replace it
                    _safe_close(conn)
            return _open_connection(self._settings, self._readonly)
        except Exception:
            self._slots.release()
            raise

    def release(self, conn: Any, *, healthy: bool) -> None:
        if not healthy or self._closed:
            _safe_close(conn)
            self._slots.release()
            return
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            _safe_close(conn)
        finally:
            self._slots.release()

    def close_idle(self) -> None:
        self._closed = True
        while True:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            _safe_close(conn)


def _pool_key(settings: Settings, readonly: bool) -> tuple[Any, ...]:
    if readonly:
        user, password = settings.mysql_ro_user, settings.mysql_ro_password
    else:
        user, password = settings.mysql_user, settings.mysql_password
    return (
        settings.mysql_host,
        int(settings.mysql_port),
        settings.mysql_database,
        user,
        password,
    )


def _acquire_pooled(settings: Settings, readonly: bool) -> tuple[_ConnectionPool, Any]:
    key = _pool_key(settings, readonly)
    with _pools_lock:
        pool = _pools.get(key)
        if pool is None:
            size = max(1, int(getattr(settings, "mysql_pool_size", 16)))
            pool = _ConnectionPool(settings, readonly, size)
            _pools[key] = pool
    return pool, pool.acquire()


def warm_mysql_pool(settings: Settings | None = None, *, readonly: bool = False, count: int = 4) -> int:
    """Pre-open a few pooled connections so the first burst of dashboard reads skips handshakes."""
    s = settings or get_settings()
    key = _pool_key(s, readonly)
    with _pools_lock:
        pool = _pools.get(key)
        if pool is None:
            size = max(1, int(getattr(s, "mysql_pool_size", 16)))
            pool = _ConnectionPool(s, readonly, size)
            _pools[key] = pool
    held: list[Any] = []
    opened = 0
    try:
        for _ in range(max(0, int(count))):
            try:
                held.append(pool.acquire())
                opened += 1
            except Exception:  # noqa: BLE001 - warmup is best effort
                break
    finally:
        for conn in held:
            pool.release(conn, healthy=True)
    return opened


def close_mysql_pools() -> None:
    """Close all idle pooled connections (called from FastAPI shutdown / tests)."""
    with _pools_lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        pool.close_idle()


class MySQLRepository:
    """Parameterized repository with rw/ro account separation and a shared per-process pool."""

    def __init__(self, settings: Settings | None = None, *, readonly: bool = False) -> None:
        self.settings = settings or get_settings()
        self.readonly = readonly
        self.last_error: str | None = None
        self._transaction_connection = None

    @property
    def in_transaction(self) -> bool:
        return self._transaction_connection is not None

    @contextmanager
    def transaction(self) -> Iterator[MySQLRepository]:
        """Yield a private repository bound to one pooled transaction."""
        if self._transaction_connection is not None:
            raise RuntimeError("Nested repository transactions are not supported")
        with self._connect() as conn:
            bound = MySQLRepository(self.settings, readonly=self.readonly)
            bound._transaction_connection = conn
            conn.begin()
            try:
                yield bound
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                bound._transaction_connection = None

    def _new_conn(self, *, use_root: bool = False) -> Any:
        return _open_connection(self.settings, self.readonly, use_root=use_root)

    @contextmanager
    def _connect(self, *, use_root: bool = False, autocommit: bool = True) -> Iterator[Any]:
        if self._transaction_connection is not None:
            if use_root:
                raise ValueError("Cannot change credentials inside a transaction")
            yield self._transaction_connection
            return
        if use_root:
            conn = self._new_conn(use_root=True)
            try:
                yield conn
            finally:
                _safe_close(conn)
            return
        pool, conn = _acquire_pooled(self.settings, self.readonly)
        healthy = False
        try:
            yield conn
            healthy = True
        finally:
            pool.release(conn, healthy=healthy)

    def close(self) -> None:
        """Compatibility no-op: pooled connections are returned after every query."""
        return None

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            if is_forecast_table_sql(sql) and is_mysql_missing_table_error(exc):
                return self.fetch_forecast_slot_mean_baseline(sql=sql)
            raise

    def fetch_forecast_slot_mean_baseline(
        self,
        *,
        sql: str = "",
        target_date: str = "2026-09-07",
        slots: Sequence[int] | None = None,
        district: str | None = None,
        street: str | None = None,
        grid_id: str | None = None,
        baseline_start: str = "2026-09-02",
        baseline_end: str = "2026-09-04",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Compute historical same-slot mean baseline from `dws_panel` when forecast tables are absent (1146)."""
        sql_l = (sql or "").lower()
        if "ads_forecast_series" in sql_l:
            clauses = ["p.date BETWEEN %s AND %s", "p.missing_power = 0"]
            qparams: list[Any] = [baseline_start, baseline_end]
            if district:
                clauses.append("g.district = %s")
                qparams.append(district)
            if street:
                clauses.append("g.street = %s")
                qparams.append(street)
            if grid_id:
                clauses.append("p.grid_id = %s")
                qparams.append(grid_id)
            baseline_sql = (
                "SELECT sub.slot, AVG(sub.slot_load_kw) AS predicted_kw "
                "FROM ("
                "  SELECT p.date, p.slot, SUM(p.charge_load_kw) AS slot_load_kw "
                "  FROM dws_panel AS p "
                "  JOIN dim_grid AS g ON p.grid_id = g.grid_id "
                f"  WHERE {' AND '.join(clauses)} "
                "  GROUP BY p.date, p.slot"
                ") AS sub "
                "GROUP BY sub.slot ORDER BY sub.slot ASC LIMIT 96"
            )
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(baseline_sql, tuple(qparams))
                rows = list(cur.fetchall())
            for row in rows:
                row["date"] = target_date
                row["model_name"] = "grid_slot_mean"
                row["placeholder"] = True
                row["source"] = FORECAST_MISSING_TABLE_SOURCE
                row["source_note"] = FORECAST_MISSING_TABLE_NOTE
            return rows

        target_slots = [int(s) for s in (slots or (73, 74, 75, 76)) if 1 <= int(s) <= 96]
        clauses = ["p.date BETWEEN %s AND %s"]
        qparams = [baseline_start, baseline_end]
        if target_slots:
            placeholders = ", ".join(["%s"] * len(target_slots))
            clauses.append(f"p.slot IN ({placeholders})")
            qparams.extend(target_slots)
        if district:
            clauses.append("g.district = %s")
            qparams.append(district)
        if street:
            clauses.append("g.street = %s")
            qparams.append(street)
        if grid_id:
            clauses.append("p.grid_id = %s")
            qparams.append(grid_id)

        eff_limit = max(1, min(int(limit), 500))
        baseline_sql = (
            "SELECT "
            "p.slot AS target_slot, "
            "p.grid_id, g.district, g.street, g.lng, g.lat, "
            "AVG(CASE WHEN p.missing_power = 0 THEN p.charge_load_kw END) AS predicted_charge_load_kw, "
            "AVG(CASE WHEN p.missing_vehicle = 0 THEN p.charging_veh_count END) AS predicted_charging_veh_count, "
            "COALESCE(pi.capacity_kw, AVG(p.capacity_kw), 0) AS capacity_kw, "
            "COALESCE(pi.pile_count, 0) AS pile_count "
            "FROM dws_panel AS p "
            "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "LEFT JOIN ("
            "  SELECT grid_id, SUM(rated_power_kw) AS capacity_kw, COUNT(*) AS pile_count "
            "  FROM dim_pile_info GROUP BY grid_id"
            ") AS pi ON p.grid_id = pi.grid_id "
            f"WHERE {' AND '.join(clauses)} "
            "GROUP BY p.slot, p.grid_id, g.district, g.street, g.lng, g.lat, pi.capacity_kw, pi.pile_count "
            f"ORDER BY p.slot ASC, predicted_charge_load_kw DESC LIMIT {eff_limit}"
        )
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(baseline_sql, tuple(qparams))
            rows = list(cur.fetchall())
        for row in rows:
            row["target_date"] = target_date
            row["date"] = target_date
            row["model_name"] = "grid_slot_mean"
            row["placeholder"] = True
            row["source"] = FORECAST_MISSING_TABLE_SOURCE
            row["source_note"] = FORECAST_MISSING_TABLE_NOTE
        return rows

    def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.fetch_all(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            affected = cur.execute(sql, params)
            return int(affected or 0)

    def execute_many(self, sql: str, rows: Sequence[Sequence[Any]], *, chunk_size: int = 5000) -> int:
        """Execute the same parameterized statement for many rows (idempotent upserts)."""
        total = 0
        if not rows:
            return 0
        with self._connect() as conn, conn.cursor() as cur:
            for i in range(0, len(rows), chunk_size):
                chunk = rows[i : i + chunk_size]
                cur.executemany(sql, chunk)
                total += len(chunk)
        return total

    def ping(self) -> bool:
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        except Exception:  # noqa: BLE001
            return False
