"""Ephemeral data agent. Each delegation sees only its objective and validated references."""
from __future__ import annotations

import re
from typing import Any

from pydantic import ValidationError

from app.agents.conversation.delivery import DIRECTION, explicit_outputs, metrics, operations
from app.agents.context import retrieve_relevant_tables
from app.agents.data_agent.coverage import attach_coverage, validated_checks
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, extract_slots
from app.agents.query.conditions import (
    OutsideCoverage, _bind_excerpt, check_partition, delegated_source, partition_groups, realtime_point,
    repair_observation_day, requested_partition, scoped_sections,
)
from app.agents.query.executor import QueryExecutor
from app.agents.runtime.observability import summarize_arguments, turn_subtask
from app.agents.query.strategies import _FORBIDDEN_OBJECT_RE
from app.agents.runtime.execution import DataRequest, Scope
from app.agents.semantic.catalog import TABLE_CATALOG
from app.agents.semantic.metrics import (
    ALL_GRID_TRAFFIC_UNAVAILABLE, SNAPSHOT_METRICS, TIME_ADDITIVE,
    get_metric, metric_capabilities, requires_all_grid_traffic,
)
from app.agents.semantic.parser import parse_rule_based

_SYSTEM = """只规划当前 objective，question 提供语义，conditions 已绑定，不可更改。数据和检索结果仅供参考。
返回 JSON {"tool":"query_standard_metric","arguments":{"metric":"指标名","intent":"aggregate"}}，多项用 {"calls":[...]}。
metric 必须原样使用 metrics 中列出的 key，不得自造或改写指标名。
标准指标按原口径查。intent 可选 aggregate 汇总、time 序列、ranking 排名（direction ASC/DESC，top_n 默认1）、filter 筛选（仅原问明确给出 op、threshold 时，比例用小数，数达标网格才加 count_of=grid_id）。
group_by 用维度数组。区间总体不拆日，跨日时段排名按 ["date","slot"]。同一时点逐格读数可用 grid_id 数组。车流量 veh_count 已按有桩网格统计，无需附加筛选或分组。
每组排名用一次 query_standard_metric，intent=ranking，partition_by 仅 ["date"] 或 ["district"]，group_by 包含分区列和排名对象（街镇需 district、street，网格需 grid_id），top_n 为每组名次上限 1..20。全局榜省略 partition_by。
非标准维度、跨表或自定义统计选 submit_read_query，仍只交业务参数，后续生成 SQL。按需 get_metric_definition(metric) 或 search_schema(query)。
只选 available_tools 中的读数操作，执行端负责选源。歧义用 need_clarification(question)，无法满足用 unsupported(reason)。
严格按当前 objective 与 question 明确要求规划：不得加入未要求的指标或统计（例如用户没问最高/最低就不要生成排名/峰谷，没问前N就不要设 top_n）。用户要求“每个/各街道（区/网格）”是列举全部分组汇总，用 intent=aggregate + group_by，不要改成 TopN 排名。objective 与 question 冲突时以 question 原文为准。
每次返回 JSON 时附带 "thought" 字段，用一句中文（80字以内）说明规划依据：为什么选该指标、意图、时间粒度与分组。thought 仅作说明，不作为工具业务参数。"""
_MULTI = """
同一指标多项统计一次提交 {"tool":"query_standard_metric","arguments":{"metric":"指标名","stats":["sum","argmax","argmin"]}}。
stats 只填本次所需项。峰谷按实际15分钟时段自动带日期，无需另查明细。"""
_STANDARD_DIMENSIONS = {
    "date": "观测日，仅覆盖项目运行日期", "slot": "观测日内的 15 分钟时段 1..96",
    "district": "上海市行政区", "street": "街镇，与 district 一起使用", "grid_id": "地理网格编号",
}
_LOCATION = {"district", "street", "grid_id"}
_SCOPE = set(Scope.model_fields)
_CONDITIONS = _SCOPE | {
    "metric", "group_by", "partition_by", "intent", "top_n", "direction", "threshold", "op", "count_of", "compare_districts",
}
_READ = {"query_standard_metric", "submit_read_query"}


