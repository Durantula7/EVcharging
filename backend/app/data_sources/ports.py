"""Backend internal data-access port contract between Role B and Role C (v1.2 §7.2).

Role B implements concrete adapters behind `DataSourcePorts`; Role C writes sub-agents
against this protocol and implements test doubles with the identical async signatures.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, Sequence, TypedDict

from app.schemas.common import MetaMode

SqlEngine = Literal["hive", "mysql"]
RealtimeReadKind = Literal["overview", "timeseries", "alerts"]
ForecastReadKind = Literal["overview", "series", "heatmap", "grid", "alerts", "rules"]


class PortQueryResult(TypedDict):
    """Unified return structure defined in 开发与协作指南.md v1.2 §7.2."""

    rows: list[dict[str, Any]]
    source: str
    data_time: str | None
    mode: MetaMode
    elapsed_ms: float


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
    ) -> PortQueryResult:
        """Prefix scan against HBase `cpw:street_15min` (<=96 rows) or `cpw:street_daily`."""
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
