"""Controlled sqlglot AST compiler for QuerySpec DSL (Owned by Role C).

Builds `sqlglot.exp.Select` ASTs rendered with `dialect="mysql"`, `identify=True` (backticks),
and `:p1` parameter placeholders, plus literal-inlined `display_sql`.
Both `sql` and `display_sql` are verified by `validate_sql_ast()`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import sqlglot
from sqlglot import exp

from app.agents.guard import validate_sql_ast
from app.agents.semantic.catalog import TABLE_COLUMNS
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS
from app.agents.semantic.dsl import FilterSpec, MeasureFilterSpec, QuerySpec
from app.agents.semantic.metrics import (
    METRIC_REGISTRY, SNAPSHOT_METRICS, TIME_ADDITIVE, TRAFFIC_METRICS, PANEL_MISSING_COUNT,
    get_metric_sql_expr, panel_observation,
)
from app.agents.semantic.router import RouteDecision, route_query


@dataclass(frozen=True)
class CompiledQuery:
    """Parameterized MySQL query + reproducible literal-inlined display SQL + provenance."""

    sql: str
    params: dict[str, Any]
    display_sql: str
    tables: list[str]
    grain: str
    unit: str
    formula: str
    window_summary: bool = False


def _owning_table(col_name: str, primary: str, secondary: str | None) -> str | None:
    if secondary is None:
        return None
    if col_name in TABLE_COLUMNS.get(primary, frozenset()):
        return primary
    if col_name in TABLE_COLUMNS.get(secondary, frozenset()):
        return secondary
    return primary


def _col_expr(col_name: str, primary: str, secondary: str | None) -> exp.Column:
    owner = _owning_table(col_name, primary, secondary)
    return exp.column(col_name, table=owner)


def _qualify_expression(node: exp.Expression, primary: str, secondary: str | None) -> exp.Expression:
    if secondary is None:
        return node
    cloned = node.copy()
    for col in cloned.find_all(exp.Column):
        if not col.table and col.name:
            owner = _owning_table(col.name, primary, secondary)
            if owner:
                col.set("table", exp.to_identifier(owner))
    return cloned


def _build_comparison(left: exp.Expression, op: str, right: exp.Expression) -> exp.Expression:
    if op == "=":
        return exp.EQ(this=left, expression=right)
    if op == "!=":
        return exp.NEQ(this=left, expression=right)
    if op == ">":
        return exp.GT(this=left, expression=right)
    if op == ">=":
        return exp.GTE(this=left, expression=right)
    if op == "<":
        return exp.LT(this=left, expression=right)
    if op == "<=":
        return exp.LTE(this=left, expression=right)
    raise ValueError(f"Unsupported comparison operator: {op!r}")


def _to_literal_expr(val: Any) -> exp.Expression:
    if isinstance(val, bool):
        return exp.Boolean(this=val)
    if isinstance(val, (int, float)):
        return exp.Literal.number(val)
    return exp.Literal.string(str(val))


def _inline_placeholders(select_ast: exp.Select, params: dict[str, Any]) -> exp.Select:
    cloned = select_ast.copy()
    for node in list(cloned.find_all(exp.Placeholder)):
        pname = node.name or (str(node.this) if node.this is not None else "")
        if pname in params:
            node.replace(_to_literal_expr(params[pname]))
    return cloned


def _required_days(filters: list[FilterSpec]) -> int:
    for f in filters:
        if f.field != "date":
            continue
        if f.op == "BETWEEN":
            start, end = map(date.fromisoformat, f.value)
            return (end - start).days + 1
        if f.op == "IN":
            return len(set(f.value))
        if f.op != "=":
            raise ValueError("每天达标必须指定有界日期区间。")
    return 1


def _count_eligible_grids(
    query: exp.Select, groups: list[exp.Column], scope: str, spec: QuerySpec, bind: Any,
) -> exp.Select:
    """Test all measures together at their agreed grain, then count distinct grids."""
    query.set("expressions", groups)
    query.set("group", exp.Group(expressions=[g.copy() for g in groups]))
    keys = [exp.column(g.name, table="eligible") for g in groups if g.name not in ("grid_id", "date", "slot")]
    if scope == "all_days":
        # Only days with data AND a matching threshold are present. A missing
        # day therefore cannot be interpreted as a successful comparison.
        by_grid = [exp.column(g.name, table="passed") for g in groups if g.name != "date"]
        query = (exp.select(*by_grid).from_(query.subquery("passed")).group_by(*by_grid)
                 .having(exp.Count(this=exp.Distinct(expressions=[exp.column("date", table="passed")]))
                         .eq(bind(_required_days(spec.filters)))))
    count = exp.Count(this=exp.Distinct(expressions=[exp.column("grid_id", table="eligible")]))
    outer = exp.select(*keys, exp.alias_(count, "grid_count")).from_(query.subquery("eligible"))
    return outer.group_by(*keys) if keys else outer


def _reduce_windows(
    query: exp.Select, metric: str, groups: list[str], by: list[exp.Column], *, ranked: bool, window_summary: bool = False,
) -> exp.Select:
    """The inner row is a region's date/slot total, never an individual grid."""
    dimensions = list(dict.fromkeys([*groups, "date", "slot"]))
    value = query.expressions[len(groups)].copy()
    counts = query.expressions[len(groups) + 1:]
    query.set("expressions", [*by, value, *counts])
    query.set("group", exp.Group(expressions=[c.copy() for c in by]))
    count_sums = [exp.alias_(exp.Sum(this=exp.column(c.alias, table="w")), c.alias) for c in counts]
    if window_summary:
        # One canonical statement for all requested reductions. Only the two winning
        # windows cross the row limit. Both directions break ties chronologically.
        query.set("expressions", [*by, exp.alias_(value.unalias().copy(), "reading"), *counts])
        total = "SUM(w.reading) OVER()" if metric in TIME_ADDITIVE else "NULL"
        ranked_query = sqlglot.parse_one(f"""
            SELECT w.date, w.slot, w.reading, {total} AS _total,
                   COUNT(*) OVER() AS _observed_windows,
                   COUNT(*) OVER(PARTITION BY w.reading) AS _ties,
                   ROW_NUMBER() OVER(ORDER BY w.reading DESC, w.date, w.slot) AS _hi,
                   ROW_NUMBER() OVER(ORDER BY w.reading ASC, w.date, w.slot) AS _lo
            WHERE w.reading IS NOT NULL
        """, read="mysql").from_(query.subquery("w"))
        # Count cells over all windows, including those not returned as extrema.
        for c in count_sums:
            ranked_query = ranked_query.select(exp.alias_(exp.Window(this=c.this), c.alias), copy=False)
        return (exp.select("z.date", "z.slot", "z.reading", "z._total", "z._observed_windows",
                           "z._ties", "z._hi", "z._lo", *(exp.column(c.alias, table="z") for c in counts))
                .from_(ranked_query.subquery("z"))
                .where("z._hi = 1 OR z._lo = 1").limit(2))
    col = exp.column(metric, table="w")
    if ranked or (metric == "peak_load_kw" and not groups):
        fields = groups if ranked else dimensions
        outer = exp.select(
            *[exp.column(g, table="w") for g in fields], col,
            *(exp.column(c.alias, table="w") for c in counts),
            exp.alias_(exp.Window(this=exp.Count(this=exp.Star()), partition_by=[col.copy()]), "_ties"),
            exp.alias_(exp.Window(this=exp.Count(this=exp.Star())), "_observed_windows"),
        ).from_(query.subquery("w")).where(col.is_(exp.Null()).not_())
        if not ranked:
            outer = outer.order_by(col.desc(), exp.column("date").asc(), exp.column("slot").asc()).limit(1)
        return outer
    op = exp.Max if metric == "peak_load_kw" else exp.Avg if metric.startswith("avg_") else exp.Sum
    keys = [exp.column(g, table="w") for g in groups]
    outer = exp.select(*keys, exp.alias_(op(this=col), metric), *count_sums,
                       exp.alias_(exp.Count(this=col.copy()), "_observed_windows")).from_(query.subquery("w"))
    return outer.group_by(*keys) if keys else outer