def local_conditions(question: str) -> dict[str, Any]:
    """Offline extraction only. Never use this to route a configured model's decision."""
    slots = extract_slots(question)
    if slots.date_out_of_range:
        raise OutsideCoverage(f"请求日期超出覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。")
    if len(slots.street_candidates) > 1 and not slots.district:
        raise ValueError("街镇重名，请补充所属行政区。")
    conditions = {key: getattr(slots, key) for key in _CONDITIONS
                  if hasattr(slots, key) and getattr(slots, key) not in (None, [], "")}
    if slots.date_range:
        conditions["date_range"] = list(slots.date_range)
    elif slots.data_date:
        conditions["date"] = slots.data_date
    if slots.slot_window:
        conditions["slot_window"] = list(slots.slot_window)
    if slots.compare_districts:
        conditions.pop("district", None)
    if slots.metric_ambiguous and any(text in question for text in ("曲线", "分时", "趋势", "96段")):
        slots.metric_ambiguous = False
        slots.time_explicit = True
    if slots.metric_ambiguous and not any(word in question for word in (
        "实时", "窗口", "全天", "同期", "预测", "预警", "风险", "异常", "故障", "最新", "负荷变化"
    )):
        raise ValueError("请说明要查看日均负荷，还是指定时段的负荷。")
    if slots.metric == "charge_load_kw" and slots.slot is None and "日均" in question:
        slots.metric = conditions["metric"] = "avg_charge_load_kw"
    if partition := requested_partition(question):
        return dict(conditions, intent="ranking", partition_by=partition, group_by=partition_groups(question, partition),
                    top_n=slots.top_n or 1, direction="ASC" if re.search("最[低少小]", question) else "DESC")
    spec, confidence = parse_rule_based(question, slots)
    if spec and (confidence >= 0.7 or ("车道" in question and "street" in spec.group_by)):
        conditions["intent"] = "aggregate" if spec.intent == "time" and slots.slot else spec.intent
        if spec.group_by:
            conditions["group_by"] = list(spec.group_by)
        if spec.intent == "ranking":
            conditions["top_n"] = spec.limit or 1
            conditions["direction"] = spec.order.direction if spec.order else "DESC"
        if spec.intent == "filter" and spec.count_of:
            conditions["count_of"] = spec.count_of
        elif spec.intent != "filter":
            conditions.pop("count_of", None)
    if conditions.get("group_by") == ["date"] and conditions.get("intent") == "time":
        conditions.pop("top_n", None)
        if any(k in question for k in ("最高", "最低", "最多", "最少")):
            conditions["direction"] = "ASC" if "最低" in question or "最少" in question else "DESC"
    if ("按时段" in question or ("最高" in question and "最低" in question and not slots.date_range)
            or (slots.metric == "charge_load_kw" and not slots.slot and not slots.date_range
                and (slots.grid_id or slots.street) and re.search("全天|曲线|分时", question))):
        conditions.update(intent="time", group_by=["slot"])
        conditions.pop("direction", None)
        conditions.pop("top_n", None)
    return conditions


def _merge(dest: dict, values: dict) -> None:
    for key, value in values.items():
        if value in (None, "", []):
            continue
        if key in dest and dest[key] != value:
            raise ValueError(f"委派条件中的 {key} 不一致，未执行查询。")
        dest[key] = value


def _reference_conditions(request: DataRequest, refs: list[dict]) -> dict:
    if len(request.references) != len(refs):
        raise ValueError("引用已失效或未绑定，未执行查询。")
    bound = {}
    for ref, result in zip(request.references, refs, strict=True):
        if not isinstance(result, dict) or result.get("result_id", ref.result_id) != ref.result_id:
            raise ValueError("结果引用不匹配。")
        if ref.use == "ordered_entities":
            rows = result.get("rows") or []
            if not rows or result.get("status", "ok") != "ok" or len(rows) > 20:
                raise ValueError("上次榜单不完整，无法沿用原名单。")
            if all(r.get("district") and r.get("street") for r in rows):
                _merge(bound, {"street_keys": [[r["district"], r["street"]] for r in rows]})
            elif all(r.get("district") and not r.get("street") and not r.get("grid_id") for r in rows):
                _merge(bound, {"compare_districts": [r["district"] for r in rows]})
            else:
                raise ValueError("名单缺少统一且可核验的地区标识。")
        elif ref.use == "window":
            window = result.get("window") or {}
            if not window.get("date") or window.get("slot") is None:
                raise ValueError("引用窗口缺少日期或时段。")
            _merge(bound, {"date": window["date"], "slot": window["slot"]})
    return bound


def _metadata(tool: str, params: dict, tables: frozenset) -> dict:
    if tool == "get_metric_definition" and set(params) == {"metric"}:
        metric = get_metric(params["metric"]) if isinstance(params["metric"], str) else None
        if metric:
            return {"metric": metric.key, "label": metric.label, "unit": metric.unit, "formula": metric.formula}
    if tool == "search_schema" and set(params) == {"query"}:
        query = params["query"]
        if isinstance(query, str) and 0 < len(query) <= 1000:
            return {t.name: sorted(TABLE_CATALOG[t.name].columns) for t in retrieve_relevant_tables(query, top_k=6)
                    if t.name in tables}
    raise ValueError("元数据检索参数无效。")


def _failure(args, reason, status="insufficient"):
    task = str(args.get("task_id") or "data")
    trace = {"step": 1, "task_id": task, "attempt": 1, "tool": "query_data", "strategy": "lookup",
             "status": "failed", "elapsed_ms": 0.0, "row_count": 0, "source": "未执行", "summary": reason}
    return {"task_id": task, "evidence_id": f"{args.get('turn_id', 'turn')}.{task}",
            "question": reason if status == "need_clarification" else args.get("objective", ""),
            "status": status, "error": reason, "error_code": "INVALID_TASK", "rows": [],
            "expected_source": "未执行", "actual_source": "未执行", "mode": "real", "strategy": "fallback",
            "trace": trace, "traces": [trace], "scope": {}, "window": {}, "unit": "", "metric": "",
            "coverage": {"rows": 0}, "data_time": None, "limitations": [], "certified": False,
            "semantic": {}, "sql": None}


