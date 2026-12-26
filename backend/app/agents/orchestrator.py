"""Top-level Agent orchestrator for P2 intelligent data QA (Owned by Role C).

Pipeline: lexicon slot extraction -> intent classification -> 18-table context retrieval
-> template primary path / LLM fallback -> sqlglot 6-gate AST guard
-> parameterized cpw_ro execution -> auto chart + grounded conclusion + P1 link.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.chart import ChartType
from app.schemas.common import Meta


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="Chinese natural-language query")
    session_id: str | None = Field(default=None, description="Optional frontend conversation session id")


class ChatResponse(BaseModel):
    meta: Meta
    sql: str | None = None
    rows: list[dict[str, Any]] = Field(default_factory=list)
    chart_type: ChartType = "table"
    conclusion: str
    link: dict[str, Any] = Field(default_factory=dict)
    trace: dict[str, Any] = Field(default_factory=dict)


class AgentOrchestrator:
    """Main entry point owned by Role C."""

    def handle(self, request: ChatRequest) -> ChatResponse:
        raise NotImplementedError(
            f"AgentOrchestrator.handle is owned by Role C (question={request.question!r})."
        )
