"""Deterministic local parsing for offline queries."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import (
    FilterSpec,
    MeasureFilterSpec,
    OrderSpec,
    QuerySpec,
    threshold_scope,
)
from app.agents.semantic.metrics import METRIC_REGISTRY

ParseStrategy = Literal["template", "fallback"]

_SPECIALIZED_CUES: tuple[str, ...] = (
    "为何异常",
    "为什么异常",
    "故障窗口",
    "数据缺测情况",
    "缺测情况",
    "最该扩容",
    "哪里扩容",
    "最新窗口",
    "最新完整窗口",
    "下一时段",
    "预测",
    "过载",
    "排队",
    "实时告警",
)

_RANKING_CUES: tuple[str, ...] = (
    "最多",
    "最高",
    "最大",
    "最低",
    "最少",
    "最小",
    "谷值",
    "低谷",
    "波谷",
    "排名",
    "排行",
    "榜单",
    "top",
    "TOP",
    "Top",
    "哪一天",
    "哪天",
    "哪个区",
    "哪些区",
    "哪个街道",
    "哪些街道",
    "哪些时段",
    "哪个时段",
    "哪一时段",
    "哪几个时段",
    "什么时段",
    "哪些时刻",
    "哪个时刻",
)

_SLOT_GROUP_CUES: tuple[str, ...] = (
    "几点",
    "何时",
    "什么时候",
    "哪些时段",
    "哪个时段",
    "哪一时段",
    "哪几个时段",
    "什么时段",
    "个时段",
    "哪些时刻",
    "哪个时刻",
    "按时段",
    "分时段",
)

_SPATIAL_RANK_TARGET_CUES: tuple[str, ...] = (
    "哪些区",
    "哪个区",
    "个区",
    "哪些街道",
    "哪个街道",
    "个街道",
    "哪些网格",
    "哪个网格",
    "个网格",
    "哪一天",
    "哪天",
)

_DISTRICT_RANK_CUES: tuple[str, ...] = (
    "各区",
    "各个区",
    "按区",
    "哪些区",
    "哪个区",
    "个区",
    "行政区",
)

_STREET_RANK_CUES: tuple[str, ...] = (
    "街镇",
    "乡镇",
    "各街道",
    "各个街道",
    "按街道",
    "哪些街道",
    "哪个街道",
    "个街道",
)

_GRID_RANK_CUES: tuple[str, ...] = (
    "各网格",
    "各个网格",
    "按网格",
    "哪些网格",
    "哪个网格",
    "个网格",
)

_DATE_RANK_CUES: tuple[str, ...] = (
    "哪一天",
    "哪天",
    "每天",
    "分日",
)

_ASC_CUES: tuple[str, ...] = ("最低", "最少", "最小", "谷值", "低谷", "波谷")

# Entity nouns recognized by deterministic ranking rules (longest-first).
_KNOWN_RANK_ENTITY_PREFIXES: tuple[str, ...] = (
    "行政区",
    "街道",
    "街镇",
    "乡镇",
    "网格",
    "时段",
    "时刻",
    "日期",
    "一天",
    "区",
    "镇",
    "乡",
    "格",
    "天",
    "日",
    "名",
    "位",
    "项",
    "条",
)

# Neutral grammatical continuations after TopN / superlative cues (not entity nouns).
_RANK_FILLER_PREFIXES: tuple[str, ...] = (
    "分别是",
    "分别",
    "有哪些",
    "是哪些",
    "是什么",
    "是哪个",
    "是哪",
    "多少",
    "排名",
    "排行",
    "榜单",
    "情况",
    "数据",
    "结果",
    "列表",
    "明细",
    "统计",
    "对比",
    "比较",
    "汇总",
    "按日",
    "按区",
    "按街道",
    "按",
    "各",
    "哪",
    "什么",
    "谁",
    "是",
    "有",
    "为",
    "在",
    "中",
    "里",
    "内",
    "的",
    "呢",
    "吗",
    "啊",
    "呀",
    "吧",
)

_RANK_ENTITY_TAIL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:top\s*[0-9]+|前\s*[一二两三四五六七八九十0-9]+)(?:\s*(?:个|条|家))?\s*(?:的)?\s*([\u4e00-\u9fffA-Za-z_]{1,8})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:最多|最高|最大|最低|最少|最小)的\s*(?:(?:[一二两三四五六七八九十0-9]+|几)\s*(?:个|条|家)?)?\s*([\u4e00-\u9fffA-Za-z_]{1,8})"
    ),
    re.compile(r"(?:哪个|哪些|哪几个)\s*([\u4e00-\u9fffA-Za-z_]{1,8})"),
)


def _has_unknown_ranking_entity(question: str) -> bool:
    """Detect typos or unsupported entity nouns immediately following ranking/topN cues.

    Examples that return True (lower rule confidence below 0.65):
    - "浦东新区充电量前五车道" ("车道")
    - "浦东新区充电量前五街到" ("街到")
    - "充电桩最多的运营商" ("运营商")
    - "哪个建成年份的充电桩总额定功率最大" ("建成年份")
    """
    for pat in _RANK_ENTITY_TAIL_PATTERNS:
        for match in pat.finditer(question):
            tail = (match.group(1) or "").strip()
            if not tail:
                continue
            if tail.startswith(_KNOWN_RANK_ENTITY_PREFIXES):
                continue
            if tail.startswith(_RANK_FILLER_PREFIXES):
                continue
            return True
    return False


@dataclass(frozen=True)
class ParseResult:
    """Result of parsing natural language + extracted slots into a certified `QuerySpec`."""

    spec: QuerySpec | None
    confidence: float
    strategy: ParseStrategy
    reason: str = ""


def _build_spatial_filters(slots: ExtractedSlots) -> list[FilterSpec]:
    filters: list[FilterSpec] = []
    if slots.grid_id:
        filters.append(FilterSpec(field="grid_id", op="=", value=slots.grid_id))
    elif slots.street:
        if slots.district:
            filters.append(FilterSpec(field="district", op="=", value=slots.district))
        filters.append(FilterSpec(field="street", op="=", value=slots.street))
    elif slots.district:
        filters.append(FilterSpec(field="district", op="=", value=slots.district))
    return filters


def parse_rule_based(
    question: str,
    slots: ExtractedSlots,
    *,
    default_date: str = "2026-09-07",
) -> tuple[QuerySpec | None, float]:
    """Deterministic rule parser returning `(QuerySpec | None, confidence)`."""
    q = (question or "").strip()
    if not q:
        return None, 0.0

    # Out-of-range dates, ambiguous metrics, or unresolved street names cannot be high-confidence template matches
    if slots.date_out_of_range:
        return None, 0.0
    if slots.metric_ambiguous:
        return None, 0.3
    if len(slots.street_candidates) > 1 and not slots.district:
        return None, 0.3

    # Defer specialized diagnostics / realtime / forecast questions to specialized routes
    if any(cue in q for cue in _SPECIALIZED_CUES):
        return None, 0.2

    # A requested interval must survive compilation. The card computes extrema
    # from the complete chronological series, never from a truncated Top 1.
    if slots.date_range and any(cue in q for cue in (*_DATE_RANK_CUES, "逐日", "按日")):
        metric = slots.metric or "energy_kwh"
        if metric not in METRIC_REGISTRY or slots.compare_districts or slots.threshold is not None:
            return None, 0.0
        return QuerySpec(
            intent="time",
            metrics=[metric],
            group_by=["date"],
            filters=[*_build_spatial_filters(slots), FilterSpec(field="date", op="BETWEEN", value=slots.date_range)],
            slot=slots.slot,
            order=OrderSpec(field="date", direction="ASC"),
        ), 0.96

    # 1. Compare intent (e.g. "对比浦东新区和杨浦区的充电桩数")
    if len(slots.compare_districts) >= 2:
        metric = slots.metric or "pile_count"
        if metric not in METRIC_REGISTRY:
            return None, 0.4
        spec = QuerySpec(
            intent="compare",
            metrics=[metric],
            group_by=["district"],
            date=slots.data_date or default_date,
            slot=slots.slot,
            compare_values=list(slots.compare_districts),
        )
        return spec, 0.94

    # 2. Has-pile grid count ("有多少个有桩网格？")
    if slots.metric == "piled_grid_count" and slots.threshold is None:
        spec = QuerySpec(
            intent="aggregate",
            metrics=["piled_grid_count"],
            group_by=["district"] if slots.district else [],
            filters=_build_spatial_filters(slots),
            measure_filters=[MeasureFilterSpec(metric="pile_count", op=">", value=0)],
            date=slots.data_date,
            count_of="grid_id",
        )
        return spec, 0.95

    # 3. Measure filter + count / filter ("负载率超过1%的网格有多少个？")
    if slots.threshold is not None and slots.op is not None and slots.metric:
        if slots.metric not in METRIC_REGISTRY:
            return None, 0.4
        is_grid_count = slots.count_of == "grid_id" or "网格" in q or "格数" in q
        target_metrics = ["grid_count"] if is_grid_count else [slots.metric]
        group_by = [] if is_grid_count else (["grid_id"] if "网格" in q else [])
        spec = QuerySpec(
            intent="filter",
            metrics=target_metrics,
            group_by=group_by,
            filters=_build_spatial_filters(slots),
            measure_filters=[
                MeasureFilterSpec(metric=slots.metric, op=slots.op, value=slots.threshold)  # type: ignore[arg-type]
            ],
            date=slots.data_date or default_date,
            slot=slots.slot,
            count_of="grid_id" if is_grid_count else slots.count_of,
            threshold_scope=threshold_scope(q),
        )
        if slots.date_range:
            spec.date = None
            spec.filters.append(FilterSpec(field="date", op="BETWEEN", value=slots.date_range))
        return spec, 0.93

    # 4. Ranking intent (TopN districts/streets/dates/slots)
    is_ranking = slots.top_n is not None or any(cue in q for cue in _RANKING_CUES)
    if is_ranking and slots.metric:
        if slots.metric not in METRIC_REGISTRY:
            return None, 0.4
        has_spatial_rank_target = any(k in q for k in _SPATIAL_RANK_TARGET_CUES)
        asks_slot_group = slots.slot is None and not has_spatial_rank_target and (
            any(k in q for k in _SLOT_GROUP_CUES)
            or (
                any(k in q for k in ("谷值", "低谷", "波谷"))
                and "时段" in q
            )
            or ("时段" in q and any(k in q for k in ("集中", "最低", "最高", "最多", "最少", "最大", "最小")))
        )
        asks_date_rank = any(k in q for k in _DATE_RANK_CUES)
        asks_district_rank = any(k in q for k in _DISTRICT_RANK_CUES)
        asks_street_rank = any(k in q for k in _STREET_RANK_CUES) or ("街道" in q and not slots.street)
        asks_grid_rank = any(k in q for k in _GRID_RANK_CUES) or (
            "网格" in q and not asks_street_rank and not asks_district_rank
        )
        single_district_scoped = bool(slots.district) and len(slots.compare_districts) < 2

        if asks_slot_group:
            group_by = ["slot"]
        elif asks_date_rank:
            group_by = ["date"]
        elif asks_grid_rank:
            group_by = ["grid_id"]
        elif asks_street_rank:
            group_by = ["district", "street"]
        elif slots.street:
            group_by = ["grid_id"]
        elif single_district_scoped and not asks_district_rank:
            # Never silently drop a single district filter and query all 16 districts.
            group_by = ["district", "street"]
        elif asks_district_rank or "区" in q:
            group_by = ["district"]
        else:
            group_by = ["district"]

        asc_cue = any(k in q for k in _ASC_CUES)
        desc_cue = any(k in q for k in ("最高", "最多", "最大", "峰值", "榜首"))
        if asc_cue and desc_cue:
            # Compound extreme request (both max and min) must not guess ASC.
            return None, 0.3
        direction = "ASC" if asc_cue else "DESC"
        if slots.top_n:
            limit = slots.top_n
        elif group_by == ["slot"] and any(k in q for k in ("哪些时段", "哪几个时段", "哪些时刻", "集中")):
            limit = 10
        elif group_by == ["slot"] and any(k in q for k in ("时段", "时刻")) and not any(
            k in q for k in ("哪些", "哪几", "前", "top", "TOP", "Top", "排名", "排行", "几个", "集中")
        ):
            limit = 1
        elif group_by == ["slot"] or any(k in q for k in ("哪一天", "哪天", "哪个", "哪一时段", "是什么")):
            limit = 1
        else:
            limit = 10

        filters = _build_spatial_filters(slots)
        date_val = None if group_by == ["date"] else (slots.data_date or default_date)
        if slots.date_range and group_by == ["slot"]:
            # Multi-day slot ranking preserves exact date alongside slot.
            group_by = ["date", "slot"]
            filters = [*filters, FilterSpec(field="date", op="BETWEEN", value=slots.date_range)]
            date_val = None

        spec = QuerySpec(
            intent="ranking",
            metrics=[slots.metric],
            group_by=group_by,
            filters=filters,
            date=date_val,
            slot=slots.slot,
            order=OrderSpec(field=slots.metric, direction=direction),
            limit=limit,
        )
        confidence = 0.55 if _has_unknown_ranking_entity(q) else 0.93
        return spec, confidence

    # 5. Time-slotted intent ("18点全市充电负荷是多少？")
    if slots.slot is not None or (
        slots.time_explicit
        and slots.metric in ("charge_load_kw", "veh_count", "charging_veh_count", "load_ratio", "missing_rate")
    ):
        metric = slots.metric or "charge_load_kw"
        if metric not in METRIC_REGISTRY:
            return None, 0.4
        group_by: list[str] = []
        if slots.slot is None:
            group_by = ["slot"]
        spec = QuerySpec(
            intent="time",
            metrics=[metric],
            group_by=group_by,
            filters=_build_spatial_filters(slots),
            date=slots.data_date or default_date,
            slot=slots.slot,
        )
        return spec, 0.92

    # 6. Aggregate intent ("上海市有多少根充电桩？", "杨浦区的日均负载率是多少？")
    if slots.metric:
        if slots.metric not in METRIC_REGISTRY:
            return None, 0.25
        filters = _build_spatial_filters(slots)
        agg_groups: list[str] = []
        if slots.grid_id:
            agg_groups = ["grid_id"]
        elif slots.street:
            agg_groups = ["district", "street"]
        elif slots.district:
            agg_groups = ["district"]

        # Static city-wide pile/grid count without explicit date uses dimension table
        static_city = (
            slots.metric in ("pile_count", "grid_count")
            and not filters
            and slots.data_date is None
            and slots.slot is None
        )
        spec = QuerySpec(
            intent="aggregate",
            metrics=[slots.metric],
            group_by=agg_groups,
            filters=filters,
            date=None if static_city else (slots.data_date or default_date),
            slot=slots.slot,
            count_of=slots.count_of,
        )
        return spec, 0.90

    return None, 0.25


def parse_to_queryspec(question: str, slots: ExtractedSlots, *, default_date: str = VALID_DATE_MAX) -> ParseResult:
    """Offline-only helper for golden compiler cases. Model calls are owned by the data agent."""
    if slots.date_out_of_range:
        return ParseResult(None, 0.0, "fallback", f"查询日期 {slots.date_out_of_range} 超出系统数据范围")
    spec, confidence = parse_rule_based(question, slots, default_date=default_date)
    if spec and confidence >= 0.7:
        try:
            compile_queryspec(spec, default_date=default_date)
        except (ValueError, KeyError):
            return ParseResult(None, 0.0, "fallback", "模板不能覆盖本次条件")
        return ParseResult(spec, confidence, "template")
    return ParseResult(spec, confidence, "fallback", "当前问题需进一步确认")


__all__ = ["parse_rule_based", "parse_to_queryspec"]