def _task(call: dict, request: DataRequest, conditions: dict, original: str, index: str,
          hints, goals, default_day: str | None = None) -> dict:
    if not isinstance(call, dict) or set(call) - {"checks"} != {"tool", "arguments"}:
        raise ValueError("数据工具只接收已声明的工具名与业务参数。")
    name, params = call["tool"], call["arguments"]
    if not isinstance(params, dict) or not isinstance(name, str) or name not in _READ:
        raise ValueError("未授权的数据工具。")
    # Both actions use the same typed proposal. Keep ordered keys and scalar
    # grid counts in the compiler that binds their order, grain and output unit.
    if name == "submit_read_query" and isinstance(params.get("metric"), str) and get_metric(params["metric"]):
        grid_count = (params.get("count_of") == "grid_id" and params.get("intent") == "filter"
                      and "threshold" in params and "op" in params
                      and params.get("group_by") in (None, [], ["grid_id"]))
        if "street_keys" in conditions or grid_count:
            name = "query_standard_metric"
    if params.keys() - _CONDITIONS:
        raise ValueError("查询计划含未声明的参数，未执行查询。")
    source = request.source.required
    excluded = request.source.exclude
    confirmed = dict(conditions)
    # A model can repeat the original comparison list while filling one bound
    # district. Accept only the exact list and never widen the delegated scope.
    if name == "query_standard_metric" and params.get("intent", "aggregate") in ("compare", "aggregate"):
        districts = params.get("compare_districts")
        if isinstance(params.get("district"), list) and districts is None:
            if not params["district"] or params["district"] != hints.compare_districts:
                raise ValueError("地区列表与原问比较范围不一致。")
            params = dict(params)
            districts = params["compare_districts"] = params.pop("district")
        if districts is not None and districts == hints.compare_districts and districts:
            if confirmed.get("district") in districts and params.get("group_by") in (None, [], ["district"]):
                params = dict(params, intent="aggregate", group_by=["district"])
                del params["compare_districts"]
    # Match DataRequest.scope's trimmed, empty-string defaults. Empty optional
    # location fields cannot erase an already bound district, street or grid.
    location = Scope.model_validate({k: v for k, v in params.items() if k in _LOCATION and v is not None})
    spec = {key: value for key, value in params.items() if key not in _LOCATION}
    spec.update(location.model_dump(exclude_defaults=True))
    if spec.get("metric") == "grid_count" and confirmed.get("count_of") == "grid_id" and confirmed.get("metric"):
        spec["metric"] = confirmed["metric"]
    if name == "query_standard_metric" and default_day:
        day = repair_observation_day(spec.get("date"), spec.get("date_range"), default_day)
        if day:
            spec.pop("date_range", None)
            spec["date"] = day
    # The singular entity requested by the user takes precedence over the
    # number of candidate rows the model proposed for a standard ranking.
    if name == "query_standard_metric" and spec.get("intent") == "ranking" and not spec.get("partition_by"):
        limit = hints.top_n
        if limit == 1 and type(spec.get("top_n")) is int and 1 < spec["top_n"] <= 100:
            spec["top_n"] = limit
    # An interval total is not a seven-row trend. Resolve the requested
    # reduction before the read so the compiler can also prove slot coverage.
    if (name == "query_standard_metric" and (spec.get("date_range") or confirmed.get("date_range"))
            and spec.get("group_by") in (["date"], "date") and spec.get("intent") in ("time", "aggregate")
            and not any(spec.get(k) for k in ("direction", "top_n", "op", "count_of"))
            and not re.search(r"每日|每天|逐日|各天|各日|按天|按日|走势|趋势|分别|哪天|哪一?日|曲线", original)):
        metric = spec.get("metric") or confirmed.get("metric")
        wants_sum = (any(g.op == "sum" for g in goals) and all(g.metric == metric for g in goals)
                     and len({g.scope for g in goals}) == 1 and "时段" in original)
        wants_ratio = metric == "load_ratio" and "日均负载率" in original and not re.search("最高|最低|排名", original)
        period_value = (isinstance(metric, str) and (metric in SNAPSHOT_METRICS or metric.startswith("avg_"))
                        and metrics(original) == (metric,) and DIRECTION.keys().isdisjoint(operations(original))
                        and not any(word in original for word in ("排名", "对比", "比较", "变化", "明细"))
                        and not request.references and not confirmed.get("group_by"))
        if wants_ratio or wants_sum or period_value:
            spec.update(intent="aggregate", group_by=[])
    # A scope predicate on a single time point is not a measure threshold.
    if (name == "query_standard_metric" and spec.get("intent") == "filter"
            and (spec.get("slot") or confirmed.get("slot")) and not spec.get("group_by")
            and {"threshold", "op", "count_of"}.isdisjoint(spec.keys() | confirmed.keys())
            and hints.threshold is None):
        spec.pop("intent")
    if "street_keys" in confirmed:
        if name != "query_standard_metric" or any(
            c.get("top_n") or c.get("direction") or c.get("intent") == "ranking"
            or c.get("group_by") not in (None, [], ["street"], ["district", "street"])
            for c in (confirmed, spec)
        ):
            raise ValueError("固定名单查询不能改为新排名或改变分组。")
    if name == "query_standard_metric" and not (confirmed.get("metric") or spec.get("metric")):
        raise ValueError("标准查询缺少明确指标。")
    return {"task_id": index, "question": request.objective, "original_question": original, "action": name,
            "query_spec": spec, "extra_params": confirmed,
            "required_source": source, "preferred_source": request.source.preferred, "exclude_sources": excluded,
            "requirements": [item.model_dump() for item in request.requirements]}


def _local(request: DataRequest, confirmed: dict, original: str, outputs) -> dict:
    # A failed plan must not change a self-contained question into the
    # main model's paraphrase. Use the objective only for a subtask/follow-up.
    keys = metrics(original)
    standalone = (len(keys) == 1 and not request.references and not request.requirements
                  and not outputs and confirmed.get("metric", keys[0]) == keys[0])
    values = local_conditions(original if standalone else request.objective)
    if confirmed.get("street_keys"):
        values = {k: v for k, v in values.items() if k in _SCOPE or k == "metric"}
    if "date_range" in confirmed:
        values.pop("date", None)
    if "intent" in confirmed:
        for name in ("intent", "group_by", "partition_by", "top_n", "direction", "count_of"):
            values.pop(name, None)
    if not confirmed.get("metric") and not values.get("metric"):
        return {"tool": "need_clarification", "arguments": {"question": "请说明要查询的指标。"}}
    return {"tool": "query_standard_metric", "arguments": values}


