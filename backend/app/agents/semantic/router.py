"""Coarsest-sufficient serving table router for QuerySpec DSL (Owned by Role C)."""

from __future__ import annotations

from dataclasses import dataclass

from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS
from app.agents.semantic.dsl import QuerySpec
from app.agents.semantic.metrics import DAILY_TRAFFIC_METRICS


@dataclass(frozen=True)
class RouteDecision:
    """Target serving table(s), grain, and aggregation mode selected for a QuerySpec."""

    table: str
    join_table: str | None = None
    join_on: tuple[str, str] | None = None
    grain: str = "city_daily"
    requires_date: bool = True
    aggregated: bool = False


def route_query(spec: QuerySpec) -> RouteDecision:
    """Select the coarsest sufficient table from the 18-table catalog for `spec`."""
    filter_fields = {f.field for f in spec.filters}
    measure_metrics = {mf.metric for mf in spec.measure_filters}
    all_metrics = set(spec.metrics) | measure_metrics
    groups = set(spec.group_by)

    has_date_group = "date" in groups
    has_date_filter = "date" in filter_fields
    is_multi_date_filter = any(
        f.field == "date" and f.op in ("IN", "BETWEEN") for f in spec.filters
    )
    has_slot = (spec.slot is not None) or ("slot" in groups) or ("slot" in filter_fields)
    has_grid = (
        ("grid_id" in groups)
        or ("grid_id" in filter_fields)
        or (spec.count_of == "grid_id")
    )
    has_street = ("street" in groups) or ("street" in filter_fields)
    has_district = (
        ("district" in groups)
        or ("district" in filter_fields)
        or (
            spec.intent == "compare"
            and len(spec.compare_values) >= 2
            and all(v in SHANGHAI_DISTRICTS for v in spec.compare_values)
        )
    )

    # 1. Special analytical tables
    if "gap_score" in all_metrics or "idle_score" in all_metrics:
        if has_district or has_street:
            return RouteDecision(
                table="ads_grid_gap",
                join_table="dim_grid",
                join_on=("grid_id", "grid_id"),
                grain="grid",
                requires_date=not has_date_group and not has_date_filter,
                aggregated=bool(groups - {"grid_id", "date"}),
            )
        return RouteDecision(
            table="ads_grid_gap",
            grain="grid",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=bool(groups - {"grid_id", "date"}),
        )

    if "missing_rate" in all_metrics:
        # ads_quality mixes unrelated audits and outage-only metrics. A general
        # missing-rate query always uses the actual power observation flags.
        if "metric_key" not in filter_fields:
            return RouteDecision(
                table="dws_panel",
                join_table="dim_grid" if (has_district or has_street) else None,
                join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
                grain="grid_slot" if has_grid else "slot",
                requires_date=not has_date_group and not has_date_filter,
                aggregated=True,
            )
        return RouteDecision(
            table="ads_quality",
            grain="quality",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=True,
        )

    if "peak_load_kw" in all_metrics and (has_slot or has_district or has_street or has_grid):
        return RouteDecision(
            table="dws_panel",
            join_table="dim_grid" if (has_district or has_street) else None,
            join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
            grain="grid_slot" if has_grid else "slot",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=True,
        )

    if "group_key" in groups or "group_key" in filter_fields:
        return RouteDecision(
            table="ads_pile_structure",
            grain="pile_type",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=is_multi_date_filter,
        )

    if "pile_type" in groups or "pile_type" in filter_fields:
        if "capacity_kw" in all_metrics or "operator" in groups or "operator" in filter_fields:
            return RouteDecision(
                table="dim_pile_info",
                join_table="dim_grid" if (has_district or has_street) else None,
                join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
                grain="pile_type",
                requires_date=False,
                aggregated=True,
            )
        return RouteDecision(
            table="dim_grid_pile_profile",
            join_table="dim_grid" if (has_district or has_street) else None,
            join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
            grain="pile_type",
            requires_date=False,
            aggregated=True,
        )

    # A daily mean per individual grid is already materialised, including unpiled
    # grids. A regional mean must first sum each simultaneous observed window.
    grid_daily = (
        has_grid and bool(all_metrics) and all_metrics <= DAILY_TRAFFIC_METRICS
        and not has_slot and spec.threshold_scope != "any_slot"
        and (not is_multi_date_filter or has_date_group)
    )
    if grid_daily:
        return RouteDecision(
            table="ads_grid_heatmap",
            join_table="dim_grid" if has_district or has_street else None,
            join_on=("grid_id", "grid_id") if has_district or has_street else None,
            grain="grid", requires_date=not has_date_group and not has_date_filter,
            aggregated=False,
        )

    # 2. 15-minute slot grain -> dws_panel (joined with dim_grid for district/street)
    if (has_slot or spec.threshold_scope == "any_slot"
            or bool(all_metrics & {"charge_load_kw", "veh_count", "charging_veh_count",
                                   "avg_veh_count", "avg_charging_veh_count"})):
        if has_district or has_street:
            return RouteDecision(
                table="dws_panel",
                join_table="dim_grid",
                join_on=("grid_id", "grid_id"),
                grain="slot",
                requires_date=not has_date_group and not has_date_filter,
                aggregated=True,
            )
        return RouteDecision(
            table="dws_panel",
            grain="grid_slot" if has_grid else "slot",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=True,
        )

    # 3. Static asset dimensions (when no date/daily-energy/load-ratio query is asked)
    if "piled_grid_count" in all_metrics and not has_district and not has_street and spec.date is None and not has_date_filter:
        return RouteDecision(
            table="dim_grid_pile_profile",
            grain="grid",
            requires_date=False,
            aggregated=True,
        )

    if (
        all_metrics == {"pile_count"}
        and not has_district
        and not has_street
        and not has_grid
        and spec.date is None
        and not has_date_group
        and not has_date_filter
        and not spec.measure_filters
    ):
        return RouteDecision(
            table="dim_pile_info",
            grain="pile",
            requires_date=False,
            aggregated=True,
        )

    if (
        all_metrics == {"grid_count"}
        and not spec.measure_filters
        and spec.date is None
        and not has_date_group
        and not has_date_filter
    ):
        return RouteDecision(
            table="dim_grid",
            grain="grid",
            requires_date=False,
            aggregated=True,
        )

    if "operator" in groups or "operator" in filter_fields or "status" in groups or "status" in filter_fields:
        return RouteDecision(
            table="dim_pile_info",
            join_table="dim_grid" if (has_district or has_street) else None,
            join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
            grain="pile",
            requires_date=False,
            aggregated=True,
        )

    # 4. Grid daily grain -> ads_grid_heatmap
    if has_grid or "piled_grid_count" in all_metrics or "grid_count" in all_metrics:
        return RouteDecision(
            table="ads_grid_heatmap",
            join_table="dim_grid" if (has_district or has_street) else None,
            join_on=("grid_id", "grid_id") if (has_district or has_street) else None,
            grain="grid",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=bool(spec.partition_by) or spec.count_of == "grid_id" or is_multi_date_filter
                       or bool(groups - {"grid_id", "date"}),
        )

    # 5. Street daily grain -> ads_street_daily
    if has_street:
        return RouteDecision(
            table="ads_street_daily",
            grain="street",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=bool(spec.partition_by) or (is_multi_date_filter and not has_date_group),
        )

    # 6. District daily grain -> ads_district_supply
    if has_district:
        return RouteDecision(
            table="ads_district_supply",
            grain="district",
            requires_date=not has_date_group and not has_date_filter,
            aggregated=bool(spec.partition_by) or (is_multi_date_filter and not has_date_group),
        )

    # 7. City daily grain -> ads_kpi
    return RouteDecision(
        table="ads_kpi",
        grain="date" if has_date_group else "city_daily",
        requires_date=not has_date_group and not has_date_filter,
        aggregated=is_multi_date_filter and not has_date_group,
    )


__all__ = [
    "RouteDecision",
    "route_query",
]
