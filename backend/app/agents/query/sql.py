"""Turn guarded model SQL into bound parameters and reject dropped user filters."""
from __future__ import annotations

import math

import sqlglot
from sqlglot import exp

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.guard import validate_sql_ast
from app.agents.semantic.dsl import threshold_scope

_STATIC_GROUPS = {"建成年份": "build_year", "建设年份": "build_year", "运营商": "operator", "v2g": "v2g_capable"}


def static_dimensions(text: str) -> frozenset[str]:
    return frozenset(column for term, column in _STATIC_GROUPS.items() if term in text.lower())


_OPERATORS = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.EQ: "=", exp.NEQ: "!="}
_COLUMNS = {
    "capacity_kw": {"rated_power_kw", "total_power_kw", "capacity_kw"},
    "charge_load_kw": {"charge_load_kw", "station_load_kw", "pv_gen_kw", "rated_power_kw", "total_power_kw", "charge_load", "predicted_kw"},
    "avg_charge_load_kw": {"charge_load_kw", "avg_charge_load_kw", "rated_power_kw", "total_power_kw", "energy_kwh"},
    "energy_kwh": {"energy_kwh", "charge_load_kw"},
    "load_ratio": {"load_ratio", "capacity_kw", "energy_kwh", "charge_load_kw", "avg_charge_load_kw"},
    "pile_count": {"pile_id", "pile_count"},
    "veh_count": {"veh_count"},
    "charging_veh_count": {"charging_veh_count"},
    "grid_count": {"grid_id"},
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
    with_clause = tree.args.get("with_") or tree.args.get("with")
    if with_clause is not None and len(with_clause.expressions) == 1:
        cte = with_clause.expressions[0]
        if isinstance(cte, exp.CTE) and isinstance(cte.this, exp.Select):
            projected |= set().union(*(_fields(item) for item in cte.this.expressions))
    source = tree.args.get("from_") or tree.args.get("from")
    if source and isinstance(source.this, exp.Subquery) and isinstance(source.this.this, exp.Select):
        projected |= set().union(*(_fields(item) for item in source.this.this.expressions))
    return projected


def _verified_threshold(tree, terms, slots, question):
    """Bind to a real input of the comparison, not its label or an unrelated SELECT."""
    metric = slots.get("metric")
    relevant = _COLUMNS.get(metric, {metric}) if metric else set()
    cumulative = (slots.get("threshold_scope") or threshold_scope(question)) == "cumulative"
    for term in terms:
        if (_OPERATORS.get(type(term)) != slots.get("op") or not isinstance(term.expression, exp.Literal)
                or not term.expression.is_number or not math.isclose(float(term.expression.this), slots["threshold"])):
            continue
        block = term.find_ancestor(exp.Select)
        left = term.this.unnest()
        having = term.find_ancestor(exp.Having)
        if having and isinstance(left, exp.Column) and not left.table:
            aliases = [item.unalias() for item in block.expressions if item.alias and item.alias.lower() == left.name.lower()]
            if len(aliases) == 1:
                left = aliases[0]
        if relevant and not relevant.intersection(_fields(left)):
            continue
        if cumulative:
            group = block.args.get("group")
            if not having or not isinstance(left, exp.Sum) or not isinstance(left.this, exp.Column):
                continue
            if metric == "energy_kwh" and left.this.name.lower() != "energy_kwh":
                continue
            if slots.get("count_of") == "grid_id" or tree.find(exp.Count):
                if (not group or _fields(group) != {"grid_id", *slots.get("group_by", [])}
                        or not any(isinstance(i.unalias(), exp.Count) for i in tree.expressions)
                        or block is tree or block.args.get("limit")):
                    continue
        return
    raise ValueError("模型查询遗漏或修改了已确认的阈值条件或聚合顺序")


def _validate_intent(tree, terms, slots, question):
    # Restrict the projection and numeric condition as well as the table allowlist.
    metric = slots.get("metric")
    projected = _collect_projected_with_sources(tree)
    if slots.get("threshold") is not None:
        _verified_threshold(tree, terms, slots, question)
        if slots.get("count_of") == "grid_id" and tree.args.get("group") and "grid_id" in _fields(tree.args["group"]):
            raise ValueError("网格计数不能在输出层按被计数的网格分组")
    # A grid count may use the metric only in the inner HAVING. The outer
    # projection contains the count, not the metric that makes grids eligible.
    filtered_count = slots.get("threshold") is not None and any(
        isinstance(item.unalias(), exp.Count) for item in tree.expressions
    )
    if metric in _COLUMNS and not filtered_count and not projected & _COLUMNS[metric]:
        if not (metric == "pile_count" and tree.find(exp.Count)):
            raise ValueError("模型查询未返回指定指标所需的列")
    for name, column in _STATIC_GROUPS.items():
        if name in question.lower() and column not in _fields(tree):
            raise ValueError(f"模型查询未包含{name}条件或分组")
    group = tree.args.get("group")
    if requested := slots.get("group_by"):
        if (not group or len(group.expressions) != len(requested)
                or any(not isinstance(key, exp.Column) for key in group.expressions)
                or _fields(group) != set(requested) or not set(requested) <= projected):
            raise ValueError("模型查询遗漏或修改了已确认的分组")
    yearly = "build_year" in static_dimensions(question)
    if any(k in question for k in ("总额定功率", "额定总功率")) or (
        yearly and ("额定功率" in question or metric == "capacity_kw")
    ):
        totals = [item for item in tree.expressions if isinstance(item.unalias(), exp.Sum)
                  and isinstance(item.unalias().this, exp.Column) and item.unalias().this.name.lower() == "rated_power_kw"]
        if not totals:
            raise ValueError("总额定功率必须按充电桩额定功率求和")
        if yearly and (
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
    with_clause = tree.args.get("with_") or tree.args.get("with")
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


def _group_extremum(tree: exp.Select) -> dict | None:
    """Only certify simple grouped extrema proved by this SELECT's outer AST."""
    group, order, limit = (tree.args.get(k) for k in ("group", "order", "limit"))
    if (not group or not order or len(order.expressions) != 1
            or not limit or not isinstance(limit.expression, exp.Literal) or limit.expression.to_py() != 1
            or any(tree.args.get(k) for k in ("offset", "distinct", "having", "with", "with_"))
            or tree.find(exp.Subquery, exp.Window)):
        return None
    plain = [item.unalias() for item in tree.expressions if isinstance(item.unalias(), exp.Column)]
    aggs = [item for item in tree.expressions if isinstance(item.unalias(), exp.AggFunc)]
    if (len(aggs) != 1 or not aggs[0].alias or len(plain) + 1 != len(tree.expressions)
            or not plain or set(plain) != set(group.expressions)):
        return None
    aggregate = aggs[0]
    ordered = order.expressions[0]
    if ordered.this != aggregate.unalias() and not (
        isinstance(ordered.this, exp.Column) and not ordered.this.table
        and ordered.this.name.casefold() == aggregate.alias.casefold()
    ):
        return None
    return {"field": aggregate.alias, "direction": "DESC" if ordered.args.get("desc") else "ASC", "limit": 1}


def _include_tied_years(tree: exp.Select, ranking: dict) -> exp.Select:
    """Expand a verified top-one sum to all tied construction years, bounded by 20."""
    field = ranking["field"]
    aggregate = next(item.unalias().copy() for item in tree.expressions if item.alias == field)
    tree.set("order", None)
    tree.set("limit", None)
    order = aggregate.desc() if ranking["direction"] == "DESC" else aggregate.asc()
    rank = exp.Window(this=exp.Anonymous(this="DENSE_RANK"), order=exp.Order(expressions=[order]))
    source = tree.select(exp.alias_(rank, "_year_rank")).subquery("years")
    wrapped = (
        exp.select(exp.column("build_year", table="years"), exp.column(field, table="years", quoted=True),
                   exp.alias_(exp.Window(this=exp.Count(this=exp.Star())), "_ties"))
        .from_(source).where(exp.column("_year_rank", table="years").eq(1))
        .order_by(exp.column("build_year", table="years").asc()).limit(20)
    )
    checked = validate_sql_ast(wrapped.sql(dialect="mysql"))
    if not checked.allowed:
        raise ValueError("无法安全核验并列建设年份。")
    return wrapped


def bind_generated_sql(sql, slots, question="", *, metadata=None):
    tree = sqlglot.parse_one(sql, read="mysql")
    if tree.find(exp.Placeholder):
        raise ValueError("模型语句含未提供值的占位符")
    params = {}
    filters: dict[str, object] = {}
    date_ranges: list[tuple[str, str]] = []
    slot_ranges: list[tuple[int, int]] = []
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
                      and term.this.name.lower() in ("date", "data_date", "slot")
                      and isinstance(term.args.get("low"), exp.Literal)
                      and isinstance(term.args.get("high"), exp.Literal)):
                    low = str(term.args["low"].to_py())
                    high = str(term.args["high"].to_py())
                    if term.this.name.lower() == "slot":
                        if not low.isdigit() or not high.isdigit() or not 1 <= int(low) <= int(high) <= 96:
                            raise ValueError("模型查询时段超出系统覆盖范围")
                        slot_ranges.append((int(low), int(high)))
                        continue
                    if not (VALID_DATE_MIN <= low <= high <= VALID_DATE_MAX):
                        raise ValueError("模型查询日期范围超出系统覆盖范围")
                    date_ranges.append((low, high))
                else:
                    raise ValueError("模型查询范围必须使用可核对的显式条件")

    expected_slots = tuple(slots.get("slot_window") or ())
    if slot_ranges != ([expected_slots] if expected_slots else []):
        raise ValueError("模型查询时段与确认的区间不一致")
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
    if interval := slots.get("date_range"):
        if expected_date or dates or date_in_sets or date_ranges != [tuple(interval)]:
            raise ValueError("模型查询日期与已确认的范围不一致")
    elif expected_date:
        # Static dim_* tables have no date column; allow default date omission when querying purely static tables.
        static_default_ok = (
            not dated
            and str(expected_date) == VALID_DATE_MAX
            and not dates
            and not date_ranges
            and not date_in_sets
        )
        if not static_default_ok and (dates != {str(expected_date)} or date_ranges or date_in_sets):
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

    if metadata is not None and (ranking := _group_extremum(tree)):
        metadata["ranked_by"] = ranking
    if metadata is not None and (group := tree.args.get("group")):
        # A projected alias alone does not establish what was grouped or aggregated.
        keys = [v.unalias() for v in tree.expressions if isinstance(v.unalias(), exp.Column)]
        aggregates = {
            v.alias: {"operation": v.unalias().sql_name(), "inputs": sorted(_fields(v.unalias()))}
            for v in tree.expressions if v.alias and isinstance(v.unalias(), exp.AggFunc)
        }
        if aggregates and set(keys) == set(group.expressions) and len(keys) == len(group.expressions):
            metadata["group_by"] = [v.name for v in keys]
            metadata["aggregates"] = aggregates
    if metadata is not None and metadata.get("ranked_by") and metadata.get("group_by") == ["build_year"]:
        tree = _include_tied_years(tree, metadata["ranked_by"])
        metadata["include_ties"] = True
    return tree.sql(dialect="mysql"), params


def transpile_sql(sql: str, engine: str) -> str:
    """Deterministically translate one validated logical query between SQL engines.

    The canonical plan is always bound in MySQL dialect first. Hive receives a
    dialect translation of the same AST (including named placeholders), never a
    second model-generated query. Raises ValueError when lossless conversion is
    not possible.
    """
    if engine == "mysql":
        return sql
    if engine != "hive":
        raise ValueError(f"不支持的 SQL 引擎：{engine}")
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
        converted = tree.sql(dialect="hive", unsupported_level=sqlglot.ErrorLevel.RAISE)
        parsed = sqlglot.parse_one(converted, read="hive")
        if parsed is None:
            raise ValueError("empty translation")
        return converted
    except ValueError:
        raise
    except Exception as exc:  # sqlglot raises several dialect/parse error types
        raise ValueError("无法无损转换为 Hive 方言") from exc


_MYSQL_TO_JAVA_TIME = {
    "Y": "yyyy", "y": "yy", "m": "MM", "c": "M", "d": "dd", "e": "d",
    "H": "HH", "k": "H", "h": "hh", "I": "hh", "i": "mm", "s": "ss", "S": "ss",
    "f": "SSSSSS", "T": "HH:mm:ss", "p": "a", "%": "%",
}


def _mysql_format_to_hive(value: str) -> str:
    out = []
    index = 0
    while index < len(value):
        ch = value[index]
        if ch != "%":
            out.append(ch)
            index += 1
            continue
        if index + 1 >= len(value):
            raise ValueError("无法无损转换日期格式")
        token = value[index + 1]
        replacement = _MYSQL_TO_JAVA_TIME.get(token)
        if replacement is None:
            raise ValueError(f"无法无损转换日期格式标记 %{token}")
        out.append(replacement)
        index += 2
    return "".join(out)


def translate_hive_bindings(sql: str, bindings: dict[str, Any]) -> dict[str, Any]:
    """Translate MySQL strftime format parameters used by DATE_FORMAT for Hive.

    ``bind_generated_sql`` moves literals into named parameters before dialect
    translation. Hive DATE_FORMAT expects Java-style pattern strings, so format
    parameters bound to ``exp.TimeToStr`` nodes are converted deterministically.
    Anything else is left untouched.
    """
    translated = dict(bindings or {})
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except Exception:
        return translated
    for node in tree.find_all(exp.TimeToStr):
        fmt = node.args.get("format")
        if isinstance(fmt, exp.Placeholder) and fmt.this in translated:
            value = translated[fmt.this]
            if isinstance(value, str):
                translated[fmt.this] = _mysql_format_to_hive(value)
        elif isinstance(fmt, exp.Literal) and fmt.is_string:
            # Literals are normally bound to placeholders; this branch only
            # guards callers that invoke the helper on an unbound query.
            node.set("format", exp.Literal.string(_mysql_format_to_hive(fmt.this)))
    return translated