def _merge_ordered_calls(calls, keys):
    """Coalesce identical reads over exactly the referenced list; never widen a subset."""
    if not 1 < len(calls) == len(keys) or len({k[1] for k in keys}) != len(keys):
        return calls
    merged = None
    for call, (district, street) in zip(calls, keys, strict=True):
        if not isinstance(call, dict) or set(call) != {"tool", "arguments"} or call["tool"] != "query_standard_metric":
            return calls
        raw = call["arguments"]
        if not isinstance(raw, dict) or raw.get("street") != street or raw.get("district", district) != district:
            return calls
        args = {k: v for k, v in raw.items() if k not in ("district", "street")}
        if merged is not None and args != merged:
            return calls
        merged = args
    return [{"tool": "query_standard_metric", "arguments": merged}]


def _bound_point_calls(calls, bound, outputs):
    """The model may repeat the full point list in each single-grid delegation."""
    goals = {dict(g.scope).get("grid_id"): g.metric for g in outputs if g.op == "value"}
    if bound not in goals or len(goals) != len(outputs) or len(calls) != len(goals):
        return calls
    by_grid = {}
    for call in calls:
        args = call.get("arguments") if isinstance(call, dict) else None
        if (not isinstance(args, dict) or set(call) != {"tool", "arguments"}
                or call["tool"] not in _READ
                or not isinstance(args.get("grid_id"), str) or args["grid_id"] not in goals
                or args.get("metric") != goals[args["grid_id"]] or args.get("intent", "aggregate") != "aggregate"
                or args.get("group_by") not in (None, [], ["grid_id"])
                or args.keys() - (_SCOPE | {"metric", "intent", "group_by"})):
            return calls
        by_grid[args["grid_id"]] = args
    if by_grid.keys() != goals.keys():
        return calls
    return [{"tool": "query_standard_metric", "arguments": by_grid[bound]}]


def _expand_points(call, confirmed, outputs):
    """A proposed list may only enumerate the exact user-bound point observations."""
    args = call.get("arguments") if isinstance(call, dict) else None
    if (not isinstance(args, dict) or call.get("tool") not in _READ):
        return _expand_statistics(call, confirmed)
    goals = [dict(g.scope) for g in outputs if g.metric == args.get("metric") and g.op == "value"]
    keys = args.get("grid_id")
    if not isinstance(keys, list):
        if ("grid_id" in args or args.get("group_by") != ["grid_id"]
                or len(goals) < 2 or not all(g.get("grid_id") for g in goals)):
            return _expand_statistics(call, confirmed)
        keys = [g["grid_id"] for g in goals]
    if (not 1 < len(keys) <= 5 or not all(isinstance(k, str) for k in keys)
            or len(keys) != len(set(keys)) or len(goals) != len(keys)
            or {g.get("grid_id") for g in goals} != set(keys)
            or len({(g.get("date"), g.get("slot")) for g in goals}) != 1
            or not all(g.get("date") and g.get("slot") for g in goals)
            or args.get("intent", "aggregate") not in ("aggregate", "filter", "compare")
            or args.get("group_by") not in (None, [], ["grid_id"])
            or args.keys() - (_SCOPE | {"intent", "group_by", "metric"})):
        return ["网格列表须与同一时点的逐格查询范围一致。"]
    if bound := confirmed.get("grid_id"):
        if bound not in keys:
            return ["委派网格不在原问范围内。"]
        keys = [bound]
    return [{**call, "tool": "query_standard_metric",
             "arguments": dict(args, grid_id=k, intent="aggregate", group_by=[])} for k in keys]


def _expand_statistics(call, confirmed):
    if not isinstance(call, dict) or call.get("tool") != "query_standard_metric":
        return [call]
    args = call.get("arguments")
    if not isinstance(args, dict) or "stats" not in args:
        return [call]
    params = dict(args)
    stats = params.pop("stats")
    intent = params.pop("intent", "aggregate")
    by = params.pop("group_by", None)
    if isinstance(by, str):
        by = [by]
    if (not isinstance(stats, list) or not 1 <= len(stats) <= 12
            or any(op not in ("sum", "argmax", "argmin") for op in stats)
            or len(set(stats)) != len(stats) or params.keys() - (_SCOPE | {"metric"})
            or intent != "aggregate" or by not in (None, [], ["slot"], ["date", "slot"])):
        raise ValueError("统计请求须指明同一指标和时段粒度，不能混入另一种聚合条件。")
    multi = params.get("date_range") or confirmed.get("date_range")
    # A stats observation identifies an actual window, even if the caller only
    # names its interval. A per-clock-time profile uses the regular group_by API.
    metric = params.get("metric") or confirmed.get("metric")
    if "sum" in stats and (not isinstance(metric, str) or metric not in TIME_ADDITIVE):
        raise ValueError("此指标不能直接跨时段相加。")
    result = []
    for op in stats:
        operation = ({"intent": "aggregate"} if op == "sum" else
                     {"intent":"ranking", "direction":DIRECTION[op], "top_n":1,
                      "group_by":["date","slot"] if multi else ["slot"]})
        result.append({**call, "arguments":{**params, **operation}})
    return result


