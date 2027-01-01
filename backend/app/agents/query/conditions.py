"""Reconcile a single query's explicit conditions with its original user excerpt."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, Callable

from app.agents.lexicon import (
    MAX_TOP_N, VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, comparison_groups, comparisons,
    coordinated_grid_ids, extract_slots, extract_top_n, is_city_scope, negation_context, percentage_values,
    point_slots,
)
from app.agents.runtime.execution import SourceConstraint
from app.agents.semantic.catalog import TABLE_COLUMNS
from app.agents.semantic.dimensions import get_default_street_cache, normalize_district
from app.agents.semantic.dsl import (
    ALLOWED_GROUP_BY_FIELDS, FilterSpec, MeasureFilterSpec, OrderSpec, QuerySpec, threshold_scope,
)
from app.agents.semantic.metrics import get_metric
from app.agents.semantic.synonyms import FILTER_OP_SYNONYMS, mentioned_metrics, parse_chinese_or_arabic_int

CITY_NAMES = {"上海市", "全市", "上海", "city", "all", "shanghai"}
_SOURCES = {"auto", "mysql", "hive", "hbase", "realtime", "forecast"}
_DAILY_HEATMAP_METRICS = frozenset({
    "load_ratio", "energy_kwh", "avg_charge_load_kw",
    "avg_veh_count", "avg_charging_veh_count", "pile_count", "veh_count",
    "charging_veh_count", "charge_load_kw", "missing_rate",
})
_OP_ALIASES: dict[str, str] = {
    **{k.lower(): v for k, v in FILTER_OP_SYNONYMS},
    "gt": ">", "gte": ">=", "ge": ">=", "lt": "<", "lte": "<=", "le": "<=",
    "eq": "=", "ne": "!=", "neq": "!=", "==": "=", "<>": "!=",
    "≥": ">=", "≤": "<=", "＞": ">", "＜": "<", "＝": "=", "!＝": "!=",
    "greater_than": ">", "greater_or_equal": ">=", "greater_than_or_equal": ">=",
    "less_than": "<", "less_or_equal": "<=", "less_than_or_equal": "<=",
    "equal": "=", "equals": "=", "not_equal": "!=", "not_equals": "!=",
}


def _normalize_op(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = value.strip()
        return _OP_ALIASES.get(cleaned.lower(), _OP_ALIASES.get(cleaned, cleaned))
    return value
FAULT_GOALS = {"fault_actual", "fault_baseline", "fault_slots", "fault_districts"}
_RANGE_SEPARATOR = r"\s*[-~～–—至到]\s*"
_CLOCK = r"\d{1,2}[:：]\d{2}"
_PRIOR_DAYS = re.compile(r"(?:前|往常|过去)\s*([0-9一二两三四五六七八九十]+|几)\s*[天日]")
_PERIOD = re.compile(
    r"期间|区间|整周|全周|这周|本周|上周|一周|星期|多日|跨日|这几天|这些天|所有日期|全部日期|"
    r"哪天|哪一天|哪日|每天|每日|逐日|各天|按天|按日|[0-9一二两三四五六七八九十]+\s*[天日]"
)
_SPEC_FIELDS = {
    "intent", "metric", "date", "date_range", "slot", "slot_window", "scope", "district", "street", "grid_id",
    "group_by", "partition_by", "compare_districts", "street_keys", "count_of", "threshold", "op", "direction",
    "top_n", "source", "days", "horizon",
}
_TOOL_FIELDS = {
    "require_hbase", "require_hive", "query", "issued_before", "from_slot", "details_only",
    "goal", "fault_slot_from", "fault_slot_to", "baseline_start", "baseline_end", "high_gap_threshold",
    "experiment",
}


class OutsideCoverage(ValueError):
    """A validly formed request is outside the project snapshot."""


class UnsupportedGoal(ValueError):
    """A permanent capability boundary that changing tools cannot resolve."""


def _date(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("日期应为完整的年、月、日。")
    if not VALID_DATE_MIN <= value <= VALID_DATE_MAX:
        raise OutsideCoverage(f"日期 {value} 超出数据覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。")
    return value


def default_observation_day(question: str, slots: ExtractedSlots, page_day: str | None) -> str | None:
    """Only an unanchored first question may use the snapshot's single-day default."""
    if (slots.data_date or slots.date_range or slots.date_out_of_range or _PERIOD.search(question)
            or re.search(r"[年月周号]|[今昨明前后][天日]|同期|最近|过去|实时|最新", question)):
        return None
    if page_day and not (VALID_DATE_MIN <= page_day <= VALID_DATE_MAX and len(page_day) == 10):
        return None
    return page_day or VALID_DATE_MAX


def repair_observation_day(day, bounds, default_day: str | None) -> str | None:
    """Repair only impossible model-supplied singletons, never a real interval or an in-snapshot day."""
    if not default_day:
        return None
    if bounds is not None:
        if day is not None or not isinstance(bounds, list) or len(bounds) != 2 or bounds[0] != bounds[1]:
            return None
        day = bounds[0]
    if not isinstance(day, str) or len(day) != 10:
        return None
    try:
        if date.fromisoformat(day).isoformat() != day:
            return None
    except ValueError:
        return None
    return default_day if not VALID_DATE_MIN <= day <= VALID_DATE_MAX else None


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


def _groups(value: Any, *, custom: bool = False) -> list[str]:
    groups = [value] if isinstance(value, str) else value
    allowed = frozenset().union(*TABLE_COLUMNS.values()) if custom else ALLOWED_GROUP_BY_FIELDS
    if not isinstance(groups, list) or not all(isinstance(x, str) and x in allowed for x in groups):
        raise ValueError("分组维度不在业务目录中。")
    if groups == ["street"] or (not custom and groups == ["street", "district"]):
        return ["district", "street"]
    if len(groups) != len(set(groups)) or ("street" in groups and "district" not in groups):
        raise ValueError("分组维度重复或街道缺少行政区维度。")
    return groups


