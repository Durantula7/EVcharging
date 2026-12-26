"""MySQL cpw_app repository adapter (Role B).

Connection-reusing PyMySQL helper used by B's ETL, history/realtime services and the
internal `ports.py` adapter. C's Agent must execute SELECTs through the read-only
`cpw_ro` account (readonly=True).
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from app.config import Settings, get_settings


class MySQLRepository:
    """Parameterized repository with rw/ro account separation and lazy reconnect."""

    def __init__(self, settings: Settings | None = None, *, readonly: bool = False) -> None:
        self.settings = settings or get_settings()
        self.readonly = readonly
        self.last_error: str | None = None
        self._conn: Any = None

    def _credentials(self) -> tuple[str, str]:
        s = self.settings
        if self.readonly:
            return s.mysql_ro_user, s.mysql_ro_password
        return s.mysql_user, s.mysql_password

    def _new_conn(self, *, use_root: bool = False) -> Any:
        import pymysql
        from pymysql.cursors import DictCursor

        s = self.settings
        if use_root:
            import os
            from dotenv import dotenv_values

            env_file = s.model_config.get("env_file") or []
            file_values = dotenv_values(env_file) if env_file else {}
            pwd = os.environ.get("MYSQL_ROOT_PASSWORD") or str(file_values.get("MYSQL_ROOT_PASSWORD") or "change_me_dev")
            user = "root"
        else:
            user, pwd = self._credentials()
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

    def _ensure_conn(self) -> Any:
        if self._conn is not None:
            try:
                self._conn.ping(reconnect=True)
                return self._conn
            except Exception:  # noqa: BLE001
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
        self._conn = self._new_conn()
        return self._conn

    @contextmanager
    def _connect(self, *, use_root: bool = False, autocommit: bool = True) -> Iterator[Any]:
        if use_root:
            conn = self._new_conn(use_root=True)
            try:
                yield conn
            finally:
                conn.close()
            return
        conn = self._ensure_conn()
        try:
            yield conn
        except Exception:
            # Drop the connection so the next call reconnects cleanly.
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
            raise

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise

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
