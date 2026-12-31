"""Controlled QuerySpec DSL (Pydantic v2) for P2 NL2SQL (Owned by Role C)."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.agents.semantic.metrics import METRIC_REGISTRY

IntentType = Literal["aggregate", "ranking", "filter", "time", "compare", "navigate"]
FilterOp = Literal["=", "!=", ">", ">=", "<", "<=", "IN", "BETWEEN"]
MeasureOp = Literal["=", "!=", ">", ">=", "<", "<=", "BETWEEN"]
ThresholdScope = Literal["row", "any_slot", "any_day", "all_days", "cumulative"]


def describe_bounds(bounds, unit: str) -> str:
    labels = {">":"超过", ">=":"不低于", "<":"低于", "<=":"不超过", "=":"等于", "!=":"不等于"}
    def quantity(value):
        if unit == "ratio":
            return f"{value * 100:g}%"
        return f"{value:g} {unit}".strip()
    return "且".join(f"{labels.get(op, op)} {quantity(value)}" for op, value in bounds)


def threshold_scope(text: str) -> ThresholdScope:
    """The date interval alone does not determine where a threshold applies."""
    if re.search(r"任[一意何]?(?:个)?(?:时段|窗口)|某一?时段|单个?时段", text):
        return "any_slot"
    if re.search(r"任[一意何]?(?:一)?[天日]|某一?[天日]|至少一[天日]|单[天日]", text):
        return "any_day"
    if re.search(r"每[天日]|每一[天日]|各[天日]|[天日](?:都|均)(?:大于|小于|超过|高于|低于|满足|达标)", text):
        return "all_days"
    if re.search(r"累计|累积|总计|合计|总量|全天|总充电量|[总之求]和|相加|加(?:在一[起块]|起来)", text):
        return "cumulative"
    return "row"

ALLOWED_FILTER_FIELDS: frozenset[str] = frozenset(
    {
        "date",
        "slot",
        "district",
        "street",
        "grid_id",
        "group_key",
        "pile_type",
        "operator",
        "status",
        "metric_key",
        "swap_station",
    }
)

ALLOWED_GROUP_BY_FIELDS: frozenset[str] = frozenset(
    {
        "date",
        "slot",
        "district",
        "street",
        "grid_id",
        "group_key",
        "pile_type",
        "operator",
        "status",
        "metric_key",
    }
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FilterSpec(BaseModel, extra="forbid"):
    """Dimension or time filter predicate."""

    field: str
    op: FilterOp = "="
    value: Any

    @field_validator("field")
    @classmethod
    def _validate_field(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned not in ALLOWED_FILTER_FIELDS:
            raise ValueError(f"Unsupported filter field: {v!r}")
        return cleaned

    @field_validator("value")
    @classmethod
    def _validate_value(cls, v: Any, info: Any) -> Any:
        op = info.data.get("op")
        if op == "IN" and not isinstance(v, (list, tuple, set)):
            raise ValueError("IN filter requires a sequence value")
        if op == "BETWEEN" and (not isinstance(v, (list, tuple)) or len(v) != 2):
            raise ValueError("BETWEEN filter requires a 2-element sequence")
        return list(v) if isinstance(v, (tuple, set)) else v


class MeasureFilterSpec(BaseModel, extra="forbid"):
    """Measure threshold filter predicate (e.g., load_ratio > 0.01, pile_count > 0)."""

    metric: str
    op: MeasureOp = ">"
    value: Any

    @field_validator("metric")
    @classmethod
    def _validate_metric(cls, v: str) -> str:
        if v not in METRIC_REGISTRY:
            raise ValueError(f"Unknown metric in MeasureFilterSpec: {v!r}")
        return v


class OrderSpec(BaseModel, extra="forbid"):
    """Sort ordering specification."""

    field: str
    direction: Literal["ASC", "DESC"] = "DESC"


class QuerySpec(BaseModel, extra="forbid"):
    """Controlled semantic query specification compiled into read-only MySQL AST."""

    intent: IntentType
    metrics: list[str] = Field(default_factory=list)
    group_by: list[str] = Field(default_factory=list)
    partition_by: list[str] = Field(default_factory=list, strict=True)
    filters: list[FilterSpec] = Field(default_factory=list)
    measure_filters: list[MeasureFilterSpec] = Field(default_factory=list)
    threshold_scope: ThresholdScope = "row"
    date: str | None = None
    slot: int | None = None
    order: OrderSpec | None = None
    limit: int | None = Field(default=None, strict=True)
    count_of: str | None = None
    compare_values: list[str] = Field(default_factory=list)
    street_keys: list[tuple[str, str]] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _partition_ranking(self) -> QuerySpec:
        if not self.partition_by:
            return self
        if (self.intent != "ranking" or len(self.metrics) != 1 or not self.order
                or self.order.field != self.metrics[0] or not self.limit or self.limit > 20
                or self.measure_filters or self.count_of or self.street_keys or self.compare_values):
            raise ValueError("分组排名只支持单指标和每组 1 至 20 项。")
        keys = set(self.group_by)
        if (self.partition_by not in (["date"], ["district"]) or len(keys) != len(self.group_by)
                or not keys.issuperset(self.partition_by)
                or keys.difference(self.partition_by) not in ({"district"}, {"grid_id"}, {"district", "street"}, {"street"})
                or ("street" in keys and "district" not in keys)):
            raise ValueError("按日或按区排名需要完整的地区、街镇或网格标识。")
        return self

    @field_validator("metrics")
    @classmethod
    def _validate_metrics(cls, v: list[str]) -> list[str]:
        for m in v:
            if m not in METRIC_REGISTRY:
                raise ValueError(f"Unknown metric in QuerySpec: {m!r}")
        return v

    @field_validator("group_by")
    @classmethod
    def _validate_group_by(cls, v: list[str]) -> list[str]:
        for g in v:
            if g not in ALLOWED_GROUP_BY_FIELDS:
                raise ValueError(f"Unsupported group_by field: {g!r}")
        return v

    @field_validator("date")
    @classmethod
    def _validate_date(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not _DATE_RE.match(cleaned):
            raise ValueError(f"Invalid date format (expected YYYY-MM-DD): {v!r}")
        return cleaned

    @field_validator("slot")
    @classmethod
    def _validate_slot(cls, v: int | None) -> int | None:
        if v is not None and not (1 <= v <= 96):
            raise ValueError(f"Slot out of range (1..96): {v}")
        return v

    @field_validator("limit")
    @classmethod
    def _validate_limit(cls, v: int | None) -> int | None:
        if v is not None:
            if v <= 0:
                raise ValueError(f"LIMIT must be positive: {v}")
            return min(v, 500)
        return None


__all__ = [
    "ALLOWED_FILTER_FIELDS",
    "ALLOWED_GROUP_BY_FIELDS",
    "FilterOp",
    "FilterSpec",
    "IntentType",
    "MeasureFilterSpec",
    "MeasureOp",
    "OrderSpec",
    "QuerySpec",
]