_RANK_ENTITY = re.compile(r"(?:网格|街[道镇])(?!数)")
_BY_DISTRICT = re.compile(r"(?:每个?|各个?|逐|按)(?:行政)?区")


def requested_partition(text: str) -> list[str]:
    """Only bind an explicit per-group rank. The ranking of districts itself is global."""
    if not (re.search(r"排[名行]|最[高低多少大小]", text) or extract_top_n(_PRIOR_DAYS.sub("", text))):
        return []
    entity = _RANK_ENTITY.search(text)
    if (re.search(r"(?:每一?|逐|各|按)[日天](?!均)", text) and not re.search("哪一?[天日]", text)
            and (entity or re.search(r"行政区|[个各些的]区", text))):
        return ["date"]
    if entity and _BY_DISTRICT.search(text):
        return ["district"]
    return []


def partition_groups(text: str, partition: list[str]) -> list[str]:
    nouns = _RANK_ENTITY.findall(text)
    entity = ["district"]
    if nouns:
        entity = ["grid_id"] if nouns[-1] == "网格" else ["district", "street"]
    return list(dict.fromkeys([*partition, *entity]))


def check_partition(text: str, c: dict | None = None, tool: str | None = None) -> None:
    """Reject unsupported requests before delegation and check proposed parameters before reading."""
    expected = requested_partition(text)
    if not expected and (c is None or "partition_by" not in c):
        return
    if expected == ["date"] and _RANK_ENTITY.search(text) and _BY_DISTRICT.search(text):
        raise UnsupportedGoal("暂时只支持按日或按区单独排名，无法同时按日和按区取榜单。")
    limit = extract_top_n(_PRIOR_DAYS.sub("", text), limit=None)
    if limit is not None and not 1 <= limit <= MAX_TOP_N:
        raise UnsupportedGoal(f"请求每组 {limit} 名超出范围，请选择每组 1 至 {MAX_TOP_N} 名。")
    if c is None:
        return
    partition = c.get("partition_by")
    if partition not in (["date"], ["district"]) or (expected and expected != partition):
        raise ValueError(f"分组排名需要 partition_by={expected or '单列日期或行政区数组'}，不能合并成全局榜。")
    if tool != "query_standard_metric" or c.get("intent") != "ranking":
        raise ValueError("分组排名须使用 query_standard_metric，intent 填 ranking。")
    supplied = c.get("top_n", limit or 1)
    if type(supplied) is not int or not 1 <= supplied <= MAX_TOP_N or (limit and limit != supplied):
        raise ValueError(f"top_n 必须与原问每组名次数一致，每组限 1 至 {MAX_TOP_N} 名。")
    _check_direction(c.get("direction", "DESC"), text)
    if expected and len(set(_RANK_ENTITY.findall(text))) <= 1:
        keys = partition_groups(text, expected)
        groups = c.get("group_by")
        if not isinstance(groups, list) or len(groups) != len(keys) or any(k not in groups for k in keys):
            raise ValueError(f"原问的分组排名要求 group_by={keys}，包含分区列及完整的排名对象标识。")


def _bounded(value: Any, maximum: int, key: str) -> int:
    if not re.fullmatch(r"\d{1,3}", str(value)) or not 1 <= int(value) <= maximum:
        raise ValueError(f"{key} 必须是 1 至 {maximum} 的整数。")
    return int(value)


def _slot_window(value: Any) -> tuple[int, int]:
    endpoints = re.split(_RANGE_SEPARATOR, value.strip()) if isinstance(value, str) else value
    if not isinstance(endpoints, (list, tuple)) or len(endpoints) != 2:
        raise ValueError("时间区间必须包含起止时段。")
    if all(isinstance(v, str) and re.fullmatch(_CLOCK, v) for v in endpoints):
        start, end = (tuple(map(int, re.split("[:：]", v))) for v in endpoints)
        if start > end:
            raise ValueError("同日开始时间不能晚于结束时间。")
        # Reuse the lexicon's end-of-hour convention (17:00–20:00 covers slots 69..80).
        parsed = extract_slots("-".join(endpoints)).slot_window
        if not parsed:
            raise ValueError("时间区间超出全天 96 个时段。")
        return parsed
    first, last = (_bounded(v, 96, "时段") for v in endpoints)
    if first > last:
        raise ValueError("起始时段不能晚于结束时段。")
    return first, last


def _fault_conditions(c: dict[str, Any]) -> None:
    allowed = {"date", "days", "slot_window", "fault_slot_from", "fault_slot_to", "metric",
               "baseline_start", "baseline_end", "source", "require_hive", "city",
               "district", "street", "grid_id"}
    if c.keys() - allowed or c.get("metric", "charge_load_kw") != "charge_load_kw":
        raise ValueError("该诊断仅支持指定日期和时段的充电负荷与网侧缺测，未扩大范围查询。")
    first, last = _slot_window(c.get("slot_window", [c.get("fault_slot_from", 69), c.get("fault_slot_to", 80)]))
    if (first, last) != (c.get("fault_slot_from", first), c.get("fault_slot_to", last)):
        raise ValueError("诊断时段与原问不一致。")
    target = date.fromisoformat(c.setdefault("date", VALID_DATE_MAX))
    if "baseline_start" in c or "baseline_end" in c:
        if not ("baseline_start" in c and "baseline_end" in c):
            raise ValueError("历史基准需要完整的起止日期。")
        start, end = (date.fromisoformat(c[k]) for k in ("baseline_start", "baseline_end"))
        if not start <= end < target:
            raise ValueError("历史基准必须早于目标日，且起止日期有序。")
        if "days" in c and (end != target - timedelta(days=1) or (target - start).days != c["days"]):
            raise ValueError("基准日期与用户要求的比较天数不一致。")
    else:
        available = (target - date.fromisoformat(VALID_DATE_MIN)).days
        days = c.get("days", min(5, available))
        if not 1 <= days <= available:
            raise OutsideCoverage("目标日前的同期数据不足，无法覆盖要求的比较天数。")
        start, end = target - timedelta(days=days), target - timedelta(days=1)
    c.update(slot_window=(first, last), baseline_start=start.isoformat(), baseline_end=end.isoformat())


