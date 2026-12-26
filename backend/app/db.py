"""Database & optional HBase connection lifecycle manager (Shared Base).

Designed so FastAPI boots cleanly even when local Docker MySQL/HBase containers are stopped;
actual connection pools (`cpw_rw` for business/ETL writes and `cpw_ro` for Role C NL2SQL
SELECT-only queries) will be wired in Phase 1/2.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings


@dataclass
class DatabaseManager:
    """Holds dual MySQL pools (`cpw_rw` / `cpw_ro`) and optional HBase client state."""

    settings: Settings
    rw_pool_ready: bool = False
    ro_pool_ready: bool = False
    hbase_ready: bool = False

    def init_pools(self) -> None:
        """Initialize lazy connection pools during FastAPI lifespan startup."""
        # Phase 2 will instantiate PyMySQL pools with MAX_EXECUTION_TIME=10000ms.
        self.rw_pool_ready = False
        self.ro_pool_ready = False
        self.hbase_ready = False

    def close_pools(self) -> None:
        """Close open pools gracefully on FastAPI shutdown."""
        self.rw_pool_ready = False
        self.ro_pool_ready = False
        self.hbase_ready = False
