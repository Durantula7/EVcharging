"""Chat / Agent QA domain schemas (Owned by Role C, aligned with v1.2 §10.6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

from app.schemas.common import ApiResponse, MetaMode

ChatChartType = Literal["single", "bar_horizontal", "line", "table", "none"]
TraceStrategy = Literal["template", "semantic", "model_sql", "tool_lookup", "llm", "fallback", "lookup"]
StepStatus = Literal["pending", "running", "ok", "empty", "failed", "skipped"]
LinkTargetPage = Literal["history", "realtime", "forecast"]
ChatMode = Literal["auto", "strict", "explore"]
ChatTurnStatus = Literal["answered", "partial", "clarify", "boundary"]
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
    parent_turn_id: str | None = Field(None, max_length=128)
    parent_output_id: str | None = Field(None, min_length=1, max_length=128)
    mode: ChatMode | None = "auto"
    resume: ChatResume | None = None

    @field_validator("mode")
    @classmethod
    def normalize_mode(cls, value: ChatMode | None) -> ChatMode:
        if value is None or value == "explore":
            return "auto"
        return value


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
    query_spec: dict[str, Any] = Field(default_factory=dict)
    correction: str | None = None
    metrics: list[SemanticMetric] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    grain: str = ""
    tables: list[str] = Field(default_factory=list)
    playbook: str | None = None
    certified: bool = True


class TaskRef(BaseModel):
    batch_id: int | None = None
    task_id: str | None = None
    role: Literal["main", "query", "analysis"] | None = None
    attempt: int = Field(default=1, ge=1)


class StageStep(TaskRef):
    step_id: str | None = None
    stage: str
    status: StageStatus
    elapsed_ms: float = 0.0
    detail: str = ""
    title: str = ""
    tags: list[str] = Field(default_factory=list)
    engine: str | None = None


class VerifyCheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class SourceItem(BaseModel):
    name: str
    source_type: str
    data_time: str | None = None
    mode: MetaMode = "real"


class PlanStep(TaskRef):
    goal: str = ""
    depends_on: list[str] = Field(default_factory=list)
    inputs: dict[str, Any] = Field(default_factory=dict)
    output_id: str | None = None
    step: int
    tool: str
    status: StepStatus
    summary: str


class TraceStep(TaskRef):
    params: dict[str, Any] = Field(default_factory=dict)
    engine: str | None = None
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


class MapSpec(BaseModel):
    """Explicit map payload for outputs whose result really has a matching geography layer."""

    page: Literal["history", "realtime", "forecast"] = "history"
    date: str
    date_range: list[str] | None = None
    slot: int = Field(default=0, ge=0, le=96)
    metric: str
    mode: Literal["grid", "district"] = "grid"
    focus: str | None = None
    street: str | None = None
    grid_id: str | None = None


class Evidence(BaseModel):
    evidence_id: str
    task_id: str
    expected_source: str
    actual_source: str
    mode: MetaMode
    scope: dict[str, Any] = Field(default_factory=dict)
    window: dict[str, Any] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    unit: str = ""
    metric: str = ""
    strategy: str = ""
    certified: bool = True
    question: str = ""
    engine: str | None = None
    rows_ref: str = ""
    error: str = ""


class ChatOutput(BaseModel):
    output_id: str
    title: str
    status: Literal["ok", "empty", "unavailable", "out_of_range", "insufficient"]
    query_method: Literal["template", "semantic", "model_sql", "tool_lookup", "lookup", "analysis", "unknown"]
    answer: str
    window: dict[str, Any] = Field(default_factory=dict)
    table: ResultTable | None = None
    chart_spec: ChartSpec | None = None
    chart_type: ChatChartType = "none"
    chart: dict[str, Any] | None = None
    link: ChatLink | None = None
    map_spec: MapSpec | None = None
    sql: str | None = None
    semantic: SemanticSummary | None = None
    checks: list[VerifyCheck] = Field(default_factory=list)
    sources: list[SourceItem] = Field(default_factory=list)
    trace: list[TraceStep] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    facts: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)
    follow_up_questions: list[str] = Field(default_factory=list)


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
    map_spec: MapSpec | None = None
    sql: str | None = None
    follow_up_questions: list[str] = Field(default_factory=list)
    parent_turn_id: str | None = None
    parent_output_id: str | None = None
    primary_output_id: str | None = None
    elapsed_ms: float | None = None
    outputs: list[ChatOutput] = Field(default_factory=list)
    graph_version: str | None = "v2"
    snapshot: dict[str, Any] = Field(default_factory=dict)
    mode: ChatMode | None = "auto"
    status: ChatTurnStatus = "answered"
    clarify: ClarifyPayload | None = None
    table: ResultTable | None = None
    chart_spec: ChartSpec | None = None
    semantic: SemanticSummary | None = None
    steps: list[StageStep] = Field(default_factory=list)
    checks: list[VerifyCheck] = Field(default_factory=list)


class ChatTurnResponse(ApiResponse[ChatTurnData]):
    """Unified `{meta, data}` contract for `POST /api/v1/chat/turn`."""
