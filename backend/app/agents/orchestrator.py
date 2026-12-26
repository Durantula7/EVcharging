"""Main Agent orchestrator for multi-turn `/api/v1/chat/turn` (Owned by Role C, v1.2 §8.2 & §10.6)."""

from __future__ import annotations

from app.agents.tools import BaseAgentTool, build_default_tool_registry
from app.data_sources.ports import DataSourcePorts
from app.schemas.chat import (
    ChatChartType,
    ChatLink,
    ChatTurnContext,
    ChatTurnData,
    ChatTurnRequest,
    ChatTurnResponse,
    PlanStep,
    SourceItem,
    TraceStep,
)


class AgentOrchestrator:
    """Main Agent coordinating multi-turn context, `plan`, `trace`, and the 4 restricted sub-agents."""

    def __init__(
        self,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
    ) -> None:
        self.ports = ports
        self.tools = tools or build_default_tool_registry()

    async def handle_turn(self, request: ChatTurnRequest) -> ChatTurnResponse:
        raise NotImplementedError(
            f"AgentOrchestrator.handle_turn is owned by Role C (session={request.session_id!r})."
        )


__all__ = [
    "AgentOrchestrator",
    "ChatChartType",
    "ChatLink",
    "ChatTurnContext",
    "ChatTurnData",
    "ChatTurnRequest",
    "ChatTurnResponse",
    "PlanStep",
    "SourceItem",
    "TraceStep",
]
