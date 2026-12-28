"""Turn guarded model SQL into bound parameters and reject dropped user filters."""
from __future__ import annotations

import math

import sqlglot
from sqlglot import exp

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN

_OPERATORS = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.EQ: "=", exp.NEQ: "!="}
_COLUMNS = {
    "capacity_kw": {"rated_power_kw", "total_power_kw", "capacity_kw"},
    "charge_load_kw": {"charge_load_kw", "station_load_kw", "pv_gen_kw", "rated_power_kw", "total_power_kw", "charge_load", "predicted_kw"},
    "avg_charge_load_kw": {"charge_load_kw", "avg_charge_load_kw", "rated_power_kw", "total_power_kw", "energy_kwh"},
    "energy_kwh": {"energy_kwh", "charge_load_kw"},
    "load_ratio": {"load_ratio", "capacity_kw", "energy_kwh", "charge_load_kw", "avg_charge_load_kw"},
    "pile_count": {"pile_id", "pile_count"},
}
_DATE_GROUP_CUES = ("哪天", "哪一天", "每天", "每日", "各天", "分日", "按天", "按日", "按日期", "多天", "连续", "历史", "趋势")


def _fields(expr):
    return {col.name.lower() for col in expr.find_all(exp.Column)}


def _is_date_grouped_query(tree: exp.Select, question: str) -> bool:
    """Return True when the query intentionally compares or groups across dates."""
    group = tree.args.get("group")
    if group and ({"date", "data_date"} & _fields(group)):
        return True
    projected = set().union(*(_fields(item) for item in tree.expressions))
    if {"date", "data_date"} & projected:
        if any(cue in question for cue in _DATE_GROUP_CUES):
            return True
        if not question:
            order = tree.args.get("order")
            if order is not None:
                return True
    return False


def _collect_projected_with_sources(tree: exp.Select) -> set[str]:
    projected = set().union(*(_fields(item) for item in tree.expressions))
    # Include columns computed in a single wrapping CTE or sole FROM subquery so aliases pass cleanly.
    with_clause = tree.args.get("with")
    if with_clause is not None and len(with_clause.expressions) == 1:
        cte = with_clause.expressions[0]
        if isinstance(cte, exp.CTE) and isinstance(cte.this, exp.Select):
            projected |= set().union(*(_fields(item) for item in cte.this.expressions))
    source = tree.args.get("from_") or tree.args.get("from")
    if source and isinstance(source.this, exp.Subquery) and isinstance(source.this.this, exp.Select):
        projected |= set().union(*(_fields(item) for item in source.this.this.expressions))
    return projected


def _validate_intent(tree, terms, slots, question):
    # Restrict the projection and numeric condition as well as the table allowlist.
    metric = slots.get("metric")
    projected = _collect_projected_with_sources(tree)
    if metric in _COLUMNS and not projected & _COLUMNS[metric]:
        if not (metric == "pile_count" and tree.find(exp.Count)):
            raise ValueError("模型查询未返回指定指标所需的列")
    for name, column in (("建成年份", "build_year"), ("建设年份", "build_year"), ("运营商", "operator"),
                         ("v2g", "v2g_capable")):
        if name in question.lower() and column not in _fields(tree):
            raise ValueError(f"模型查询未包含{name}条件或分组")
    if slots.get("threshold") is not None:
        relevant = _COLUMNS.get(metric, {metric}) if metric else set()
        if not any(_OPERATORS.get(type(term)) == slots.get("op") and
                   isinstance(term.expression, exp.Literal) and term.expression.is_number and
                   math.isclose(float(term.expression.this), slots["threshold"]) and
                   (not relevant or relevant & _fields(term.this)) for term in terms):
            raise ValueError("模型查询遗漏或修改了已确认的阈值条件")


def _iter_scope_blocks(tree: exp.Select):
    """Yield outer Select and safe single-source CTE / sole derived-table Select blocks."""
    with_clause = tree.args.get("with")
    cte_map: dict[str, exp.Select] = {}
    if with_clause is not None:
        for cte in with_clause.expressions:
            if isinstance(cte, exp.CTE) and isinstance(cte.this, exp.Select) and cte.alias_or_name:
                cte_map[cte.alias_or_name.lower()] = cte.this

    seen: set[int] = set()
    block: exp.Select | None = tree
    while isinstance(block, exp.Select) and id(block) not in seen:
        seen.add(id(block))
        yield block
        source = block.args.get("from_") or block.args.get("from")
        if not source or block.args.get("joins"):
            break
        if isinstance(source.this, exp.Subquery) and isinstance(source.this.this, exp.Select):
            block = source.this.this
        elif isinstance(source.this, exp.Table) and not source.this.db and source.this.name.lower() in cte_map:
            block = cte_map[source.this.name.lower()]
        else:
            break


