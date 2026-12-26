"""Chat / Agent QA domain schemas (Owned by Role C, aligned with v1.2 §10.6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ApiResponse, MetaMode

ChatChartType = Literal["single", "bar_horizontal", "line", "table", "none"]
TraceStrategy = Literal["template", "llm", "fallback", "lookup"]
StepStatus = Literal["ok", "empty", "failed", "skipped"]
LinkTargetPage = Literal["history", "realtime", "forecast"]


class ChatTurnContext(BaseModel):
    date: str | None = None
    page: LinkTargetPage | None = None
    slot: int | None = Field(default=None, ge=0, le=96)
    district: str | None = None
    street: str | None = None
    grid_id: str | None = None
    metric: str | None = None


class ChatTurnRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    message: str = Field(..., min_length=1, max_length=500)
    context: ChatTurnContext | dict[str, Any] | None = None


class SourceItem(BaseModel):
    name: str
    source_type: str
    data_time: str | None = None
    mode: MetaMode = "real"


class PlanStep(BaseModel):
    step: int
    tool: str
    status: StepStatus
    summary: str


class TraceStep(BaseModel):
    step: int
    tool: str
    strategy: TraceStrategy
    status: StepStatus
    elapsed_ms: float
    row_count: int | None = None
    source: str | None = None
    summary: str
    sql: str | None = None


class ChatLink(BaseModel):
    page: LinkTargetPage
    date: str | None = None
    focus: str | None = None
    street: str | None = None
    grid_id: str | None = None
    slot: int | None = None
    metric: str | None = None


class ChatTurnData(BaseModel):
    """Structured multi-turn QA payload wrapped inside unified `{meta, data}` envelope."""

    session_id: str
    turn_id: str
    intent: str = "unknown"
    answer: str
    chart_type: ChatChartType = "none"
    chart: dict[str, Any] | None = None
    sources: list[SourceItem] = Field(default_factory=list)
    plan: list[PlanStep] = Field(default_factory=list)
    trace: list[TraceStep] = Field(default_factory=list)
    link: ChatLink | None = None
    sql: str | None = None
    follow_up_questions: list[str] = Field(default_factory=list)


class ChatTurnResponse(ApiResponse[ChatTurnData]):
    """Unified `{meta, data}` contract for `POST /api/v1/chat/turn`."""
