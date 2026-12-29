"""Controlled sqlglot AST compiler for QuerySpec DSL (Owned by Role C).

Builds `sqlglot.exp.Select` ASTs rendered with `dialect="mysql"`, `identify=True` (backticks),
and `:p1` parameter placeholders, plus literal-inlined `display_sql`.
Both `sql` and `display_sql` are verified by `validate_sql_ast()`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp

from app.agents.guard import validate_sql_ast
from app.agents.semantic.catalog import TABLE_COLUMNS
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS
from app.agents.semantic.dsl import FilterSpec, MeasureFilterSpec, QuerySpec
from app.agents.semantic.metrics import METRIC_REGISTRY, PANEL_MISSING_COUNT, get_metric_sql_expr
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


def compile_queryspec(
    spec: QuerySpec,
    *,
    default_date: str = "2026-09-07",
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

    # Build SELECT projections
    projections: list[exp.Expression] = []
    for g in group_cols:
        projections.append(_col_expr(g, primary, secondary))

    expressions = {m: get_metric_sql_expr(m, primary, aggregated=decision.aggregated) for m in eff_metrics}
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
    explicit_filter_fields = {f.field for f in spec.filters}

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

    for flt in spec.filters:
        where_preds.append(_compile_filter(flt, primary, secondary, next_param))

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
    for mf in spec.measure_filters:
        is_direct_col = mf.metric in primary_cols
        use_where = (
            is_direct_col
            and (not decision.aggregated or spec.count_of == "grid_id" or primary == "dim_grid_pile_profile")
        )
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
        # Apply aggregate thresholds per grid before counting passing groups.
        grid = _col_expr("grid_id", primary, secondary)
        if not group_cols:
            select_ast.set("expressions", [grid])
            grouped = select_ast.group_by(grid).subquery("eligible")
            select_ast = exp.select(exp.alias_(exp.Count(this=exp.Star()), "grid_count")).from_(grouped)
        else:
            grp_exprs = [_col_expr(g, primary, secondary) for g in group_cols]
            select_ast.set("expressions", [*grp_exprs, grid])
            grouped = select_ast.group_by(*grp_exprs, grid).subquery("eligible")
            outer_cols = [exp.column(g, table="eligible") for g in group_cols]
            select_ast = (
                exp.select(*outer_cols, exp.alias_(exp.Count(this=exp.Star()), "grid_count"))
                .from_(grouped)
                .group_by(*outer_cols)
            )

    if locked_order is not None:
        select_ast = select_ast.order_by(locked_order, copy=False)
    elif spec.order is not None:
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
        if group_cols == ["date", "slot"] and order_field == "date":
            select_ast = select_ast.order_by(_col_expr("slot", primary, secondary).asc(), copy=False)

    if spec.limit is not None:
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
