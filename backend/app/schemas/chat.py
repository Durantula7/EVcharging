"""Chat / Agent QA domain schemas (Owned by Role C, aligned with v1.2 §10.6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from app.schemas.common import ApiResponse, MetaMode

ChatChartType = Literal["single", "bar_horizontal", "line", "table", "none"]
TraceStrategy = Literal["template", "llm", "fallback", "lookup"]
StepStatus = Literal["ok", "empty", "failed", "skipped"]
LinkTargetPage = Literal["history", "realtime", "forecast"]
ChatMode = Literal["strict", "explore"]
ChatTurnStatus = Literal["answered", "clarify", "boundary"]
StageStatus = Literal["running", "ok", "failed", "skipped"]
ColumnRole = Literal["time", "dimension", "measure"]


class ChatTurnContext(BaseModel):
    date: str | None = None
    page: LinkTargetPage | None = None
    slot: int | None = Field(default=None, ge=0, le=96)
    district: str | None = None
    street: str | None = None
    grid_id: str | None = None
    metric: str | None = None


class ChatResume(BaseModel):
    turn_id: str = Field(..., min_length=1, max_length=128)
    choice_id: str | None = None
    text: str | None = Field(default=None, max_length=200)


class ChatTurnRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    message: str = Field(..., min_length=1, max_length=500)
    context: ChatTurnContext | dict[str, Any] | None = None
    parent_turn_id: str | None = None
    mode: ChatMode = "strict"
    resume: ChatResume | None = None


class ClarifyOption(BaseModel):
    id: str
    label: str
    hint: str = ""


class ClarifyPayload(BaseModel):
    question: str
    reason: str
    slot: str
    options: list[ClarifyOption] = Field(default_factory=list)
    allow_free_text: bool = True


class TableColumn(BaseModel):
    key: str
    label: str
    unit: str = ""
    role: ColumnRole = "dimension"


class ResultTable(BaseModel):
    columns: list[TableColumn] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False


class ChartHighlight(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    field: str
    from_: Any = Field(..., alias="from")
    to: Any
    label: str

    @model_serializer(mode="plain")
    def _serialize_with_from(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "from": self.from_,
            "to": self.to,
            "label": self.label,
        }


class ChartSpec(BaseModel):
    mark: str
    encoding: dict[str, Any] = Field(default_factory=dict)
    sort: str | None = None
    top_n: int | None = None
    unit: str = ""
    title: str = ""
    highlights: list[ChartHighlight] = Field(default_factory=list)
    alternatives: list[str] = Field(default_factory=list)


class SemanticMetric(BaseModel):
    key: str
    label: str
    formula: str = ""
    unit: str = ""


class SemanticSummary(BaseModel):
    metrics: list[SemanticMetric] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    grain: str = ""
    tables: list[str] = Field(default_factory=list)
    playbook: str | None = None
    certified: bool = True


class StageStep(BaseModel):
    stage: str
    status: StageStatus
    elapsed_ms: float = 0.0
    detail: str = ""
    title: str = ""
    tags: list[str] = Field(default_factory=list)


class VerifyCheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""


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
    turn_id: str | None = None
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
    parent_turn_id: str | None = None
    mode: ChatMode = "strict"
    status: ChatTurnStatus = "answered"
    clarify: ClarifyPayload | None = None
    table: ResultTable | None = None
    chart_spec: ChartSpec | None = None
    semantic: SemanticSummary | None = None
    steps: list[StageStep] = Field(default_factory=list)
    checks: list[VerifyCheck] = Field(default_factory=list)


class ChatTurnResponse(ApiResponse[ChatTurnData]):
    """Unified `{meta, data}` contract for `POST /api/v1/chat/turn`."""