_SOURCE_NAME = r"(?<![a-z_])(?:mysql|hive|hbase)(?![a-z_])"
_SOURCE_GROUP = re.compile(rf"{_SOURCE_NAME}(?:\s*(?:、|和|或|以及|/|及|与)\s*{_SOURCE_NAME})*", re.I)
_SOURCE_VERB = r"(?:再|走|选|使用|用|通过|从|查询|查|检索|读取|访问|依赖|读|取|采用|调用|选择|接入|连接?|指定|换成?|切换到|改成|指定为)"
_NEGATIVE_SOURCE = re.compile(
    r"(?:不要|别|不|禁止|禁用|拒绝|避免|排除|跳过|无需|不用|不得|不许|不必|不能|除)"
    rf"(?:{_SOURCE_VERB}|\s)*$"
)
_NEGATIVE_SUFFIX = re.compile(r"^(?:都)?(?:不要(?:查询|查|用|访问)|不用|禁用|除外|不允许|禁止|不可用|不能用)")
_PREFER_SOURCE = re.compile(rf"(?:优先|首选|尽量|最好|先)(?:{_SOURCE_VERB}|\s)*$")
_REQUIRE_SOURCE = re.compile(rf"(?:{_SOURCE_VERB}|(?:数据)?源[为是：:]|仅限|只限)$")
_ABOUT_SOURCE = re.compile(r"(?:为什么|为何|如何|怎么|是否)[^，,。；;！？!?]*$")


def parse_source_policy(text: str, *, pair: bool = False) -> dict[str, Any]:
    """Read only explicit source constraints. A negation must never force a connection."""
    required, excluded, preferred = set(), set(), set()
    end = 0
    for match in _SOURCE_GROUP.finditer(text):
        prefix = negation_context(text[end:match.start()].strip())
        suffix = text[match.end():].lstrip()
        names = {s.lower() for s in re.findall(_SOURCE_NAME, match.group(), re.I)}
        end = match.end()
        if _NEGATIVE_SOURCE.search(prefix) or _NEGATIVE_SUFFIX.search(suffix):
            excluded.update(names)
        elif _ABOUT_SOURCE.search(prefix):
            continue
        elif _PREFER_SOURCE.search(prefix) or suffix.startswith("优先"):
            preferred.update(names)
        elif preferred and re.search("不行|不可用|失败|否则|回退|备选", prefix):
            continue
        elif (_REQUIRE_SOURCE.search(prefix) or re.match(r"^(?:来|中|里)?(?:查|读|取数|统计)", suffix)
              or text.strip() == match.group()):
            if pair and len(names) == 1 and re.search(rf"(?:只|仅)(?:限|允许|能|{_SOURCE_VERB}|\s)*$", prefix):
                raise ValueError("仅授权一个数据源无法执行双库对账。")
            required.update(names)
    if pair:
        if excluded.intersection({"mysql", "hive"}) or required - {"mysql", "hive"}:
            raise ValueError("双库核对与指定或排除来源冲突。")
        return {"required": None, "exclude": sorted(excluded | {"hbase"})}
    if len(required) > 1 or required & excluded:
        raise ValueError("指定的数据源相互冲突，请明确本次查询使用哪个数据源。")
    policy = {"required": next(iter(required), None), "exclude": sorted(excluded)}
    preferred -= excluded
    if not required and len(preferred) == 1:
        policy["preferred"] = preferred.pop()
    return policy


def realtime_point(text: str, slots: ExtractedSlots) -> str | None:
    """An explicit real-time channel stays real-time even with a date.
    Only unambiguous point measurements have a single equivalent tool.
    """
    if not any(word in text for word in ("实时", "最新", "刚结束")):
        return None
    if (slots.metric_ambiguous or slots.date_range or slots.slot_window or slots.compare_districts
            or slots.top_n or slots.threshold is not None or _PRIOR_DAYS.search(text)
            or any(w in text for w in ("历史", "同期", "同一时段", "曲线", "预测", "对比", "比较", "过去"))):
        return None
    if slots.metric in ("charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"):
        return slots.metric
    return None


def delegated_source(original: str, source: SourceConstraint, bound: SourceConstraint | None) -> SourceConstraint:
    """The host may confirm a different source while retaining the original objective."""
    if isinstance(bound, SourceConstraint):
        return bound
    policy = parse_source_policy(original)
    if policy["required"] and source.required not in (None, policy["required"]):
        raise ValueError("委派与原问指定的数据源不一致。")
    return SourceConstraint(
        required=policy["required"] or source.required,
        preferred=policy.get("preferred") or source.preferred,
        exclude=sorted(set(source.exclude).union(policy["exclude"])),
    )


def bind_direct_task(task: dict[str, Any], original: str) -> dict[str, Any]:
    """Adapt a standalone query to the same source fields used by delegated tasks."""
    hint = task.get("source_hint")
    required = task.get("required_source")
    if not required and hint in ("hive", "hbase", "mysql") and hint == task.get("inherited_source"):
        required = hint
    if not required and not task.get("original_question"):
        extra = task.get("extra_params") or {}
        if isinstance(extra, dict):
            required = next((s for s in ("hive", "hbase") if extra.get("require_" + s)), None)
    proposed = SourceConstraint(required=required, preferred=task.get("preferred_source"),
                                exclude=task.get("exclude_sources") or [])
    source = delegated_source(original, proposed, None)
    return {**task, "required_source": source.required, "preferred_source": source.preferred,
            "exclude_sources": source.exclude}