def _partition_ranking(query: exp.Select, spec: QuerySpec) -> exp.Select:
    """Rank completed entity aggregates, retaining every partition's first N rows."""
    partition = spec.partition_by[0]
    if partition == "date":
        if not spec.date and not any(f.field == "date" for f in spec.filters):
            raise ValueError("逐日排名需要明确日期范围。")
        size = _required_days(spec.filters)
    else:
        size = len(SHANGHAI_DISTRICTS)
    if size < 1 or size * spec.limit > 500:
        raise ValueError("预计分组排名结果不在 1 至 500 行范围内，请缩小范围。")

    def order_keys(key: str, table: str):
        column = exp.column(key, table=table)
        # MySQL collations can order Chinese names differently from Hive. SQLite
        # treats BINARY as numeric, so retain the raw text as the final tie-break.
        if key in ("district", "street"):
            return [exp.cast(column.copy(), "binary").asc(), column.asc()]
        return [column.asc()]

    metric = exp.column(spec.metrics[0], table="a")
    order = metric.desc() if spec.order.direction == "DESC" else metric.asc()
    entities = set(spec.group_by) - {partition}
    ties = [term for k in ("district", "street", "grid_id") if k in entities for term in order_keys(k, "a")]
    rank = exp.Window(this=exp.RowNumber(), partition_by=[exp.column(partition, table="a")],
                      order=exp.Order(expressions=[order, *ties]))
    fields = query.named_selects
    ranked = (exp.select(*(exp.column(k, table="a") for k in fields), exp.alias_(rank, "group_rank"))
              .from_(query.subquery("a")).where(metric.is_(exp.Null()).not_()))
    position = exp.column("group_rank", table="r")
    return (exp.select(*(exp.column(k, table="r") for k in fields), position)
            .from_(ranked.subquery("r")).where(position <= spec.limit)
            .order_by(*order_keys(partition, "r"), position.asc()))


