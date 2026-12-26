"""Four restricted sub-agent/tool contracts for Main Agent (Owned by Role C).

Registered exclusively on the backend per 开发与协作指南.md §10.6:
1. `hive_query`      - Read-only SQL over 18 whitelisted tables (`cpw_ro`, LIMIT 500, 10s timeout)
2. `hbase_lookup`    - Street 96-slot prefix scan / grid snapshot lookup (MySQL fallback)
3. `realtime_stats`  - Current realtime window & alerts via Role B service/API
4. `forecast_lookup` - Forecast series, metrics & 4-slot warnings via Role C forecast service
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

ToolSourceStatus = Literal["ready", "unavailable", "placeholder", "mock"]


class BaseAgentTool(ABC):
    """Unified minimal contract required by 开发与协作指南.md §3."""

    tool_name: str
    input_schema: dict[str, Any]

    @abstractmethod
    def source_status(self) -> ToolSourceStatus:
        """Report honest connectivity/mode status of this tool's backing data source."""

    @abstractmethod
    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run the restricted tool query and return structured result + provenance."""


class HiveQueryTool(BaseAgentTool):
    tool_name = "hive_query"
    input_schema = {
        "type": "object",
        "properties": {
            "sql": {"type": "string"},
            "params": {"type": "array"},
        },
        "required": ["sql"],
    }

    def source_status(self) -> ToolSourceStatus:
        return "unavailable"

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"HiveQueryTool.execute is owned by Role C (params={params}).")


class HBaseLookupTool(BaseAgentTool):
    tool_name = "hbase_lookup"
    input_schema = {
        "type": "object",
        "properties": {
            "lookup_type": {"type": "string", "enum": ["street_15min", "street_daily", "grid_latest"]},
            "district": {"type": "string"},
            "street": {"type": "string"},
            "grid_id": {"type": "string"},
            "date": {"type": "string"},
        },
        "required": ["lookup_type"],
    }

    def source_status(self) -> ToolSourceStatus:
        return "unavailable"

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"HBaseLookupTool.execute is owned by Role C (params={params}).")


class RealtimeStatsTool(BaseAgentTool):
    tool_name = "realtime_stats"
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "enum": ["overview", "alerts", "rules"]},
        },
        "required": ["query"],
    }

    def source_status(self) -> ToolSourceStatus:
        return "unavailable"

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"RealtimeStatsTool.execute is owned by Role C (params={params}).")


class ForecastLookupTool(BaseAgentTool):
    tool_name = "forecast_lookup"
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "enum": ["overview", "series", "alerts"]},
            "date": {"type": "string"},
            "scope": {"type": "string"},
            "id": {"type": "string"},
        },
        "required": ["query"],
    }

    def source_status(self) -> ToolSourceStatus:
        return "placeholder"

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"ForecastLookupTool.execute is owned by Role C (params={params}).")


def build_default_tool_registry() -> dict[str, BaseAgentTool]:
    """Instantiate the 4 standard backend-registered Agent tools."""
    tools: tuple[BaseAgentTool, ...] = (
        HiveQueryTool(),
        HBaseLookupTool(),
        RealtimeStatsTool(),
        ForecastLookupTool(),
    )
    return {t.tool_name: t for t in tools}
