"""Database & optional HBase connection lifecycle manager (Role B).

The API must boot even when MySQL/HBase are offline. On startup we perform a
short, non-blocking connectivity probe so `/api/v1/health` reports honest
`connected` flags instead of a hard-coded skeleton value.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass

from app.config import Settings


def _probe_mysql(settings: Settings, user: str, password: str) -> bool:
    try:
        import pymysql  # type: ignore

        conn = pymysql.connect(
            host=settings.mysql_host,
            port=int(settings.mysql_port),
            user=user,
            password=password,
            database=settings.mysql_database,
            connect_timeout=2,
            read_timeout=2,
            write_timeout=2,
        )
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            conn.close()
        return True
    except Exception:  # noqa: BLE001 - health/startup must never crash on DB outage
        return False


def _probe_tcp(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class DatabaseManager:
    """Holds dual MySQL accounts (`cpw_rw` / `cpw_ro`) and optional HBase probe state."""

    settings: Settings
    rw_pool_ready: bool = False
    ro_pool_ready: bool = False
    hbase_ready: bool = False

    def init_pools(self) -> None:
        """Probe database connectivity during FastAPI lifespan startup (never raises)."""
        self.rw_pool_ready = _probe_mysql(self.settings, self.settings.mysql_user, self.settings.mysql_password)
        self.ro_pool_ready = _probe_mysql(self.settings, self.settings.mysql_ro_user, self.settings.mysql_ro_password)
        self.hbase_ready = bool(self.settings.hbase_enabled) and _probe_tcp(
            self.settings.hbase_thrift_host, self.settings.hbase_thrift_port
        )
        if self.rw_pool_ready or self.ro_pool_ready:
            try:
                from app.data_sources.mysql_repo import warm_mysql_pool

                if self.rw_pool_ready:
                    warm_mysql_pool(self.settings, readonly=False, count=4)
                if self.ro_pool_ready:
                    warm_mysql_pool(self.settings, readonly=True, count=2)
            except Exception:  # noqa: BLE001 - warmup is best effort, never block startup
                pass

    def close_pools(self) -> None:
        """Close open pools gracefully on FastAPI shutdown."""
        from app.data_sources.mysql_repo import close_mysql_pools

        close_mysql_pools()
        self.rw_pool_ready = False
        self.ro_pool_ready = False
        self.hbase_ready = False
