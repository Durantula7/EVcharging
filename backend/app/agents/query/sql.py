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
    group = tree.args.get("group")
    if requested := slots.get("group_by"):
        if (not group or len(group.expressions) != len(requested)
                or any(not isinstance(key, exp.Column) for key in group.expressions)
                or _fields(group) != set(requested) or not set(requested) <= projected):
            raise ValueError("模型查询遗漏或修改了已确认的分组")
    if metric == "capacity_kw" and any(k in question for k in ("总额定功率", "额定总功率")):
        totals = [item for item in tree.expressions if isinstance(item.unalias(), exp.Sum)
                  and isinstance(item.unalias().this, exp.Column) and item.unalias().this.name.lower() == "rated_power_kw"]
        if not totals:
            raise ValueError("总额定功率必须按充电桩额定功率求和")
        if any(k in question for k in ("建成年份", "建设年份")) and (
            not group or "build_year" not in _fields(group) or "build_year" not in projected
        ):
            raise ValueError("总额定功率未按建成年份汇总")
        if slots.get("top_n") or any(k in question for k in ("最大", "最小", "最高", "最低")):
            order = tree.args.get("order")
            first = order.expressions[0].this if order and order.expressions else None
            if not any(first == item.unalias() or (isinstance(first, exp.Column) and first.name.lower() == item.alias.lower())
                       for item in totals):
                raise ValueError("未按总额定功率排序")
            descending = bool(order.expressions[0].args.get("desc"))
            if (descending and any(k in question for k in ("最小", "最低"))) or (
                not descending and any(k in question for k in ("最大", "最高"))
            ):
                raise ValueError("总额定功率的排序方向与原问不符")
    if slots.get("threshold") is not None:
        relevant = _COLUMNS.get(metric, {metric}) if metric else set()
        if not any(_OPERATORS.get(type(term)) == slots.get("op") and
                   isinstance(term.expression, exp.Literal) and term.expression.is_number and
                   math.isclose(float(term.expression.this), slots["threshold"]) and
                   (not relevant or relevant & _fields(term.this)) for term in terms):
            raise ValueError("模型查询遗漏或修改了已确认的阈值条件")
    if slots.get("top_n") is not None:
        limit = tree.args.get("limit")
        order = tree.args.get("order")
        expected = slots.get("direction") or ("ASC" if any(k in question for k in ("最低", "最少", "最小")) else "DESC")
        if (not limit or not isinstance(limit.expression, exp.Literal)
                or limit.expression.to_py() != slots["top_n"] or tree.args.get("offset")
                or not order or not order.expressions
                or bool(order.expressions[0].args.get("desc")) != (expected == "DESC")):
            raise ValueError("模型查询遗漏或修改了已确认的排名方向或数量")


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
                            filters["district"] = vals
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
    if compare_districts and filters.get("district") != set(compare_districts):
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
        if key == "district" and compare_districts:
            continue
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
    if expected_date:
        if dates != {str(expected_date)} or date_ranges or date_in_sets:
            raise ValueError("模型查询日期与已确认的范围不一致")
    elif is_date_grouped:
        # A request for a multi-day series must not be pinned to a single day.
        if dates:
            raise ValueError("模型查询日期与已确认的范围不一致")
    else:
        # No explicit date in user slots: dated tables may either omit date or pin default VALID_DATE_MAX.
        if dates:
            if not dated or dates != {VALID_DATE_MAX}:
                raise ValueError("模型查询日期与已确认的范围不一致")
        elif (date_ranges or date_in_sets) and not dated:
            raise ValueError("模型查询日期与已确认的范围不一致")

    return tree.sql(dialect="mysql"), params
