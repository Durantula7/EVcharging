"""Chat / Agent QA domain schemas (Owned by Role C, aligned with v1.2 §10.6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.schemas.common import ApiResponse, MetaMode

ChatChartType = Literal["single", "bar_horizontal", "line", "table", "none"]
TraceStrategy = Literal["template", "semantic", "model_sql", "tool_lookup", "llm", "fallback", "lookup"]
StepStatus = Literal["pending", "running", "ok", "empty", "failed", "skipped"]
LinkTargetPage = Literal["history", "realtime", "forecast"]

ChatTurnStatus = Literal["answered", "partial", "clarify", "boundary", "failed", "cancelled"]
StageStatus = Literal["running", "ok", "failed", "skipped"]
ColumnRole = Literal["time", "dimension", "measure"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChatTurnContext(Input):
    date: str | None = None
    page: LinkTargetPage | None = None
    slot: int | None = Field(default=None, ge=1, le=96)
    district: str | None = None
    street: str | None = None
    grid_id: str | None = None
    metric: str | None = None


class ChatResume(Input):
    turn_id: str = Field(..., min_length=1, max_length=128)
    choice_id: str | None = None
    text: str | None = Field(default=None, max_length=200)


    @model_validator(mode="after")
    def one_reply(self):
        if bool(self.choice_id) == bool(self.text):
            raise ValueError("请选择一个选项或填写补充说明")
        return self


class FocusRef(Input):
    turn_id: str = Field(min_length=1, max_length=128)
    result_id: str = Field(min_length=1, max_length=128)


class ChatTurnRequest(Input):
    contract_version: Literal[2]
    client_turn_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{8,80}$")
    session_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=500)
    context: ChatTurnContext | None = None
    focus_ref: FocusRef | None = None
    resume: ChatResume | None = None
    followup: ChatResume | None = None

    @model_validator(mode="after")
    def one_target(self):
        if self.followup and (self.resume or self.focus_ref or not self.followup.choice_id):
            raise ValueError("请单独选择要继续的分项。")
        return self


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
    certified: bool = True


ProgressKind = Literal["stage", "thought", "plan", "tool", "route", "sql", "observe", "guard"]
ThoughtSource = Literal["model", "reasoning", "rule", "system", ""]


class Progress(BaseModel):
    call_id: str
    actor: Literal["main", "data", "tool", "runtime"]
    title: str
    status: StageStatus
    detail: str = ""
    elapsed_ms: float = 0
    duration_ms: float | None = None
    kind: ProgressKind = "stage"
    thought: str = ""
    thought_source: ThoughtSource = ""
    routes: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class ReadRecord(BaseModel):
    read_id: str
    cache_hits: int = 0
    call_id: str
    engine: str
    method: str
    status: str
    source: str | None = None
    row_count: int | None = None
    duration_ms: float | None = None
    read_ms: float | None = None
    connect_ms: float | None = None
    sql: str | None = None


class VerifyCheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class SourceItem(BaseModel):
    name: str
    source_type: str
    data_time: str | None = None
    mode: MetaMode = "real"


class TraceStep(BaseModel):
    read_id: str | None = None
    task_id: str | None = None
    attempt: int = 1
    params: dict[str, Any] = Field(default_factory=dict)
    engine: str | None = None
    step: int
    tool: str
    strategy: TraceStrategy
    status: StepStatus
    elapsed_ms: float
    read_ms: float | None = None
    connect_ms: float | None = None
    row_count: int | None = None
    source: str | None = None
    summary: str
    sql: str | None = None
    route: dict[str, Any] | None = None


class ChatLocation(BaseModel):
    scope: Literal["city", "district", "street", "grid"] | None = None
    experiment: Literal["rolling", "blind"] | None = None
    date_range: list[str] | None = None


class ChatLink(ChatLocation):
    page: LinkTargetPage
    date: str | None = None
    focus: str | None = None
    street: str | None = None
    grid_id: str | None = None
    slot: int | None = None
    metric: str | None = None


class MapSpec(ChatLocation):
    page: LinkTargetPage = "history"
    date: str
    slot: int = 0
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
    route: dict[str, Any] | None = None


class ChatOutput(BaseModel):
    result_id: str
    title: str
    status: Literal["ok", "empty", "unavailable", "out_of_range", "insufficient", "partial", "rejected", "timeout", "unsupported", "unverified"]
    query_method: Literal["template", "semantic", "model_sql", "tool_lookup", "lookup", "fallback", "analysis", "unknown"]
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


class ModelUsage(BaseModel):
    calls: int = 0
    stages: list[str] = Field(default_factory=list)
    tokens: int = 0
    tokens_reported: bool = True
    failures: list[dict[str, str]] = Field(default_factory=list)
    tool_calls: int = 0
    reads: int = 0


class ChatTurnData(BaseModel):
    contract_version: Literal[2] = 2
    session_id: str
    turn_id: str
    status: ChatTurnStatus
    answer: str
    outputs: list[ChatOutput] = Field(default_factory=list)
    primary_result_id: str | None = None
    unmet: list[str] = Field(default_factory=list)
    clarify: ClarifyPayload | None = None
    read_log: list[ReadRecord] = Field(default_factory=list)
    usage: ModelUsage = Field(default_factory=ModelUsage)
    progress: list[Progress] = Field(default_factory=list)
    elapsed_ms: float = 0
    follow_up_questions: list[str] = Field(default_factory=list)
    reconciliation: dict[str, Any] | None = None
    reconciliation_requested: bool = False
    archived: bool = False


class ChatTurnResponse(ApiResponse[ChatTurnData]):
    """Final JSON response and NDJSON terminal payload use the same contract."""
