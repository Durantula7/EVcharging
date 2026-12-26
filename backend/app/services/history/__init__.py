"""P1 offline/historical metrics, map heatmap, and quality service package (Shared Base)."""

from __future__ import annotations


class HistoryService:
    """Service skeleton for P1 overview, structure, supply gap, quality, timeseries, and geo endpoints."""

    def get_overview(self, data_date: str = "2026-09-07") -> dict:
        raise NotImplementedError("HistoryService.get_overview is scheduled for Phase 2 (Shared Base).")