def _check_direction(direction: str | None, *texts: str) -> None:
    for text in texts:
        high = re.search("最高|最多|最大", text)
        low = re.search("最低|最少|最小", text)
        # A compound question can ask for both. The individual task must still
        # agree with any unambiguous direction in either the user or task text.
        if (direction == "ASC" and high and not low) or (direction == "DESC" and low and not high):
            raise ValueError("排名方向与查询要求不一致。")


def _series_interval(c: dict[str, Any], original: str, explicit_range: bool) -> None:
    """Resolve a dated comparison into one inclusive, bounded date/slot series."""
    if c.get("slot") is not None or c.get("top_n") or c.get("threshold") is not None:
        raise ValueError("多日分时曲线不支持单点、排名或阈值筛选。")
    anchor = c.get("date")
    days = c.pop("days", None)
    interval = c.get("date_range")
    if anchor and not explicit_range and _PRIOR_DAYS.search(original):
        if days:
            start = (date.fromisoformat(anchor) - timedelta(days=days)).isoformat()
            if interval and interval != [start, anchor]:
                raise ValueError("分时曲线的日期与比较天数不一致。")
            interval = c["date_range"] = [_date(start), anchor]
        if not interval or interval[-1] != anchor or interval[0] >= anchor:
            raise ValueError("同期比较区间必须包含目标日和此前的日期。")
        del c["date"]
    if not interval or c.get("date"):
        raise ValueError("多日分时曲线需要明确且一致的日期区间。")
    span = (date.fromisoformat(interval[1]) - date.fromisoformat(interval[0])).days
    if days and span != days:
        raise ValueError("分时曲线的日期与比较天数不一致。")
    first, last = c.get("slot_window", (1, 96))
    if (span + 1) * (last - first + 1) > 500:
        raise ValueError("分时曲线超过 500 行，请缩小日期或时段范围。")


# These labels only associate explicit conditions with a proposed action. They
# never select a tool, make a read, or decide whether a model should be used.
READ_DENIAL = re.compile(
    r"(?:先别|不要|不用|无需|禁止|别|停止|不再|不)\s*(?:再|重新?|去|另|新|额外|继续)*"
    r"(?:从\s*(?:数据库|库里?)\s*)?(?:查询|查(?!看|询)|读取|读(?!取)|取数|调库|访问数据|连(?:接)?(?:数据库|库))"
    r"(?!\s*(?:hbase|mysql|hive))", re.I)
_SUBJECTS = {
    "analyze_forecast_risk": re.compile(r"预测|盲测|风险|过载|排队"),
    "analyze_supply_gap": re.compile(r"供需|缺口|扩容|闲置"),
    "diagnose_fault_window": re.compile(r"故障|异常"),
    "compare_realtime_load": re.compile(r"实时|最新|同期"),
}


def subject(text):
    names = [name for name, pattern in _SUBJECTS.items() if pattern.search(text)]
    if "analyze_forecast_risk" in names and "compare_realtime_load" in names and "实时" not in text:
        names.remove("compare_realtime_load")  # A latest forecast still refers to the forecast channel.
    if len(names) == 1:
        return names[0]
    if not names and ("历史" in text or mentioned_metrics(text)):
        return "query_data"
    return None


def coordinates(slots):
    fields = dict(district=slots.district, street=slots.street, grid_id=slots.grid_id,
                  date=slots.data_date, slot=slots.slot, date_range=list(slots.date_range or ()),
                  slot_window=list(slots.slot_window or ()))
    return {k: v for k, v in fields.items() if v}


def clauses(original: str, street_cache=None):
    """Split named requests once. Only coordinated measures inherit a preceding scope."""
    named = mentioned_metrics(original)
    for sentence in re.split(r"[？?；;。！!+＋\n]|同时", original):
        if not sentence.strip():
            continue
        # Only cut between two named measures. Keep a date prefix, a street
        # like 共和新路街道, or a trailing pair of extrema with its measure.
        start, pieces = 0, []
        for sep in re.finditer(r"以及|[和与及、，,]", sentence):
            left = sentence[start:sep.start()].strip()
            right = sentence[sep.end():]
            a, b = subject(left), subject(right)
            before, after = extract_slots(left, street_cache=street_cache), extract_slots(right, street_cache=street_cache)
            independent = a and b and (a != b or a != "query_data")
            if not independent and not (before.metric in named and after.metric in named):
                if sep[0] not in "，," or not READ_DENIAL.search(sentence):
                    continue
            # Counting grids passing a cutoff is a reduction of the preceding
            # measure, not a second request for the total grid inventory.
            if (after.metric == "grid_count" and not (after.data_date or after.date_range)
                    and comparison_groups(sentence[start:])):
                continue
            street, _ = (street_cache or get_default_street_cache()).match_in_text(sentence[start:])
            if street and street in sentence[start:]:
                pos = sentence.index(street, start)
                if pos <= sep.start() < pos + len(street):
                    continue
            pieces.append(left)
            start = sep.end()
        pieces.append(sentence[start:].strip())
        prior = None
        for text in pieces:
            if not text:
                continue
            item = extract_slots(text, street_cache=street_cache)
            if (item.metric and prior and not (item.data_date or item.date_range or item.date_out_of_range)
                    and subject(prior[0]) == subject(text)):
                previous, anchor = prior
                item.data_date, item.date_range = anchor.data_date, anchor.date_range
                # A daily stock cannot inherit a 15-minute observation window.
                metric = get_metric(item.metric)
                if not item.time_explicit and metric and "dws_panel" in metric.table_exprs:
                    item.slot, item.slot_window, item.time_explicit = anchor.slot, anchor.slot_window, anchor.time_explicit
                if not (item.district or item.street or item.grid_id or item.street_candidates
                        or is_city_scope(text, item)):
                    item.district, item.street, item.grid_id = anchor.district, anchor.street, anchor.grid_id
                    item.street_candidates, item.compare_districts = anchor.street_candidates, anchor.compare_districts
                    if is_city_scope(previous, anchor):
                        text = "全市" + text
            if item.metric and (coordinates(item) or is_city_scope(text, item)):
                prior = text, item
            yield text, item


