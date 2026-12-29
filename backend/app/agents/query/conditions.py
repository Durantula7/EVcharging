"""Reconcile a single query's explicit conditions with its original user excerpt."""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from typing import Any, Callable

from app.agents.lexicon import MAX_TOP_N, VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, extract_slots
from app.agents.semantic.dimensions import get_default_street_cache, normalize_district
from app.agents.semantic.dsl import ALLOWED_GROUP_BY_FIELDS, FilterSpec, OrderSpec, QuerySpec
from app.agents.semantic.synonyms import FILTER_OP_SYNONYMS, parse_chinese_or_arabic_int

_CITY = {"上海市", "全市", "上海", "city", "all", "shanghai"}
_SOURCES = {"auto", "mysql", "hive", "hbase", "realtime", "forecast"}
_SPEC_FIELDS = {
    "intent", "metric", "date", "date_range", "slot", "scope", "district", "street", "grid_id",
    "group_by", "compare_districts", "street_keys", "count_of", "threshold", "op", "direction",
    "top_n", "source", "days", "horizon",
}
_TOOL_FIELDS = {
    "require_hbase", "require_hive", "query", "lookup_type", "issued_before", "from_slot", "details_only",
    "goal", "fault_slot_from", "fault_slot_to", "baseline_start", "baseline_end", "high_gap_threshold",
}
_OP_ALIASES: dict[str, str] = {phrase: symbol for phrase, symbol in FILTER_OP_SYNONYMS}
_OP_ALIASES.update({
    "gt": ">", "gte": ">=", "ge": ">=", "lt": "<", "lte": "<=", "le": "<=",
    "eq": "=", "ne": "!=", "neq": "!=", "==": "=", "<>": "!=",
    "≥": ">=", "≤": "<=", "＞": ">", "＜": "<", "＝": "=", "!＝": "!=",
    "greater_than": ">", "greater_or_equal": ">=", "less_than": "<",
    "less_or_equal": "<=", "equal": "=", "not_equal": "!=",
})


