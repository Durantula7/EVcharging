"""Realtime domain response schemas (Owned by Role B, aligned with v1.2 §10.4)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

WindowPhase = Literal["provisional", "final"]
ConnectionState = Literal["running", "stale", "waiting", "review", "completed"]
AlertState = Literal["open", "acknowledged"]


class RealtimeWindow(BaseModel):
    start: str
    end: str
    slot: int
    phase: WindowPhase = "final"


class RealtimeConnection(BaseModel):
    state: ConnectionState
    finalization: Literal["pending", "overdue"] | None = None
    expected_windows: int | None = None
    final_windows: int | None = None
    end_window: str | None = None
    live_state: Literal["waiting", "running", "stale", "completed"] | None = None
    run_id: str | None = None
    last_update: str | None = None
    stale_seconds: float | None = None
    message: str = ""


class RealtimeComparisonItem(BaseModel):
    metric: str
    realtime_value: float | None
    offline_value: float | None
    difference: float | None
    unit: str


class RuleItem(BaseModel):
    rule_id: str
    level: Literal["p0", "p1", "p2"]
    enabled: bool
    threshold: float
    unit: str
    comparison: str = ">"
    description: str
    adjustable: bool