def scoped_sections(original: str, parts=None) -> list[tuple[str, ExtractedSlots]]:
    if re.search(r"若|如果|或|不[查要用看]|别[查看]|无需", negation_context(original)):
        return []
    result = []
    for text, item in clauses(original) if parts is None else parts:
        if not item.metric or not (coordinates(item) or is_city_scope(text, item)):
            continue
        # A list of IDs at the same historical instant is a set of
        # separate observations. Bind the read to exactly one member.
        grids = coordinated_grid_ids(text)
        if (len(grids) > 1 and item.data_date and item.slot and point_slots(text) in ((), (item.slot,))
                and item.metric in ("charge_load_kw", "veh_count", "charging_veh_count", "energy_kwh")
                and not re.search(r"预测|实时|最新|同期|合计|总计|总和|一共|加起来|合并|排除|除了", text)):
            result.extend((text, replace(item, grid_id=grid)) for grid in grids)
        else:
            result.append((text, item))
    return result


def _bind_excerpt(original: str, c: dict[str, Any], sections=None) -> tuple[str, ExtractedSlots]:
    """Keep independent subquestions separate. Never borrow another goal's date or scope."""
    scoped = scoped_sections(original) if sections is None else sections
    if len(scoped) > 1:
        candidates, exact = [], []
        area = {"district", "street", "grid_id"}
        requested = {k: c[k] for k in (*area, "date", "slot", "date_range", "slot_window") if c.get(k)}
        for part, item in scoped:
            if item.metric != c.get("metric"):
                continue
            if ("实时" in original and "历史" in original
                    and ("实时" in part) != (c.get("channel") == "realtime")):
                continue
            coords = coordinates(item)
            if is_city_scope(part, item) and not area.intersection(coords) and area.intersection(requested):
                continue
            if any(requested[k] != coords[k] for k in requested.keys() & coords.keys()):
                continue
            candidates.append((part, item))
            if requested == coords:
                exact.append((part, item))
        candidates = exact or candidates
        if len(candidates) > 1 and "threshold" in c:
            binding = (c.get("op"), c["threshold"])
            candidates = [(text, item) for text, item in candidates
                          if any(binding in g for g in comparison_groups(text))] or candidates
        if candidates and all(item == candidates[0][1] for _, item in candidates):
            return "；".join(text for text, _ in candidates), candidates[0][1]
        raise ValueError("无法将查询范围唯一对应到原问中的一项要求。")
    return original, extract_slots(original)


def _bind_user_conditions(task: dict[str, Any], c: dict[str, Any], put: Callable, sections) -> None:
    """Typed SQL actions are proposals. Check explicit user constraints before I/O."""
    original = str(task.get("original_question") or task.get("question") or "")
    if not original:
        return
    # Normalize before selecting a clause or an interval. An exact decimal
    # match wins, and a bare ratio never authorizes a percent conversion.
    if c.get("metric") in ("load_ratio", "missing_rate") and "threshold" in c:
        op, value = c.get("op"), c["threshold"]
        pairs = comparisons(original)
        if (op, value) not in pairs:
            for ratio in percentage_values(original):
                if (op, ratio) in pairs and math.isclose(value / 100, ratio):
                    c["threshold"] = ratio
                    break
    text, raw = _bind_excerpt(original, c, sections)
    check_partition(text, c, task["action"])
    if c.get("partition_by") == ["district"] and not raw.district and c.get("district"):
        raise ValueError("各区排名不能缩小到单个行政区。")
    if raw.date_out_of_range:
        raise OutsideCoverage("原问日期超出数据覆盖范围。")
    bound = coordinates(raw)
    if raw.compare_districts:
        bound.pop("district", None)
    for key, value in bound.items():
        put(key, raw.slot_window if key == "slot_window" else value)
    if raw.compare_districts:
        if c.get("district") and c["district"] not in raw.compare_districts:
            raise ValueError("查询地区不在原问比较范围内。")
        if not c.get("district"):
            put("compare_districts", raw.compare_districts)
    if is_city_scope(text, raw) and any(
        k in c for k in ("district", "street", "grid_id", "compare_districts")
    ):
        raise ValueError("全市查询不能缩小到单个地区或网格。")
    if len(raw.street_candidates) > 1 and not c.get("district"):
        raise ValueError("街镇重名，请补充所属行政区。")
    groups = comparison_groups(text)
    if groups:
        if len(groups) > 1 and "或" in text:
            # Equivalent spellings collapse, but a union cannot be answered by independent counts.
            left, right = text.split("或", 1)
            if set(comparison_groups(right)) - set(comparison_groups(left)):
                raise ValueError("请明确是分别计数，还是对满足任一条件的网格去重计数。")
        proposed = c.get("op"), c.get("threshold")
        choices = [g for g in groups if proposed in g]
        if len(groups) > 1 and not choices:
            raise ValueError("当前查询需要与原问中的一组比较符和阈值完全对应。")
        selected = choices[0] if choices else groups[0]
        if len(selected) > 1:
            if task.get("action") != "query_standard_metric" or (any(x is not None for x in proposed) and not choices):
                raise ValueError("区间边界与原问不一致，请按同一指标的上下界统计网格。")
            c["bounds"] = list(selected)
            c["op"], c["threshold"] = selected[0]
        else:
            op, value = selected[0]
            put("threshold", value)
            put("op", op)
        if raw.count_of == "grid_id":
            put("count_of", raw.count_of)
        c["threshold_scope"] = threshold_scope(text)
    elif ({"threshold", "op"} & c.keys()) - (task.get("extra_params") or {}).keys():
        raise ValueError("原问未指定比较条件，不能增加筛选阈值。")
    elif c.get("count_of") and not (raw.count_of or (task.get("extra_params") or {}).get("count_of")):
        raise ValueError("原问未请求计数，不能用对象数量替代指标。")
    if c.get("direction"):
        _check_direction(c["direction"], text)
    if c.get("intent") == "ranking" and raw.top_n and not _PRIOR_DAYS.search(text):
        put("top_n", raw.top_n)
    # A single metric may be one of several goals sharing these coordinates.
    counted = raw.metric == "grid_count" and c.get("count_of") == "grid_id" and "threshold" in c
    if raw.metric and c.get("metric") and raw.metric != c["metric"] and not raw.metric_ambiguous and not counted:
        if c["metric"] not in mentioned_metrics(text) and not (
            raw.metric == "peak_load_kw" and c["metric"] == "charge_load_kw"
            and c.get("group_by") in (["slot"], ["date", "slot"]) and c.get("direction") != "ASC"
        ):
            raise ValueError("查询指标 metric 与原问明确要求不一致。")