def _subtask_descriptor(call, confirmed: dict, index: int) -> dict:
    """Human-readable label for one expanded subtask inside a data-agent delegation."""
    if not isinstance(call, dict):
        return {"index": index, "label": str(call)[:40], "short": "未执行", "kind": "error",
                "metric": "", "tool": "", "scope": ""}
    args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    metric_key = str(args.get("metric") or confirmed.get("metric") or "")
    mdef = get_metric(metric_key) if metric_key else None
    metric_label = mdef.label if mdef else metric_key
    intent = str(args.get("intent") or "aggregate")
    group_by = args.get("group_by") or []
    if isinstance(group_by, str):
        group_by = [group_by]
    if call.get("tool") == "submit_read_query":
        short, kind_tag = "自定义查询", "sql"
    elif intent == "ranking":
        direction = args.get("direction")
        top_n = args.get("top_n") or 1
        has_slot = "slot" in group_by
        if top_n == 1 and direction in ("DESC", "ASC"):
            short = ("最高时段" if has_slot else "最高值") if direction == "DESC" else ("最低时段" if has_slot else "最低值")
            kind_tag = "argmax" if direction == "DESC" else "argmin"
        else:
            short = f"前 {top_n} 名"
            kind_tag = "ranking"
    elif intent == "aggregate":
        if (args.get("date_range") or confirmed.get("date_range")) and not group_by and metric_key in TIME_ADDITIVE:
            short, kind_tag = "总和", "sum"
        elif not group_by:
            short, kind_tag = "汇总", "agg"
        else:
            short, kind_tag = "分组汇总", "group"
    elif intent == "time":
        short, kind_tag = "分时序列", "time"
    elif intent == "filter":
        short, kind_tag = "条件筛选", "filter"
    else:
        short, kind_tag = intent, "other"
    label = f"{metric_label}{short}" if metric_label and not metric_label.endswith(short) else (short or metric_label)
    return {
        "index": index, "label": label, "short": short, "kind": kind_tag,
        "metric": metric_key, "tool": str(call.get("tool") or ""), "scope": summarize_arguments(args),
    }


_RANK_REQUEST_RE = re.compile(
    r"前\s*[一二三四五六七八九十百\d]+|top\s*\d+|排名|排行|排序|最[高低大多少]|峰值|谷值|峰时|谷时|"
    r"哪[个些里]|谁|榜|第\s*[一二三四五六七八九十\d]+\s*名", re.I)
_GROUP_ALL_RE = re.compile(r"每[个一]?|各|所有|全部|列[出]?|明细|分布|分别|按")


def _downgrade_ranking_to_groups(call, original):
    """'每个街道' is a complete grouped list, never an invented TopN ranking."""
    args = call.get("arguments")
    if not isinstance(args, dict):
        return None
    group = args.get("group_by") or []
    if isinstance(group, str):
        group = [group]
    entity = [g for g in group if g in ("district", "street", "grid_id")]
    if not entity or not _GROUP_ALL_RE.search(original):
        return None
    new_args = {k: v for k, v in args.items() if k not in ("direction", "top_n", "partition_by")}
    new_args["intent"] = "aggregate"
    if "group_by" not in new_args and group:
        new_args["group_by"] = group
    return {**call, "arguments": new_args}


def _restrict_to_requested(expanded, original, request, confirmed):
    """Bound the planner to what the delegated question actually asks.

    LLM planners sometimes carry an earlier turn's operations into a new question
    (e.g. adding a peak-slot ranking to a plain charge-load total), or turn a
    'every street' list into a Top20 ranking, or duplicate a sibling sub-agent's
    metric. Enforce the user's text deterministically before any read.
    """
    requested = set(metrics(original)) or set(metrics(request.objective))
    ops = set(operations(original))
    rank_ok = bool(ops & {"argmax", "argmin"}) or bool(_RANK_REQUEST_RE.search(original))
    result = []
    for call in expanded:
        if not isinstance(call, dict) or call.get("tool") != "query_standard_metric":
            result.append(call)
            continue
        args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        metric = str(args.get("metric") or confirmed.get("metric") or "")
        if requested and metric and metric not in requested:
            continue
        intent = str(args.get("intent") or "aggregate")
        if intent == "ranking" and not rank_ok:
            downgraded = _downgrade_ranking_to_groups(call, original)
            if downgraded is None:
                continue
            call = downgraded
        result.append(call)
    return result if result else expanded


