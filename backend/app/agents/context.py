"""18-table whitelist metadata & lightweight schema retrieval context (Owned by Role C)."""

from __future__ import annotations

from dataclasses import dataclass

from app.agents.lexicon import extract_slots
from app.agents.semantic.catalog import TABLE_CATALOG, TableCatalogEntry
from app.agents.semantic.metrics import METRIC_REGISTRY


@dataclass(frozen=True)
class TableMeta:
    name: str
    chinese_label: str
    key_columns: tuple[str, ...]
    metric_notes: str


def _to_table_meta(entry: TableCatalogEntry) -> TableMeta:
    return TableMeta(
        name=entry.name,
        chinese_label=entry.chinese_label,
        key_columns=entry.key_columns,
        metric_notes=entry.metric_notes,
    )


def retrieve_relevant_tables(question: str, top_k: int = 5) -> list[TableMeta]:
    """Retrieve the 4-6 most relevant whitelisted table schemas with metric caveats (Role C)."""
    eff_k = max(1, min(len(TABLE_CATALOG), int(top_k)))
    q = (question or "").strip()
    q_lower = q.lower()
    slots = extract_slots(q)

    metric_tables: set[str] = set()
    if slots.metric and slots.metric in METRIC_REGISTRY:
        metric_tables = set(METRIC_REGISTRY[slots.metric].table_exprs.keys())

    scored: list[tuple[float, int, TableCatalogEntry]] = []
    for idx, entry in enumerate(TABLE_CATALOG.values()):
        score = 0.0

        # 1. Keyword and name matches
        if entry.name in q_lower:
            score += 6.0
        for kw in entry.keywords:
            if kw.lower() in q_lower:
                score += 2.0 + 0.1 * len(kw)
        for col in entry.columns:
            if len(col) >= 4 and col.lower() in q_lower:
                score += 2.5

        # 2. Metric registry affinity
        if entry.name in metric_tables:
            score += 4.0

        # 3. Spatial & temporal slot affinity
        if slots.slot is not None or slots.slot_window is not None or slots.time_explicit:
            if entry.name == "dws_panel":
                score += 4.5
            elif entry.name == "dim_grid":
                score += 1.5
            elif entry.name == "ads_kpi":
                score += 1.0

        if slots.grid_id:
            if entry.name in ("ads_grid_heatmap", "dws_panel", "dim_grid"):
                score += 3.5
            elif entry.name in ("rt_grid_15min", "ads_forecast", "ads_grid_gap"):
                score += 2.0

        if slots.street:
            if entry.name == "ads_street_daily":
                score += 4.0
            elif entry.name in ("dim_grid", "dws_panel"):
                score += 2.0

        if slots.district:
            if entry.name == "ads_district_supply":
                score += 3.5
            elif entry.name in ("dim_grid", "ads_street_daily"):
                score += 1.5

        # 4. Domain cues (realtime / forecast / gap / quality / structure)
        if any(k in q for k in ("实时", "最新", "告警", "断流", "阈值")):
            if entry.name in ("rt_grid_15min", "rt_alert", "rt_rule_config"):
                score += 4.0
        if any(k in q for k in ("预测", "未来", "过载", "排队", "误差", "wape", "mae", "rmse")):
            if entry.name in ("ads_forecast", "ads_forecast_series", "ads_forecast_metrics"):
                score += 4.0
        if any(k in q for k in ("缺口", "扩容", "选址", "闲置")):
            if entry.name in ("ads_grid_gap", "dim_grid", "ads_grid_heatmap"):
                score += 4.0
        if any(k in q for k in ("缺测", "质量", "审计", "分母", "分子")):
            if entry.name in ("ads_quality", "dws_panel"):
                score += 4.0
        if any(k in q for k in ("桩型", "直流", "交流", "v2g", "结构")):
            if entry.name in ("ads_pile_structure", "dim_grid_pile_profile", "dim_pile_info"):
                score += 4.0

        # Small baseline preference for core daily summary tables when question is generic
        if entry.name in ("ads_kpi", "ads_district_supply", "dws_panel", "dim_grid"):
            score += 0.2

        scored.append((score, -idx, entry))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [_to_table_meta(entry) for _, _, entry in scored[:eff_k]]


__all__ = [
    "TableMeta",
    "retrieve_relevant_tables",
]