def reconcile(task: dict[str, Any], slots: ExtractedSlots, normalize_metric: Callable, sections=None) -> dict[str, Any]:
    """One validated set of business conditions, shared by all four tool strategies."""
    structured = task.get("business") or task.get("action")
    question = "" if structured else str(task.get("question") or "")
    original = "" if structured else str(task.get("original_question") or question)
    raw = extract_slots(original) if original != question else slots
    extra = task.get("extra_params")
    goal = task.get("goal") or (extra.get("goal") if isinstance(extra, dict) else "") or ""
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
            if key == "partition_by" and value not in (["date"], ["district"]):
                raise ValueError("partition_by 必须为 ['date'] 或 ['district']。")
            if value is None:
                continue
            if key == "data_date":
                key = "date"
            if key == "scope":
                if isinstance(value, str):
                    if value.lower() in CITY_NAMES:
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
                if isinstance(value, str) and value.lower() in CITY_NAMES:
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
                value = _groups(value, custom=task.get("action") == "submit_read_query")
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
            elif key == "slot_window" or (key == "slot" and (
                isinstance(value, (list, tuple)) or (isinstance(value, str) and re.search(_RANGE_SEPARATOR, value))
            )):
                key, value = "slot_window", _slot_window(value)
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
                if value not in ("=", "!=", ">", "<", ">=", "<="):
                    raise ValueError("阈值比较符无效。")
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

    if task.get("action") in ("query_standard_metric", "submit_read_query"):
        _bind_user_conditions(task, conditions, put, sections)
        # Resolve singletons after binding dates and grid IDs from either
        # the original question or the typed arguments. Preserve a NULL row.
        if (task["action"] == "query_standard_metric" and conditions.get("grid_id")
                and conditions.get("slot") and conditions.get("group_by") == ["grid_id"]
                and conditions.get("intent", "aggregate") == "aggregate"
                and {"op", "threshold", "count_of", "direction", "top_n"}.isdisjoint(conditions)):
            conditions.pop("group_by")
        # All 96 slots are the default. Use one SQL/cache key for both
        # representations of a day when reducing actual 15-minute readings.
        if (task["action"] == "query_standard_metric" and conditions.get("slot_window") == (1, 96)
                and conditions.get("metric") in ("veh_count", "energy_kwh", "charge_load_kw", "charging_veh_count")
                and conditions.get("intent") in ("aggregate", "ranking")
                and not extract_slots(task.get("original_question") or "").slot_window):
            conditions.pop("slot_window")
    elif not structured:
        check_partition(original, conditions, "query_standard_metric")
    if goal == "curve" and (conditions.get("date_range") or raw.date_range or slots.date_range):
        put("group_by", ["date", "slot"])
    series = (
        conditions.get("group_by") == ["date", "slot"]
        and conditions.get("slot") is None
        and conditions.get("intent") != "ranking"
        and "top_n" not in conditions
        and "direction" not in conditions
    )
    required = task.get("required_source")
    for text in (() if structured else {original, question}):
        if series or goal in FAULT_GOALS or goal in ("history", "details"):
            for n in _PRIOR_DAYS.findall(text):
                if n != "几":
                    put("days", _bounded(parse_chinese_or_arabic_int(n), 6, "days"))
        for n in re.findall(r"(?:slot\s*|第\s*(?=\d+\s*(?:个?时段|段)))(\d+)", text, re.I):
            _bounded(n, 96, "slot")
        for interval in re.findall(_CLOCK + _RANGE_SEPARATOR + _CLOCK, text):
            _slot_window(interval)
        for interval in re.findall(r"slot\s*(\d+" + _RANGE_SEPARATOR + r"\d+)", text, re.I):
            _slot_window(interval)
        for hour, minute in re.findall(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?!\d)", text):
            if int(hour) > 23 or int(minute) > 59:
                raise ValueError("时间超出全天 96 个时段。")
    hint = task.get("source_hint")
    if hint not in (None, "", "auto") and (structured or hint != "hbase" or required or not task.get("original_question")):
        put("source", hint)
    if conditions.get("require_hive"):
        put("source", "hive")
    if required:
        put("source", required)
    elif not structured and task.get("original_question"):
        conditions.pop("require_hbase", None)
        if goal not in FAULT_GOALS and conditions.get("source") == "hbase":
            conditions.pop("source")
    source = conditions.get("source") or "auto"
    if source not in _SOURCES:
        raise ValueError("请求的数据源不在授权范围内。")
    if source == "hbase" and (
        goal in ("history", "details", "forecast", "latest") or conditions.get("days")
        or re.search(r"同期|同一?时段|前\s*[0-9一二两三四五六七八九十]+\s*天", original + question)
    ):
        raise ValueError("HBase 仅支持街道曲线、街道日汇总与网格快照，不支持历史同期或实时与预测查询。")
    if source in {"mysql", "hive"} and goal in ("forecast", "latest"):
        raise ValueError("指定的离线数据源无法提供实时完整窗口或预测。")
    if source in {"realtime", "forecast"} and goal in ("history", "details", "curve", "street_daily", "grid_latest"):
        raise ValueError("指定来源不支持历史同期、街镇曲线或网格快照。")
    if (source == "forecast" and goal == "latest") or (source == "realtime" and goal == "forecast"):
        raise ValueError("实时窗口与预测不能互相替代。")
    window = task.get("window_ref") or {}
    if not isinstance(window, dict):
        raise ValueError("引用的时间窗口无效。")
    if "date" in window:
        _date(window["date"])
    if window.get("slot") is not None:
        _bounded(window["slot"], 96, "slot")
    if goal in ("history", "details", "coverage"):
        put("date", window.get("date"))
        put("slot", window.get("slot"))
    if goal in ("history", "details", "coverage", "forecast") and window.get("completed") is False:
        raise ValueError("不能引用尚未完成的实时窗口。")

    for parsed, text in (() if structured else ((raw, original), (slots, question))):
        if parsed.date_out_of_range:
            raise OutsideCoverage(f"请求日期 {parsed.date_out_of_range} 超出数据覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。")
        for key, value in coordinates(parsed).items():
            if key != "district" or not parsed.compare_districts:
                put(key, parsed.slot_window if key == "slot_window" else value)
        if parsed.compare_districts:
            put("compare_districts", parsed.compare_districts)
        if not goal or goal in ("single", "ranking", "aggregate", "filter", "compare", "time", "query", "curve"):
            # A task may query one of several explicitly requested metrics.
            # Check complete phrases so 日均车流量 cannot become 车流量.
            split_metric = parsed is raw and slots.metric and raw.metric != slots.metric and any(
                extract_slots(part).metric == slots.metric for part in re.split(r"[、，,；;和与及]", original)
            )
            if not split_metric:
                put("metric", parsed.metric)
            # A comparison period such as 前三日 is not a ranking limit.
            if series and parsed.top_n and _PRIOR_DAYS.search(text):
                put("top_n", extract_slots(_PRIOR_DAYS.sub("", text)).top_n)
            else:
                put("top_n", parsed.top_n)
            if parsed.threshold is not None:
                put("threshold", parsed.threshold)
                put("op", parsed.op)

    if "slot_window" in conditions:
        if "slot" in conditions:
            raise ValueError("查询不能同时指定单个时段和时间区间。")
        if goal and goal not in FAULT_GOALS and goal not in (
                "single", "ranking", "aggregate", "filter", "compare", "time", "query", "curve",
                "realtime_parity", "forecast_actual_parity"):
            raise ValueError("该查询不支持指定时间区间，请按历史分时数据查询，不能用最新单点代替。")
    if goal in FAULT_GOALS:
        _fault_conditions(conditions)
    if series:
        _series_interval(conditions, original, bool(raw.date_range))
    if goal in ("history", "details") and not (conditions.get("date") and conditions.get("slot")):
        raise ValueError("历史同期缺少可核验的基准日或时段。")
    if goal in ("history", "details") and "date_range" in conditions:
        # The same-slot template derives the range from the anchor. Accept an
        # additional explicit interval only if the generated bounds are identical.
        anchor = conditions["date"]
        start = date.fromisoformat(anchor) - timedelta(days=conditions.get("days", 5))
        if conditions.pop("date_range") != [start.isoformat(), anchor]:
            raise ValueError("历史同期区间与基准日及比较天数不一致。")
    if conditions.get("date_range"):
        start, end = conditions["date_range"]
        if start == end:
            # "9月1号到9月1号" is semantically one day.  Accept a matching
            # model-supplied date and normalize both representations instead
            # of treating the duplicate date as a range-to-day rewrite.
            if conditions.get("date") not in (None, start):
                raise ValueError("不能将日期区间改写为单日查询。")
            conditions["date"] = start
            conditions.pop("date_range", None)
    if conditions.get("date_range") and conditions.get("date"):
        raise ValueError("不能将日期区间改写为单日查询。")
    interval = conditions.get("date_range")
    if (not structured and interval and interval[0] != interval[1] and not raw.date_range and not raw.data_date
            and (conditions.get("intent") == "ranking" or conditions.get("top_n")
                 or re.search("排名|排行|最高|最低|最多|最少|最大|最小", original))
            and not _PERIOD.search(original) and task.get("inherited_date_range") != interval):
        raise ValueError("原问未指定多日排名，也没有可继承的对应日期区间。请按 context_date 查询单日榜单。")
    if goal not in FAULT_GOALS and conditions.keys() & {"fault_slot_from", "fault_slot_to", "baseline_start", "baseline_end"}:
        raise ValueError("当前查询类型不支持负荷诊断窗口或历史基准条件。")
    if "street" in conditions:
        conditions["district"], _ = _street_key(conditions.get("district"), conditions["street"])
    if "grid_id" in conditions and not re.fullmatch(r"\d+_\d+", str(conditions["grid_id"])):
        raise ValueError("网格编号格式无效。")
    if len(raw.street_candidates) > 1 and not conditions.get("street"):
        raise ValueError("街镇重名，请补充所属行政区。")
    if conditions.pop("city", False) and any(k in conditions for k in ("district", "street", "grid_id")):
        raise ValueError("全市范围与地区条件冲突。")
    if is_city_scope(original, raw) and any(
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
    if "threshold" in conditions and conditions.get("count_of") == "grid_id" and conditions.get("metric") == "grid_count":
        raise ValueError("请指定筛选网格的业务指标，网格数本身不能作为逐网格筛选值。")
    if "threshold" in conditions and "op" not in conditions:
        raise ValueError("阈值缺少比较符。")
    if "op" in conditions and "threshold" not in conditions:
        raise ValueError("缺少比较阈值。")
    if "threshold" in conditions and "threshold_scope" not in conditions:
        conditions["threshold_scope"] = threshold_scope(str(task.get("original_question") or task.get("question") or ""))
    return conditions


def standard_spec(c: dict[str, Any], default_date: str) -> QuerySpec:
    """Compile a typed action. Never infer filters or intent from rewritten user text."""
    metric = c["metric"]
    groups = c.get("group_by", [])
    if c.get("slot") is not None and c.get("date") and groups in (["slot"], ["date", "slot"]):
        # A single dated point can carry explicit display dimensions.
        groups = []
        c = {**c, "group_by": [], "intent": "aggregate"}
    filters = [FilterSpec(field=key, value=c[key]) for key in ("district", "street", "grid_id") if key in c]
    compare = c.get("compare_districts", [])
    count = c.get("count_of")
    if count and (count != "grid_id" or "threshold" not in c):
        raise ValueError("计数口径不完整")
    if compare:
        if filters or "threshold" in c:
            raise ValueError("不能混用范围与比较条件")
        groups = groups or ["district"]
    if "threshold" in c:
        if not count or groups not in ([], ["grid_id"], ["district"], ["district", "street"]):
            raise ValueError("当前阈值仅支持统计满足条件的网格数")
        if groups == ["grid_id"]:
            groups = []
    if c.get("intent") == "time" and not groups and c.get("slot") is None:
        groups = ["date"] if "date_range" in c else ["slot"]
    if groups == ["slot"] and c.get("slot") is not None:
        raise ValueError("分时序列不能指定单个时段")
    if "direction" in c and c.get("intent") not in ("time", "ranking") and "top_n" not in c:
        raise ValueError("排序需要明确排名条件")
    static = metric in {"grid_count", "pile_count"} and not filters and not groups
    spec = QuerySpec(
        intent="filter" if count else "compare" if compare else "aggregate",
        metrics=["grid_count" if count else metric],
        filters=filters, group_by=groups, count_of=count,
        threshold_scope=c.get("threshold_scope", "row"),
        date=c.get("date", None if static else default_date), slot=c.get("slot"),
        compare_values=compare,
        measure_filters=[MeasureFilterSpec(metric=metric, op=op, value=value)
                         for op, value in c.get("bounds", [(c["op"], c["threshold"])])] if count else [],
    )
    if metric == "piled_grid_count" and not count:
        spec.measure_filters = [MeasureFilterSpec(metric="pile_count", op=">", value=0)]
        spec.count_of = "grid_id"
    return apply_conditions(spec, c, ExtractedSlots(slot_window=c.get("slot_window")), "")


def apply_conditions(spec: QuerySpec, conditions: dict[str, Any], slots: ExtractedSlots, question: str,
                     standalone: str = "") -> QuerySpec:
    """Complete the existing DSL without replacing any explicit filter."""
    groups = conditions.get("group_by") or spec.group_by
    if spec.measure_filters:
        spec.threshold_scope = conditions.get("threshold_scope") or threshold_scope(question)
    requested = conditions.get("intent")
    partition = conditions.get("partition_by")
    # A planner may paraphrase “哪天” as “最高的一天”. Fill only an omitted
    # dimension from the user question, preserving all explicit filters.
    if not conditions.get("group_by") and re.search(r"哪天|哪一天|哪日", question):
        groups = ["date"]
        if not conditions.get("date"):
            spec.date = None
    if spec.intent == "ranking" and (
        ("street" not in groups and re.search(r"街镇|车道|个街道|的街道", question))
        or (groups != ["district"] and re.search(r"个区|行政区|哪些区", question))
        or (groups != ["date"] and re.search(r"哪天|哪一天", question))
    ):
        raise ValueError("分组维度与原问不一致。")
    if slots.slot_window:
        if spec.slot is not None:
            raise ValueError("指定时段与时段区间冲突。")
        spec.filters.append(FilterSpec(field="slot", op="BETWEEN", value=slots.slot_window))
    if "date_range" in conditions:
        if groups == ["slot"]:
            groups = ["date", "slot"]
        range_grid_filter = (
            spec.intent == "filter"
            and spec.count_of == "grid_id"
            and not spec.compare_values
            and groups in ([], ["grid_id"], ["district"], ["district", "street"])
            and all(mf.metric in _DAILY_HEATMAP_METRICS for mf in spec.measure_filters)
        )
        supported_groups = ([], ["date"], ["date", "slot"], ["district"], ["district", "street"], ["grid_id"])
        if ((spec.measure_filters and not range_grid_filter) or spec.compare_values
                or not partition and groups not in supported_groups):
            raise ValueError("当前查询不支持该区间的筛选或分组。")
        spec.date = None
        spec.filters = [f for f in spec.filters if f.field != "date"]
        spec.filters.append(FilterSpec(field="date", op="BETWEEN", value=conditions["date_range"]))
        wants_slot_rank = (
            groups == ["date", "slot"]
            and (
                requested == "ranking"
                or spec.intent == "ranking"
                or "top_n" in conditions
                or "direction" in conditions
            )
        )
        asks_date_series = (
            not wants_slot_rank
            and (
                groups in (["date"], ["date", "slot"])
                or (not groups and re.search("哪天|哪一天|每天|逐日|按日", question))
            )
        )
        if asks_date_series and not partition:
            _check_direction(conditions.get("direction"), question, standalone)
            spec.group_by = ["date", "slot"] if groups == ["date", "slot"] else ["date"]
            spec.intent = "time"
            spec.order = OrderSpec(field="date", direction="ASC")
            spec.limit = None
            return spec
    if requested == "time" and groups == ["slot"] and "top_n" not in conditions and spec.intent == "ranking":
        # A complete series also answers peak/trough questions. Do not apply
        # the parser's inferred Top 1 to a requested time series.
        spec.intent = "time"
        spec.limit = None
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
        _check_direction(direction, question, standalone)
        spec.intent = "ranking"
        spec.limit = conditions.get("top_n", 1 if partition or groups == ["date"] and "哪" in question else spec.limit or 10)
        spec.order = OrderSpec(field=spec.metrics[0], direction=direction)
    elif groups == ["slot"]:
        spec.intent = "time"
        spec.order = OrderSpec(field="slot", direction="ASC")
    if partition:
        return QuerySpec.model_validate({**spec.model_dump(), "partition_by": partition})
    return spec