def _reduce_intermediate_series(calls, confirmed, original, hints, outputs=None):
    """Push down an unrequested intermediate series for a scoped extrema query.

    Only reduce a plain time series. Leave explicit rankings, missing operators,
    custom SQL, checked tasks, other scopes and requested detail untouched.
    """
    if ("时段" not in original or not (hints.data_date or hints.date_range)
            or hints.top_n not in (None, 1) or hints.slot or hints.slot_window or hints.threshold is not None
            or re.search(r"曲线|明细|走势|趋势|逐时|逐段|分时|按时段|每个?时段|每天|各日|每日|同一时段|按天|对比|分别列", original)):
        return calls
    requested = operations(original)
    if not any(op in DIRECTION for op in requested) or len(metrics(original)) != 1:
        return calls
    if outputs is None:
        outputs = explicit_outputs(original)
    if len({g.scope for g in outputs}) > 1:
        return calls
    metric = hints.metric
    if not metric or ("sum" in requested and metric not in TIME_ADDITIVE):
        return calls
    # A model may send totals/rankings and then add a curve to re-check them.
    # Reduce once, only when all proposals use the same original scope.
    bounds = {"date": hints.data_date, "date_range": list(hints.date_range or ()) or None, **confirmed}
    found, series = set(), []
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"tool", "arguments"} or call["tool"] != "query_standard_metric":
            return calls
        args = call["arguments"]
        if (not isinstance(args, dict) or args.get("metric", confirmed.get("metric")) != metric
                or any(k in args and args[k] != bounds.get(k) for k in _SCOPE)
                or args.keys() - (_SCOPE | {"metric","intent","direction","group_by","top_n"})):
            return calls
        group = args.get("group_by")
        if args.get("intent") == "aggregate" and not group:
            found.add("sum")
        elif group in (["date","slot"], ["slot"]) and args.get("intent") == "ranking" and args.get("top_n") == 1:
            found.update(op for op, direction in DIRECTION.items() if direction == args.get("direction"))
        elif group in (["date","slot"], ["slot"]) and args.get("intent") == "time" and not (
                args.get("top_n") or args.get("direction")):
            series.append(call)
        else:
            return calls
    if len(series) != 1 or not found <= set(requested):
        return calls
    needed = [op for op in requested if op not in found]
    expanded = [call for call in calls if call is not series[0]]
    if needed:
        series_args = {k:v for k,v in series[0]["arguments"].items() if k in _SCOPE or k == "metric"}
        expanded.extend(_expand_statistics({"tool":"query_standard_metric","arguments":dict(series_args, stats=needed)},
                                           bounds))
    return expanded