def _normalize_op(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("阈值比较符无效。")
    cleaned = value.strip()
    normalized = _OP_ALIASES.get(cleaned) or _OP_ALIASES.get(cleaned.lower())
    if normalized is None:
        raise ValueError("阈值比较符无效。")
    return normalized


class OutsideCoverage(ValueError):
    """A validly formed request is outside the project snapshot."""


def _date(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("日期应为完整的年、月、日。")
    if not VALID_DATE_MIN <= value <= VALID_DATE_MAX:
        raise OutsideCoverage(f"日期 {value} 超出数据覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。")
    return value


def _district(value: Any) -> str:
    district = normalize_district(value) if isinstance(value, str) else None
    if not district:
        raise ValueError("无法识别指定的上海行政区。")
    return district


def _street_key(district: Any, street: Any) -> tuple[str, str]:
    candidates = get_default_street_cache().get_districts(street) if isinstance(street, str) else []
    if not district and len(candidates) == 1:
        district = candidates[0]
    if not candidates or not district or _district(district) not in candidates:
        raise ValueError("街镇不存在、重名或与指定行政区不匹配，请核实区和街镇。")
    return _district(district), street


def _groups(value: Any) -> list[str]:
    groups = [value] if isinstance(value, str) else value
    # build_year belongs to dim_pile_info. It is available to guarded SQL only,
    # and must never be injected into the certified template DSL.
    allowed = ALLOWED_GROUP_BY_FIELDS | {"build_year"}
    if not isinstance(groups, list) or not all(isinstance(x, str) and x in allowed for x in groups):
        raise ValueError("分组维度不在业务目录中。")
    if groups == ["street"]:
        return ["district", "street"]
    if len(groups) != len(set(groups)) or ("street" in groups and "district" not in groups):
        raise ValueError("分组维度重复或街道缺少行政区维度。")
    return groups


def _bounded(value: Any, maximum: int, key: str) -> int:
    if not re.fullmatch(r"\d{1,3}", str(value)) or not 1 <= int(value) <= maximum:
        raise ValueError(f"{key} 必须是 1 至 {maximum} 的整数。")
    return int(value)


def reconcile(task: dict[str, Any], slots: ExtractedSlots, normalize_metric: Callable) -> dict[str, Any]:
    """One validated set of business conditions, shared by all four tool strategies."""
    question = str(task.get("question") or "")
    original = str(task.get("original_question") or question)
    raw = extract_slots(original) if original != question else slots
    goal = task.get("goal") or ""
    extra = task.get("extra_params")
    spec = task.get("query_spec")
    conditions: dict[str, Any] = {}

    def put(key: str, value: Any) -> None:
        if value is None:
            return
        if key in conditions and conditions[key] != value:
            raise ValueError(f"原问、改写或结构化条件中的 {key} 不一致，请确认后再查。")
        conditions[key] = value

    for item, allowed in [(extra, _SPEC_FIELDS | _TOOL_FIELDS | {"data_date"}), (spec, _SPEC_FIELDS)]:
        if item is None:
            continue
        if not isinstance(item, dict) or item.keys() - allowed:
            raise ValueError("查询包含无法验证的条件，未忽略条件执行。")
        for key, value in item.items():
            if value is None:
                continue
            if key == "data_date":
                key = "date"
            if key == "scope":
                if isinstance(value, str):
                    if value.lower() in _CITY:
                        put("city", True)
                        continue
                    scope = extract_slots(value)
                    value = {k: getattr(scope, k) for k in ("district", "street", "grid_id") if getattr(scope, k)}
                    if not value:
                        raise ValueError("无法识别查询地区。")
                if not isinstance(value, dict) or value.keys() - {"district", "street", "grid_id"}:
                    raise ValueError("查询地区字段无效。")
                for k, v in value.items():
                    put(k, _district(v) if k == "district" and v is not None else v)
                continue
            if key == "district":
                if isinstance(value, str) and value.lower() in _CITY:
                    put("city", True)
                    continue
                value = _district(value)
            elif key == "metric":
                value = normalize_metric(value) if isinstance(value, str) else None
                if not value:
                    raise ValueError("查询指标不在业务目录中。")
            elif key in {"date", "baseline_start", "baseline_end"}:
                value = _date(value)
            elif key == "date_range":
                if not isinstance(value, (tuple, list)) or len(value) != 2:
                    raise ValueError("日期区间必须包含起止日期。")
                value = [_date(v) for v in value]
                if value[1] < value[0]:
                    raise ValueError("起始日期不能晚于结束日期。")
            elif key == "group_by":
                value = _groups(value)
                if "build_year" in value and not re.search(r"建成年份|建设年份|build_year", original + question, re.I):
                    raise ValueError("建成年份分组没有对应的查询要求。")
            elif key == "compare_districts":
                if not isinstance(value, list) or not 2 <= len(value) <= 16:
                    raise ValueError("对比需要至少两个有效行政区。")
                value = [_district(v) for v in value]
                if len(value) != len(set(value)):
                    raise ValueError("对比的行政区不能重复。")
            elif key == "street_keys":
                if not isinstance(value, list) or not 1 <= len(value) <= MAX_TOP_N or any(
                    not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in value
                ):
                    raise ValueError("需要提供完整的区、街镇名单。")
                value = [list(_street_key(*pair)) for pair in value]
                if len(set(map(tuple, value))) < len(value):
                    raise ValueError("街镇名单包含重复对象。")
            elif key in {"slot", "from_slot", "fault_slot_from", "fault_slot_to"}:
                if isinstance(value, str) and re.fullmatch(r"\d{1,2}[:：]\d{2}", value):
                    value = extract_slots(value).slot
                value = _bounded(value, 96, key)
            elif key in {"top_n", "days", "horizon"}:
                value = _bounded(value, {"top_n": MAX_TOP_N, "days": 6, "horizon": 4}[key], key)
            elif key in {"threshold", "high_gap_threshold"}:
                if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?[%％]", value):
                    value = round(float(value[:-1]) / 100, 6)
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError("阈值必须是有效数值。")
            elif key == "op":
                value = _normalize_op(value)
            elif key == "intent":
                value = "ranking" if value == "rank" else value
                if value not in ("aggregate", "ranking", "compare", "filter", "time", "navigate"):
                    raise ValueError("查询类型无效。")
            elif key == "direction":
                value = str(value).upper()
                if value not in ("ASC", "DESC"):
                    raise ValueError("排名方向无效。")
            elif key == "source":
                value = str(value).lower()
                if value == "auto":
                    continue
            elif key == "count_of" and value not in ("grid_id", "pile_id"):
                raise ValueError("未知计数对象。")
            elif key in {"require_hive", "require_hbase", "details_only"} and type(value) is not bool:
                raise ValueError("查询开关必须为布尔值。")
            put(key, value)

    for text in {original, question}:
        if goal in ("history", "details"):
            for n in re.findall(r"(?:前|往常|过去)\s*([0-9一二两三四五六七八九十]+)\s*[天日]", text):
                put("days", _bounded(parse_chinese_or_arabic_int(n), 6, "days"))
        for n in re.findall(r"(?:slot\s*|第\s*(?=\d+\s*(?:个?时段|段)))(\d+)", text, re.I):
            _bounded(n, 96, "slot")
        for hour, minute in re.findall(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?!\d)", text):
            if int(hour) > 23 or int(minute) > 59:
                raise ValueError("时间超出全天 96 个时段。")
        for source in re.findall(r"hbase|hive|mysql", text.lower()):
            put("source", source)
    if task.get("source_hint") not in (None, "", "auto"):
        put("source", task["source_hint"])
    for required in ("hive", "hbase"):
        if conditions.get("require_" + required):
            put("source", required)
    source = conditions.get("source") or task.get("source_hint") or "auto"
    if source not in _SOURCES:
        raise ValueError("请求的数据源不在授权范围内。")
    if source == "hbase" and (
        goal in ("history", "details", "forecast", "latest") or conditions.get("days")
        or re.search(r"同期|同一?时段|前\s*[0-9一二两三四五六七八九十]+\s*天", original + question)
    ):
        raise ValueError("HBase 仅支持街道曲线、街道日汇总与网格快照，不支持历史同期或实时与预测查询。")
    if source in {"mysql", "hive"} and goal in ("forecast", "latest", "grid_latest"):
        raise ValueError("指定的离线数据源无法提供实时完整窗口、预测或网格最新快照。")
    if source in {"realtime", "forecast"} and goal in ("history", "details", "curve", "street_daily", "grid_latest"):
        raise ValueError("指定来源不支持历史同期、街镇曲线或网格快照。")
    if (source == "forecast" and goal == "latest") or (source == "realtime" and goal == "forecast"):
        raise ValueError("实时窗口与预测不能互相替代。")
    if conditions.get("source") == "hive":
        conditions["require_hive"] = True
    if conditions.get("source") == "hbase":
        conditions["require_hbase"] = True

    window = task.get("window_ref") or {}
    if not isinstance(window, dict):
        raise ValueError("引用的时间窗口无效。")
    if "date" in window:
        _date(window["date"])
    if window.get("slot") is not None:
        _bounded(window["slot"], 96, "slot")
    if goal in ("history", "details"):
        put("date", window.get("date"))
        put("slot", window.get("slot"))
    if goal in ("history", "details", "forecast") and window.get("completed") is False:
        raise ValueError("不能引用尚未完成的实时窗口。")

    for parsed in (raw, slots):
        if parsed.date_out_of_range:
            raise OutsideCoverage(f"请求日期 {parsed.date_out_of_range} 超出数据覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。")
        if parsed.date_range:
            put("date_range", list(parsed.date_range))
        else:
            put("date", parsed.data_date)
        put("slot", parsed.slot)
        if parsed.compare_districts:
            put("compare_districts", parsed.compare_districts)
        else:
            put("district", parsed.district)
        put("street", parsed.street)
        put("grid_id", parsed.grid_id)
        if not goal or goal in ("single", "ranking", "aggregate", "filter", "compare", "time", "query"):
            put("metric", parsed.metric)
            put("top_n", parsed.top_n)
            put("slot_window", parsed.slot_window)
            if parsed.threshold is not None:
                put("threshold", parsed.threshold)
                put("op", parsed.op)

    if goal in ("history", "details") and not (conditions.get("date") and conditions.get("slot")):
        raise ValueError("历史同期缺少可核验的基准日或时段。")
    if goal in ("history", "details") and "date_range" in conditions:
        # The same-slot template derives the range from the anchor. Accept an
        # additional explicit interval only if the generated bounds are identical.
        anchor = conditions["date"]
        start = date.fromisoformat(anchor) - timedelta(days=conditions.get("days", 5))
        if conditions.pop("date_range") != [start.isoformat(), anchor]:
            raise ValueError("历史同期区间与基准日及比较天数不一致。")
    if conditions.get("date_range") and conditions.get("date"):
        raise ValueError("不能将日期区间改写为单日查询。")
    if "baseline_start" in conditions and conditions["baseline_start"] > conditions.get("baseline_end", "2026-09-06"):
        raise ValueError("历史基准的起始日期晚于结束日期。")
    if conditions.get("fault_slot_from", 69) > conditions.get("fault_slot_to", 80):
        raise ValueError("故障窗口起始时段晚于结束时段。")
    if "street" in conditions:
        conditions["district"], _ = _street_key(conditions.get("district"), conditions["street"])
    if "grid_id" in conditions and not re.fullmatch(r"\d+_\d+", str(conditions["grid_id"])):
        raise ValueError("网格编号格式无效。")
    if len(raw.street_candidates) > 1 and not conditions.get("street"):
        raise ValueError("街镇重名，请补充所属行政区。")
    if conditions.pop("city", False) and any(k in conditions for k in ("district", "street", "grid_id")):
        raise ValueError("全市范围与地区条件冲突。")
    if "全市" in original and not (raw.district or raw.street or raw.grid_id) and any(
        key in conditions for key in ("district", "street", "grid_id", "compare_districts")
    ):
        raise ValueError("全市查询不能缩小到单个地区或网格。")
    if conditions.get("compare_districts") and conditions.get("district"):
        siblings = task.get("sibling_districts") or []
        district = conditions["district"]
        if (not slots.compare_districts and district in raw.compare_districts
                and not conditions.get("street") and not conditions.get("grid_id")
                and isinstance(siblings, list) and len(siblings) == len(raw.compare_districts)
                and {_district(s) for s in siblings} == set(raw.compare_districts)):
            del conditions["compare_districts"]
        elif slots.compare_districts and district == slots.compare_districts[0] and not conditions.get("street"):
            del conditions["district"]
        else:
            raise ValueError("单区筛选与多区比较范围冲突。")
    if "threshold" in conditions and "op" not in conditions:
        raise ValueError("阈值缺少比较符。")
    if "op" in conditions and "threshold" not in conditions:
        raise ValueError("缺少比较阈值。")
    return conditions


def apply_conditions(spec: QuerySpec, conditions: dict[str, Any], slots: ExtractedSlots, question: str) -> QuerySpec:
    """Complete the existing DSL without replacing any explicit filter."""
    groups = conditions.get("group_by") or spec.group_by
    requested = conditions.get("intent")
    if requested == "aggregate" and spec.intent == "ranking":
        # An explicit structured aggregate intent wins over a heuristic ranking parse; this
        # prevents a planner rewrite from silently turning a total into a top-10 list.
        if conditions.get("top_n") or conditions.get("direction"):
            raise ValueError("聚合条件与排名条件冲突。")
        metric = conditions.get("metric") or (spec.metrics[0] if spec.metrics else None)
        if not metric:
            raise ValueError("聚合查询缺少指标。")
        spec.intent = "aggregate"
        spec.metrics = [metric]
        spec.group_by = list(conditions.get("group_by") or [])
        groups = list(spec.group_by)
        if conditions.get("date"):
            spec.date = conditions["date"]
        if conditions.get("slot") is not None:
            spec.slot = conditions["slot"]
        spec.order = None
        spec.limit = None
        spec.compare_values = []
    if spec.intent == "ranking" and (
        ("street" not in groups and re.search(r"街镇|车道|个街道|的街道", question))
        or (groups != ["district"] and re.search(r"个区|行政区|哪些区", question))
        or (groups != ["date"] and re.search(r"哪天|哪一天", question))
    ):
        raise ValueError("分组维度与原问不一致。")
    if "date_range" in conditions:
        original_groups = list(groups)
        allowed_groups = ([], ["date"], ["district"], ["district", "street"], ["slot"], ["date", "slot"])
        range_grid_filter = (
            spec.intent == "filter"
            and spec.count_of == "grid_id"
            and not spec.compare_values
            and original_groups in ([], ["district"], ["district", "street"], ["grid_id"])
        )
        if spec.compare_values or (original_groups not in allowed_groups and not range_grid_filter):
            raise ValueError("当前查询不支持该区间的筛选或分组。")
        if spec.measure_filters and not range_grid_filter:
            raise ValueError("当前查询不支持该区间的筛选或分组。")
        spec.date = None
        spec.filters = [f for f in spec.filters if f.field != "date"]
        spec.filters.append(FilterSpec(field="date", op="BETWEEN", value=conditions["date_range"]))
        if original_groups == ["slot"]:
            # A slot ranking over several dates must identify the day too: rank concrete
            # (date, slot) cells instead of returning a date-less cross-day aggregate.
            groups = ["date", "slot"]
        asks_date_series = original_groups == ["date"] or (
            "slot" not in original_groups and re.search("哪天|哪一天|每天|逐日|按日", question)
        )
        if asks_date_series:
            if (conditions.get("direction") == "ASC" and re.search("最高|最多|最大", question)) or (
                conditions.get("direction") == "DESC" and re.search("最低|最少|最小", question)
            ):
                raise ValueError("极值方向与原问不一致。")
            spec.group_by = ["date"]
            spec.intent = "time"
            spec.order = OrderSpec(field="date", direction="ASC")
            spec.limit = None
            return spec
    if requested in ("filter", "compare") and requested != spec.intent:
        raise ValueError("筛选或对比所需的条件不完整。")
    if spec.intent == "compare" and groups != ["district"]:
        raise ValueError("多区比较需要按区分组。")
    if spec.intent == "filter" and spec.count_of == "grid_id" and groups == ["grid_id"]:
        # The threshold is applied per grid, then eligible grids are counted.
        groups = []
    if spec.intent == "filter" and groups != spec.group_by:
        raise ValueError("筛选计数与分组条件冲突。")
    spec.group_by = groups
    if spec.intent == "ranking" or requested == "ranking" or "top_n" in conditions:
        if not groups or spec.intent in ("filter", "compare"):
            raise ValueError("排名缺少分组或与其他条件冲突。")
        direction = conditions.get("direction", spec.order.direction if spec.order else "DESC")
        if not conditions.get("direction"):
            if any(k in question for k in ("最高", "最多", "最大")) and any(k in question for k in ("最低", "最少", "最小")):
                raise ValueError("原问同时询问最高与最低，需要拆分为多个单意图查询。")
            if (direction == "ASC" and re.search("最高|最多|最大", question)) or (
                direction == "DESC" and re.search("最低|最少|最小", question)
            ):
                raise ValueError("排名方向与原问不一致。")
        spec.intent = "ranking"
        spec.limit = conditions.get("top_n", spec.limit or 10)
        spec.order = OrderSpec(field=spec.metrics[0], direction=direction)
    if slots.slot_window:
        if spec.slot is not None:
            raise ValueError("指定时段与时段区间冲突。")
        spec.filters.append(FilterSpec(field="slot", op="BETWEEN", value=slots.slot_window))
    return spec
