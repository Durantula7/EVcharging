"""Turn guarded model SQL into bound parameters and reject dropped user filters."""
from __future__ import annotations

import math

import sqlglot
from sqlglot import exp


_OPERATORS = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.EQ: "=", exp.NEQ: "!="}
_COLUMNS = {
    "capacity_kw": {"rated_power_kw", "total_power_kw", "capacity_kw"},
    "charge_load_kw": {"charge_load_kw", "station_load_kw", "pv_gen_kw", "rated_power_kw", "total_power_kw"},
    "avg_charge_load_kw": {"charge_load_kw", "avg_charge_load_kw", "rated_power_kw", "total_power_kw"},
    "energy_kwh": {"energy_kwh", "charge_load_kw"},
    "load_ratio": {"load_ratio", "capacity_kw"},
    "pile_count": {"pile_id", "pile_count"},
}


def _fields(expr):
    return {col.name.lower() for col in expr.find_all(exp.Column)}


def _validate_intent(tree, terms, slots, question):
    # Restrict the projection and numeric condition as well as the table allowlist.
    metric = slots.get("metric")
    projected = set().union(*(_fields(item) for item in tree.expressions))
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


def bind_generated_sql(sql, slots, question=""):
    tree = sqlglot.parse_one(sql, read="mysql")
    if tree.find(exp.Placeholder):
        raise ValueError("模型语句含未提供值的占位符")
    params = {}
    filters, terms = {}, []
    protected = {"district", "street", "grid_id", "slot", "date", "data_date"}
    # A sole derived table may carry scope (e.g. max of per-slot totals).
    # A predicate inside an unrelated subquery or a disjunction cannot prove scope.
    block = tree
    while isinstance(block, exp.Select):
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
                elif isinstance(term, exp.In) and isinstance(term.this, exp.Column) and term.this.name.lower() == "district" and (
                        term.expressions and all(isinstance(item, exp.Literal) for item in term.expressions)):
                    districts = {item.to_py() for item in term.expressions}
                    if districts != set(slots.get("compare_districts") or []) or "district" in filters:
                        raise ValueError("模型查询引入了未授权的地区集合")
                    filters["district"] = slots["district"]
                else:
                    raise ValueError("模型查询范围必须使用可核对的显式条件")
        source = block.args.get("from_") or block.args.get("from")
        if not source or block.args.get("joins") or not isinstance(source.this, exp.Subquery):
            break
        block = source.this.this
    _validate_intent(tree, terms, slots, question)
    if slots.get("compare_districts") and not any(isinstance(t, exp.In) for t in terms):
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
    dates = {filters[k] for k in ("date", "data_date") if k in filters}
    if (dated or dates) and dates != ({slots["data_date"]} if slots.get("data_date") else set()):
        raise ValueError("模型查询日期与已确认的范围不一致")
    return tree.sql(dialect="mysql"), params