def bind_generated_sql(sql, slots, question=""):
    tree = sqlglot.parse_one(sql, read="mysql")
    if tree.find(exp.Placeholder):
        raise ValueError("模型语句含未提供值的占位符")
    params = {}
    filters: dict[str, object] = {}
    date_ranges: list[tuple[str, str]] = []
    date_in_sets: list[set[str]] = []
    terms = []
    protected = {"district", "street", "grid_id", "slot", "date", "data_date"}
    compare_districts = list(slots.get("compare_districts") or [])
    single_district = slots.get("district") if not compare_districts else None

    # A sole derived table or single-source CTE may carry scope (e.g. max of per-slot totals).
    # A predicate inside an unrelated subquery or a disjunction cannot prove scope.
    for block in _iter_scope_blocks(tree):
        for key in ("where", "having"):
            clause = block.args.get(key)
            if not clause:
                continue
            condition = clause.this.unnest()
            for term in condition.flatten() if isinstance(condition, exp.And) else [condition]:
                term = term.unnest()
                terms.append(term)
                if not protected & _fields(term):
                    continue
                if isinstance(term, exp.EQ) and isinstance(term.this, exp.Column) and isinstance(term.expression, exp.Literal):
                    name, value = term.this.name.lower(), term.expression.to_py()
                    if name in filters and value != filters[name]:
                        raise ValueError("模型查询包含相互矛盾的范围条件")
                    filters[name] = value
                elif isinstance(term, exp.In) and isinstance(term.this, exp.Column) and (
                        term.expressions and all(isinstance(item, exp.Literal) for item in term.expressions)):
                    col_name = term.this.name.lower()
                    vals = {item.to_py() for item in term.expressions}
                    if col_name == "district":
                        if compare_districts and vals == set(compare_districts) and "district" not in filters:
                            filters["district"] = slots.get("district")
                        elif single_district and vals == {single_district} and "district" not in filters:
                            filters["district"] = single_district
                        else:
                            raise ValueError("模型查询引入了未授权的地区集合")
                    elif col_name in ("date", "data_date"):
                        str_vals = {str(v) for v in vals}
                        if any(not (VALID_DATE_MIN <= v <= VALID_DATE_MAX) for v in str_vals):
                            raise ValueError("模型查询日期超出系统覆盖范围")
                        date_in_sets.append(str_vals)
                    else:
                        raise ValueError("模型查询范围必须使用可核对的显式条件")
                elif (isinstance(term, exp.Between) and isinstance(term.this, exp.Column)
                      and term.this.name.lower() in ("date", "data_date")
                      and isinstance(term.args.get("low"), exp.Literal)
                      and isinstance(term.args.get("high"), exp.Literal)):
                    low = str(term.args["low"].to_py())
                    high = str(term.args["high"].to_py())
                    if not (VALID_DATE_MIN <= low <= high <= VALID_DATE_MAX):
                        raise ValueError("模型查询日期范围超出系统覆盖范围")
                    date_ranges.append((low, high))
                else:
                    raise ValueError("模型查询范围必须使用可核对的显式条件")

    _validate_intent(tree, terms, slots, question)
    if compare_districts and not any(isinstance(t, exp.In) for t in terms):
        raise ValueError("模型查询遗漏了多区对比范围")

    for literal in list(tree.find_all(exp.Literal)):
        if isinstance(literal.parent, (exp.Limit, exp.Offset, exp.Ordered, exp.Group)):
            continue
        value = literal.to_py()
        if not isinstance(value, (int, str)):
            value = float(value)
        key = f"v{len(params) + 1}"
        params[key] = value
        literal.replace(exp.Placeholder(this=key))

    for key in ("district", "street", "grid_id", "slot"):
        if slots.get(key) is not None and str(filters.get(key)) != str(slots[key]):
            raise ValueError("模型查询缺少已确认的地区、网格或时段条件")
        if slots.get(key) is None and key in filters:
            raise ValueError("模型查询添加了未确认的地区、网格或时段条件")

    dated = any(t.name.lower().startswith(("ads_", "dws_")) for t in tree.find_all(exp.Table))
    dates = {str(filters[k]) for k in ("date", "data_date") if k in filters}
    is_date_grouped = _is_date_grouped_query(tree, question)

    if any(not (VALID_DATE_MIN <= d <= VALID_DATE_MAX) for d in dates):
        raise ValueError("模型查询日期超出系统覆盖范围")

    expected_date = slots.get("data_date")
    if is_date_grouped:
        # Multi-day / date-grouped queries (e.g. "浦东新区哪天充电量最高") may omit a single-date
        # filter or use a validated date BETWEEN/IN range across 2026-09-01..2026-09-07.
        if dates and (not expected_date or dates != {str(expected_date)}):
            raise ValueError("模型查询日期与已确认的范围不一致")
    elif expected_date:
        if (dated or dates) and dates != {str(expected_date)}:
            raise ValueError("模型查询日期与已确认的范围不一致")
        if date_ranges or date_in_sets:
            raise ValueError("模型查询日期与已确认的范围不一致")
    else:
        # No explicit date in user slots: dated tables may either omit date or pin default VALID_DATE_MAX.
        if dates:
            if not dated or dates != {VALID_DATE_MAX}:
                raise ValueError("模型查询日期与已确认的范围不一致")
        elif (date_ranges or date_in_sets) and not dated:
            raise ValueError("模型查询日期与已确认的范围不一致")

    return tree.sql(dialect="mysql"), params
