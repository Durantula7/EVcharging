"""Automatic chart selector, hallucination-free conclusion builder, and P1 link generator (Role C)."""

from __future__ import annotations

from typing import Any, Literal

ChartType = Literal["single", "bar_horizontal", "line", "table"]


def select_chart_type(rows: list[dict[str, Any]]) -> ChartType:
    """Select chart type deterministically from result table shape."""
    if not rows:
        return "table"
    cols = list(rows[0].keys())
    if len(rows) == 1 and len(cols) <= 2:
        return "single"
    if any(c in ("slot", "p96", "data_date") for c in cols):
        return "line"
    if len(cols) == 2 and len(rows) <= 15:
        return "bar_horizontal"
    return "table"


def build_dashboard_link(
    *,
    focus: str | None = None,
    street: str | None = None,
    slot: int | None = None,
    grid: str | None = None,
) -> dict[str, Any]:
    """Build P2 -> P1 URL linkage payload (`/?focus=&street=&slot=&grid=`)."""
    link: dict[str, Any] = {}
    if focus:
        link["focus"] = focus
    if street:
        link["street"] = street
    if slot is not None:
        link["slot"] = slot
    if grid:
        link["grid"] = grid
    return link