def compile_queryspec(
    spec: QuerySpec,
    *,
    default_date: str = "2026-09-07",
    window_summary: bool = False,
) -> CompiledQuery:
    """Compile a validated `QuerySpec` into parameterized MySQL SQL + `display_sql`."""
    decision: RouteDecision = route_query(spec)
    primary = decision.table
    secondary = decision.join_table
    primary_cols = TABLE_COLUMNS[primary]

    params: dict[str, Any] = {}
    p_idx = 0

    def next_param(val: Any) -> exp.Placeholder:
        nonlocal p_idx
        p_idx += 1
        key = f"p{p_idx}"
        params[key] = val
        return exp.Placeholder(this=key)

    # Determine effective metrics
    eff_metrics = list(spec.metrics)
    if not eff_metrics:
        if spec.count_of == "grid_id":
            eff_metrics = ["grid_count"]
        elif spec.count_of == "pile_id":
            eff_metrics = ["pile_count"]
        elif spec.measure_filters:
            eff_metrics = [spec.measure_filters[0].metric]
        else:
            raise ValueError("QuerySpec must specify at least one metric or count_of target")

    # Determine group-by columns to project (exclude count_of target column like grid_id)
    group_cols: list[str] = [g for g in spec.group_by if g != spec.count_of]
    if spec.intent == "compare" and len(spec.compare_values) >= 2:
        if all(v in SHANGHAI_DISTRICTS for v in spec.compare_values):
            cmp_col = "district"
        elif group_cols:
            cmp_col = group_cols[0]
        else:
            cmp_col = "district"
        if cmp_col not in group_cols:
            group_cols.insert(0, cmp_col)
    else:
        cmp_col = None

    # A fixed place at a fixed instant is one observation with identifying
    # dimensions. Project the actual keys without turning an unscoped KPI
    # into a time series or registering extra requested grouping dimensions.
    fixed = {f.field for f in spec.filters if f.op == "="}
    if primary == "dws_panel" and spec.date and spec.slot and not spec.count_of and not spec.measure_filters:
        places = [g for g in ("district", "street", "grid_id") if g in fixed]
        if fixed & {"street", "district"} and set(group_cols) <= set(places) and spec.intent in ("aggregate", "time"):
            group_cols = ["date", "slot", *places]

    # Assets are snapshots. A range selects the closing date, not the maximum
    # value seen over the period (which would ignore retirements).
    snapshot = set(eff_metrics) <= SNAPSHOT_METRICS and "date" not in group_cols
    filters = list(spec.filters)
    if snapshot:
        filters = [FilterSpec(field="date", value=max(f.value))
                   if f.field == "date" and f.op in ("IN", "BETWEEN") else f for f in filters]
        if "date" not in primary_cols:
            filters = [f for f in filters if f.field != "date"]

    # A region-wide mean vehicle count and peak both require simultaneous
    # spatial aggregation before temporal reduction. Keep the slots in SQL.
    metric = eff_metrics[0]
    ranked_windows = spec.intent == "ranking" and group_cols in (["slot"], ["date", "slot"])
    reduce_windows = (
        primary == "dws_panel" and len(eff_metrics) == 1 and not spec.measure_filters
        and (ranked_windows or (
            "slot" not in group_cols and spec.slot is None and
            (metric in {"peak_load_kw", "avg_veh_count", "avg_charging_veh_count", "avg_charge_load_kw"}
             or (not group_cols and metric in {"veh_count", "charging_veh_count"}))
        ))
    )

    # Build SELECT projections
    projections: list[exp.Expression] = []
    for g in group_cols:
        projections.append(_col_expr(g, primary, secondary))

    expressions = {m: get_metric_sql_expr(m, primary, aggregated=decision.aggregated) for m in eff_metrics}
    if primary == "dws_panel" and len(eff_metrics) == 1 and not spec.measure_filters:
        raw_metric = metric.removeprefix("avg_")
        if metric.startswith("avg_"):
            expressions[metric] = f"SUM({panel_observation(raw_metric)})"
        point_load = (metric == "charge_load_kw" and spec.date and spec.slot
                      and spec.intent in ("aggregate", "time") and "grid_id" not in fixed
                      and set(group_cols) <= fixed | {"date", "slot"})
        if point_load:
            expressions[metric] = f"SUM({panel_observation(metric)})"
        if raw_metric in TRAFFIC_METRICS or point_load:
            expressions["_observed_grid_slots"] = f"COUNT({panel_observation(raw_metric)})"
            expressions["_total_grid_slots"] = "COUNT(*)"
    if metric == "avg_charge_load_kw" and decision.aggregated and primary.startswith("ads_"):
        valid = "valid_slots > 0" if primary == "ads_grid_heatmap" else "energy_kwh IS NOT NULL"
        expressions["_observed_days"] = f"COUNT(DISTINCT CASE WHEN {valid} THEN date END)"
    if (primary == "dws_panel" and spec.intent == "time" and eff_metrics == ["charge_load_kw"]
            and group_cols in (["slot"], ["date", "slot"])
            and any(f.field in ("slot", "date") and f.op == "BETWEEN" for f in spec.filters)):
        # Bounded diagnostic curves need observed load and coverage at exactly
        # the same time and location. Keep load first and as the sole metric.
        expressions.update(charge_load_kw="SUM(CASE WHEN missing_power = 0 THEN charge_load_kw END)",
                           grid_count="COUNT(*)", missing_count=PANEL_MISSING_COUNT)
    for m, raw_expr in expressions.items():
        parsed_expr = sqlglot.parse_one(raw_expr, read="mysql")
        qualified_expr = _qualify_expression(parsed_expr, primary, secondary)
        if isinstance(qualified_expr, exp.Column) and qualified_expr.name == m:
            projections.append(qualified_expr)
        else:
            projections.append(exp.alias_(qualified_expr, m, quoted=True))

    select_ast = exp.select(*projections).from_(exp.to_table(primary))
    tables = [primary]

    if secondary and decision.join_on:
        left_col, right_col = decision.join_on
        on_cond = exp.EQ(
            this=exp.column(left_col, table=primary),
            expression=exp.column(right_col, table=secondary),
        )
        select_ast = select_ast.join(exp.to_table(secondary), on=on_cond)
        tables.append(secondary)

    # Build WHERE predicates
    where_preds: list[exp.Expression] = []
    explicit_filter_fields = {f.field for f in filters}

    if "date" not in explicit_filter_fields and "date" in primary_cols:
        effective_date = spec.date or (default_date if decision.requires_date else None)
        if effective_date is not None:
            where_preds.append(
                exp.EQ(this=_col_expr("date", primary, secondary), expression=next_param(effective_date))
            )

    if (
        spec.slot is not None
        and "slot" not in explicit_filter_fields
        and "slot" in primary_cols
    ):
        where_preds.append(
            exp.EQ(this=_col_expr("slot", primary, secondary), expression=next_param(int(spec.slot)))
        )

    for flt in filters:
        where_preds.append(_compile_filter(flt, primary, secondary, next_param))
    if primary == "ads_grid_heatmap" and metric.removeprefix("avg_") in TRAFFIC_METRICS and spec.intent == "ranking":
        where_preds.append(_col_expr(metric, primary, secondary).is_(exp.Null()).not_())

    locked_order = None
    if spec.street_keys:
        # A street name alone is not unique across districts.
        keys = [exp.and_(
            _col_expr("district", primary, secondary).eq(next_param(district)),
            _col_expr("street", primary, secondary).eq(next_param(street)),
        ) for district, street in spec.street_keys]
        where_preds.append(exp.or_(*keys))
        locked_order = exp.Case()
        for index, condition in enumerate(keys):
            locked_order = locked_order.when(condition.copy(), exp.Literal.number(index), copy=False)

    if cmp_col and spec.compare_values and cmp_col not in explicit_filter_fields:
        placeholders = [next_param(val) for val in spec.compare_values]
        where_preds.append(_col_expr(cmp_col, primary, secondary).isin(*placeholders))

    # Measure filters: WHERE when filtering rows before COUNT/direct column, HAVING when post-aggregation
    having_preds: list[exp.Expression] = []
    scope = spec.threshold_scope
    if (spec.count_of == "grid_id" and scope == "row" and primary == "dws_panel"
            and spec.slot is None and any(f.metric in TIME_ADDITIVE
                                          for f in spec.measure_filters)):
        scope = "any_day"
    for mf in spec.measure_filters:
        is_direct_col = mf.metric in primary_cols
        use_where = (
            is_direct_col
            and (scope in ("row", "any_slot") or (scope == "any_day" and primary == "ads_grid_heatmap"))
            and (not decision.aggregated or spec.count_of == "grid_id" or primary == "dim_grid_pile_profile")
        )
        if primary == "ads_grid_heatmap" and mf.metric in {"energy_kwh", "avg_charge_load_kw", "load_ratio"}:
            where_preds.append(_col_expr("valid_slots", primary, secondary) > 0)
        if use_where:
            where_preds.append(
                _compile_measure_expr(
                    _col_expr(mf.metric, primary, secondary),
                    mf,
                    next_param,
                )
            )
        else:
            raw_mf_expr = get_metric_sql_expr(mf.metric, primary, aggregated=decision.aggregated)
            parsed_mf = _qualify_expression(sqlglot.parse_one(raw_mf_expr, read="mysql"), primary, secondary)
            having_preds.append(_compile_measure_expr(parsed_mf, mf, next_param))

    for pred in where_preds:
        select_ast = select_ast.where(pred, copy=False)

    if decision.aggregated and group_cols:
        select_ast = select_ast.group_by(
            *[_col_expr(g, primary, secondary) for g in group_cols],
            copy=False,
        )

    for hpred in having_preds:
        select_ast = select_ast.having(hpred, copy=False)

    if spec.count_of == "grid_id" and having_preds:
        keys = [*group_cols, "grid_id"]
        if scope in ("any_day", "all_days", "any_slot"):
            keys.append("date")
        if scope == "any_slot":
            keys.append("slot")
        select_ast = _count_eligible_grids(
            select_ast, [_col_expr(g, primary, secondary) for g in dict.fromkeys(keys)], scope, spec, next_param,
        )
    window_summary = bool(
        window_summary and reduce_windows and locked_order is None and spec.slot is None
        and metric in {"veh_count", "charging_veh_count", "charge_load_kw"}
        and ((ranked_windows and spec.limit == 1 and spec.order and spec.order.field == metric)
             or (spec.intent == "aggregate" and not group_cols and metric in TIME_ADDITIVE))
    )
    if reduce_windows:
        keys = ["date", "slot"] if window_summary else dict.fromkeys([*group_cols, "date", "slot"])
        select_ast = _reduce_windows(
            select_ast, metric, group_cols, [_col_expr(g, primary, secondary) for g in keys], ranked=ranked_windows,
            window_summary=window_summary,
        )

    if spec.partition_by:
        select_ast = _partition_ranking(select_ast, spec)
    elif locked_order is not None:
        select_ast = select_ast.order_by(locked_order, copy=False)
    elif spec.order is not None and not window_summary:
        order_field = spec.order.field
        if order_field in eff_metrics:
            order_target: exp.Expression = exp.column(order_field)
        else:
            order_target = _col_expr(order_field, primary, secondary)
        is_desc = spec.order.direction.upper() == "DESC"
        ordered_node = exp.Ordered(
            this=order_target,
            desc=is_desc,
            nulls_first=not is_desc,
        )
        select_ast = select_ast.order_by(ordered_node, copy=False)
        if ranked_windows:
            for g in group_cols:
                select_ast = select_ast.order_by(exp.column(g).asc(), copy=False)
        if group_cols == ["date", "slot"] and order_field == "date":
            select_ast = select_ast.order_by(_col_expr("slot", primary, secondary).asc(), copy=False)

    if spec.limit is not None and not spec.partition_by and not window_summary:
        select_ast = select_ast.limit(int(spec.limit), copy=False)

    sql = select_ast.sql(dialect="mysql", identify=True)
    display_ast = _inline_placeholders(select_ast, params)
    display_sql = display_ast.sql(dialect="mysql", identify=True)

    # Mandatory AST guardrail validation on BOTH parameterized sql and display_sql
    guard_param = validate_sql_ast(sql)
    if not guard_param.allowed:
        raise ValueError(f"Compiled parameterized SQL failed AST guard: {guard_param.reason} | {sql}")
    guard_disp = validate_sql_ast(display_sql)
    if not guard_disp.allowed:
        raise ValueError(f"Compiled display SQL failed AST guard: {guard_disp.reason} | {display_sql}")

    lead_metric = METRIC_REGISTRY[eff_metrics[0]]
    return CompiledQuery(
        sql=sql,
        params=params,
        display_sql=display_sql,
        tables=tables,
        grain=decision.grain,
        unit=lead_metric.unit,
        formula=lead_metric.formula,
        window_summary=window_summary,
    )


def _compile_filter(
    flt: FilterSpec,
    primary: str,
    secondary: str | None,
    next_param: Any,
) -> exp.Expression:
    col = _col_expr(flt.field, primary, secondary)
    if flt.op == "IN":
        placeholders = [next_param(v) for v in flt.value]
        return col.isin(*placeholders)
    if flt.op == "BETWEEN":
        low, high = flt.value
        return exp.Between(this=col, low=next_param(low), high=next_param(high))
    return _build_comparison(col, flt.op, next_param(flt.value))


def _compile_measure_expr(
    left_expr: exp.Expression,
    mf: MeasureFilterSpec,
    next_param: Any,
) -> exp.Expression:
    if mf.op == "BETWEEN":
        low, high = mf.value
        return exp.Between(this=left_expr, low=next_param(low), high=next_param(high))
    return _build_comparison(left_expr, mf.op, next_param(mf.value))


__all__ = [
    "CompiledQuery",
    "compile_queryspec",
]