async def _delegate(args: dict, cfg: dict) -> list[dict]:
    """Validate once, decide in temporary context, then return execution receipts only."""
    try:
        request = DataRequest.model_validate({k: args[k] for k in DataRequest.model_fields if k in args})
        original = str(args.get("original_question") or request.objective)
        if _FORBIDDEN_OBJECT_RE.search(original) or _FORBIDDEN_OBJECT_RE.search(request.objective):
            return [_failure(args, "仅允许授权业务数据的只读查询。", "rejected")]
        if requires_all_grid_traffic(request.objective) or (
            requires_all_grid_traffic(original) and len(metrics(original)) <= 1
        ):
            return [_failure(args, ALL_GRID_TRAFFIC_UNAVAILABLE, "out_of_range")]
        hints = extract_slots(original)
        if realtime_point(original, hints) and len(metrics(original)) == 1:
            return [_failure(args, "实时窗口读数只能通过实时业务工具获取，不能由历史离线表替代。", "out_of_range")]
        request.source = delegated_source(original, request.source, cfg.get("bound_source"))
        confirmed = _reference_conditions(request, args.get("resolved_refs") or [])
        _merge(confirmed, request.scope.model_dump())
        _merge(confirmed, {k: v for k, v in (args.get("context") or {}).items() if k in _CONDITIONS})
        payload = {"question": original, "objective": request.objective,
                   "conditions": {k: v for k, v in confirmed.items() if k != "street_keys"},
                   "metrics": metric_capabilities(), "date_coverage": [VALID_DATE_MIN, VALID_DATE_MAX],
                   "standard_dimensions": _STANDARD_DIMENSIONS, "available_tools": ["query_standard_metric"]}
        sections = cfg.get("sections")
        if sections is None:
            sections = scoped_sections(original)
        outputs = explicit_outputs(original, sections)
        reconcile = bool(cfg.get("reconcile_sources"))
        multi = (len(outputs) > 1 and len({(x.metric, x.scope) for x in outputs}) == 1
                 and all(x.op in ("sum", "argmin", "argmax") for x in outputs))
        prompt = _SYSTEM + (_MULTI if (multi or reconcile) else "")
        payload["allowed_argument_names"] = sorted(_CONDITIONS | ({"stats"} if (multi or reconcile) else set()))
        if hints.compare_districts:
            payload["grouping"] = ("仅按已绑定单区汇总，不再填写地点。" if confirmed.get("district")
                                   else "多区比较用 compare_districts 数组和 group_by=['district']。")
        if any(g.predicates for g in outputs):
            payload["requested_counts"] = [g.label for g in outputs if g.predicates]
            prompt += "\n按委派分别统计各项。双边界区间只提交其中一个原始边界，程序会同时应用另一侧。"
        if multi:
            payload["requested_statistics"] = [x.op for x in outputs]
        if "street_keys" in confirmed:
            payload["ordered_entities"] = len(confirmed["street_keys"])
            payload["grouping"] = "程序已按原序绑定全部街镇。每个指标一次 aggregate，不填地点或排名。"
        policy = getattr(cfg.get("budget"), "policy", cfg.get("access"))
        tables = getattr(policy, "tables", frozenset(TABLE_CATALOG))
        if reconcile:
            prompt += (
                "\n跨库对账：可提交标准口径统计（query_standard_metric，单个或多项 stats，或同一范围多项调用），"
                "也可在标准口径无法表达时提交一个 submit_read_query 自定义只读查询。系统对 MySQL 与 Hive "
                "分别授权、校验并执行同一逻辑查询，禁止指定单一来源；不得用模型复核代替两个真实读取。"
            )
            if "street_keys" not in confirmed:
                payload["available_tools"].append("submit_read_query")
        elif ("street_keys" not in confirmed
              and request.source.allowed() & set(getattr(policy, "sources", ("hive", "mysql"))) & {"hive", "mysql"}):
            payload["available_tools"].append("submit_read_query")
        decide = cfg.get("decide")
        decisions, steps = 0, 0

        used_local_plan = False

        async def limited_decide(system, body, purpose):
            nonlocal decisions
            if decisions >= 3 or not callable(decide):
                return None
            decisions += 1
            res = await decide(system, body, purpose)
            if isinstance(res, dict):
                res = {k: v for k, v in res.items() if k not in ("thought", "_thought")}
                if isinstance(res.get("calls"), list):
                    res["calls"] = [
                        {k: v for k, v in c.items() if k not in ("thought", "_thought")} if isinstance(c, dict) else c
                        for c in res["calls"]
                    ]
            return res

        while True:
            plan = await limited_decide(prompt, payload, "data_plan")
            if plan is None and not steps:
                if callable(decide) and (cfg.get("sql_budget") or {}).get("started"):
                    return [_failure(args, "未能继续核实自定义查询，已保留原统计口径。", "unavailable")]
                plan = _local(request, confirmed, original, outputs)
                used_local_plan = True
                if multi and plan.get("tool") == "query_standard_metric":
                    plan["arguments"] = {"metric": outputs[0].metric, "stats":[x.op for x in outputs],
                                         "group_by": ["date","slot"] if confirmed.get("date_range") else ["slot"]}
            if not isinstance(plan, dict):
                raise ValueError("未取得可核验的查询计划。")
            if plan.get("tool") not in ("search_schema", "get_metric_definition"):
                break
            if decisions >= 3 or set(plan) != {"tool", "arguments"} or not isinstance(plan["arguments"], dict):
                raise ValueError("本次委派的元数据检索已达上限或参数无效。")
            payload[plan["tool"]] = _metadata(plan["tool"], plan["arguments"], tables)
            steps += 1
        if plan.get("tool") in ("need_clarification", "unsupported"):
            clarify = plan["tool"] == "need_clarification"
            reason = (plan.get("arguments") or {}).get("question" if clarify else "reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("查询计划无法完整覆盖本次需求。")
            return [_failure(args, reason[:250], plan["tool"])]
        calls = plan.get("calls") if set(plan) == {"calls"} else [plan]
        max_calls = 12 if reconcile else 5
        if not isinstance(calls, list) or not 1 <= len(calls) <= max_calls - steps:
            raise ValueError("本次查询计划超出内部工具调用上限。")
        task_id = str(args.get("task_id") or cfg.get("call_id") or "data")
        if "street_keys" in confirmed:
            calls = _merge_ordered_calls(calls, confirmed["street_keys"])
        if confirmed.get("grid_id") and len(calls) > 1:
            calls = _bound_point_calls(calls, confirmed["grid_id"], outputs)

        def expand(call):
            params = call.get("arguments") if isinstance(call, dict) else None
            if isinstance(params, dict) and ("partition_by" in params or requested_partition(original)):
                proposal = {**confirmed, **params}
                excerpt, _ = _bind_excerpt(original, proposal, sections)
                check_partition(excerpt, proposal, call.get("tool"))
            return _expand_points(call, confirmed, outputs)

        # Expand only a typed operation explicitly selected by the data agent.
        expanded = []
        for call in calls:
            try:
                expanded.extend(expand(call))
            except ValueError as exc:
                # One correction for this malformed item only, before any read.
                # Keep the response and feedback local to this delegation.
                repaired = None
                if decisions < 3 and callable(decide):
                    repaired = await limited_decide(prompt, {**payload, "correction": {
                        "invalid": call, "reason": str(exc), "request": "只修正这一项，返回单个工具和业务参数。"
                    }}, "data_plan")
                try:
                    replacements = expand(repaired) if repaired else []
                except ValueError:
                    replacements = []
                expanded.extend(replacements or [str(exc)])
        if not request.requirements and not request.references and not reconcile:
            expanded = _reduce_intermediate_series(expanded, confirmed, original, hints, outputs)
        if reconcile:
            if (not expanded or any(not isinstance(item, dict)
                                    or item.get("tool") not in ("query_standard_metric", "submit_read_query")
                                    for item in expanded)):
                return [_failure(args, "跨库对账仅支持标准口径查询或一条自定义只读 SQL。", "unsupported")]
            custom = [item for item in expanded if item.get("tool") == "submit_read_query"]
            if custom and len(expanded) > 1:
                return [_failure(args, "自定义 SQL 对账一次仅支持一条查询；多项统计请使用标准口径。", "unsupported")]
            settings = getattr(cfg.get("budget"), "settings", None) or cfg.get("settings")
            max_reads = int(getattr(settings, "chat_max_reads", 20) or 20)
            used = int((getattr(cfg.get("budget"), "usage", {}) or {}).get("reads", 0) or 0)
            max_items = max(1, min(12, (max_reads - used) // 2))
            if len(expanded) > max_items:
                return [_failure(
                    args, f"跨库对账本次最多核对 {max_items} 项（每项需 MySQL 与 Hive 各读取一次，"
                          f"当前剩余读取预算 {max(0, max_reads - used)} 次）。", "unsupported")]
        elif len(expanded) + steps > 5:
            expanded = expanded[:4 - steps] + ["剩余统计超出本次工具调用上限，尚未执行。"]
        if not reconcile:
            expanded = _restrict_to_requested(expanded, original, request, confirmed)
    except OutsideCoverage as exc:
        return [_failure(args, str(exc), "out_of_range")]
    except (ValidationError, TypeError, AttributeError):
        return [_failure(args, "委派条件格式或引用无效。")]
    except ValueError as exc:
        return [_failure(args, str(exc))]

    subtasks = [_subtask_descriptor(item, confirmed, idx) for idx, item in enumerate(expanded, 1)]
    subtask_labels = {s["index"]: s["label"] for s in subtasks}

    notify = cfg.get("on_progress")
    if callable(notify):
        try:
            if used_local_plan:
                notify(
                    kind="thought", actor="data", title="本地规则规划查询", thought_source="rule",
                    thought="未获得可用的模型数据计划，改由本地语义规则匹配指标、时间与分组口径。",
                )
            plan_items = calls if isinstance(calls, list) else []
            plan_parts = []
            for item in plan_items[:5]:
                if isinstance(item, dict):
                    tool = item.get("tool") or "查询"
                    summary = summarize_arguments(item.get("arguments") or {})
                    plan_parts.append(f"{tool}（{summary}）" if summary else str(tool))
            plan_tools = {
                str(item.get("tool") or "")
                for item in plan_items
                if isinstance(item, dict)
            }
            plan_generation = (
                "model_sql" if "submit_read_query" in plan_tools
                else "fallback" if used_local_plan else "semantic"
            )
            notify(
                kind="plan",
                actor="data",
                title=(f"数据查询计划 · 拆分 {len(subtasks)} 个子任务" if len(subtasks) > 1
                       else f"数据查询计划 · {len(expanded)} 项读取任务"),
                detail=f"计划调用 {len(plan_items)} 个工具 → 拆分 {len(subtasks)} 个子任务执行。",
                meta={"plans": plan_parts, "subtasks": subtasks,
                      "expanded_count": len(subtasks), "reconcile": reconcile,
                      "generation": plan_generation},
            )
        except Exception:
            pass

    executor = QueryExecutor()
    cfg.setdefault("sql_budget", {"remaining": getattr(cfg.get("settings"), "chat_sql_budget", 2)})
    runtime = {**cfg, "sections": sections, "decide": limited_decide, "allowed_tables": tables, "can_repair": lambda: decisions < 3}
    # Keep separate goal receipts. Identical authorized SQL and parameters share
    # the existing per-turn read cache, never a new cache outside the policy.
    runtime["window_summary"] = (
        not request.requirements and not request.references and len(expanded) > 1
        and (multi or any(isinstance(c, dict) and isinstance(c.get("arguments"), dict)
                          and "stats" in c["arguments"] for c in calls))
    )
    if "search_schema" in payload:
        runtime["candidate_tables"] = list(payload["search_schema"])
    results = []
    for n, call in enumerate(expanded, 1):
        index = task_id if len(expanded) == 1 else f"{task_id}_{n}"
        st_token = turn_subtask.set((n, subtask_labels.get(n, f"子任务 {n}")))
        try:
            try:
                if isinstance(call, str):
                    raise ValueError(call)
                # Unknown arguments are rejected before any execution. A single corrected
                # proposal still goes through the same allowlist, source and scope checks.
                params = call.get("arguments") if isinstance(call, dict) else None
                if (isinstance(params, dict) and params.keys() - _CONDITIONS and decisions < 3 and callable(decide)
                        and ((params.keys() - _CONDITIONS) <= {"filter", "filters", "table", "aggregation"}
                             or (call.get("tool") == "submit_read_query" and params.keys() - _CONDITIONS == {"query"}))
                        and call.get("tool") in _READ and not request.requirements):
                    patch = await limited_decide(prompt, {**payload, "correction":{
                        "unknown_fields": sorted(params.keys() - _CONDITIONS),
                        "tool":call["tool"], "accepted":{k:v for k,v in params.items() if k in _CONDITIONS},
                        "reason":"仅修正本项，用允许的平铺业务参数返回单个工具，不传 SQL、表名或嵌套筛选。"
                    }}, "data_plan")
                    if patch and isinstance(patch, dict) and set(patch) == {"tool","arguments"}:
                        call = patch
                task = _task(call, request, confirmed, original, index, hints, outputs, cfg.get("default_day"))
                # Compatibility only. Non-object annotations cannot grant anything.
                raw = call.get("checks")
                bindings = validated_checks(raw, request.requirements) if (
                    request.requirements and isinstance(raw, list) and all(isinstance(c, dict) for c in raw)
                ) else []
            except (ValueError, TypeError, AttributeError) as exc:
                cause = str(exc) if type(exc) is ValueError else "数据工具参数格式错误。"
                results.append(_failure({**args, "task_id": index}, cause))
                continue
            if task["action"] == "submit_read_query" and (decisions >= 3 or not callable(decide)):
                results.append(_failure({**args, "task_id": task["task_id"]}, "本次委派无法继续生成查询。", "unavailable"))
                continue
            item = {"task": task, "turn_id": str(args.get("turn_id") or cfg.get("turn_id") or "turn")}
            config = {"configurable": runtime}
            if reconcile:
                states = await executor.run_pair(item, config)
            else:
                states = [await executor.ainvoke(item, config)]
            for state in states:
                ev = {**state["evidence"], "_checks": bindings, "kind": state.get("goal")}
                if ev.get("error_code") and task["query_spec"].get("op"):
                    ev["_attempt"] = task["query_spec"]
                results.append(ev)
        finally:
            turn_subtask.reset(st_token)
    return results


async def run_data(args: dict, cfg: dict) -> list[dict]:
    """Tie requested output items to checked evidence from the whole delegation."""
    receipts = await _delegate(args, cfg)
    items = args.get("requirements")
    attach_coverage(items if isinstance(items, list) else [], receipts)
    return receipts
