"""Rule-first + LLM JSON-mode fallback QuerySpec parser (Owned by Role C)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots
from app.agents.llm import LLMClient, generate_json
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, normalize_district
from app.agents.semantic.dsl import (
    FilterSpec,
    MeasureFilterSpec,
    OrderSpec,
    QuerySpec,
)
from app.agents.semantic.metrics import METRIC_REGISTRY

ParseStrategy = Literal["template", "llm", "fallback"]

_PLAYBOOK_OR_REALTIME_CUES: tuple[str, ...] = (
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

_ASC_CUES: tuple[str, ...] = ("最低", "最少", "最小", "谷值", "低谷", "波谷")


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

    # Defer multi-step playbooks / realtime / forecast questions to specialized routes
    if any(cue in q for cue in _PLAYBOOK_OR_REALTIME_CUES):
        return None, 0.2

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
        )
        return spec, 0.93

    # 4. Ranking intent (TopN districts/streets/dates/slots)
    is_ranking = slots.top_n is not None or any(cue in q for cue in _RANKING_CUES)
    if is_ranking and slots.metric:
        has_spatial_rank_target = any(k in q for k in _SPATIAL_RANK_TARGET_CUES)
        asks_slot_group = slots.slot is None and not has_spatial_rank_target and (
            any(k in q for k in _SLOT_GROUP_CUES)
            or (
                any(k in q for k in ("谷值", "低谷", "波谷"))
                and "时段" in q
            )
            or ("时段" in q and any(k in q for k in ("集中", "最低", "最高", "最多", "最少", "最大", "最小")))
        )
        if asks_slot_group:
            group_by = ["slot"]
        elif "街道" in q or slots.street:
            group_by = ["district", "street"]
        elif any(k in q for k in ("哪一天", "哪天", "每天", "分日")):
            group_by = ["date"]
        elif "网格" in q:
            group_by = ["grid_id"]
        elif "区" in q or slots.district:
            group_by = ["district"]
        else:
            group_by = ["district"]

        direction = "ASC" if any(k in q for k in _ASC_CUES) else "DESC"
        if slots.top_n:
            limit = slots.top_n
        elif group_by == ["slot"] and any(k in q for k in ("哪些时段", "哪几个时段", "哪些时刻", "集中")):
            limit = 10
        elif any(k in q for k in ("哪一天", "哪天", "哪个", "哪一时段")):
            limit = 1
        else:
            limit = 10
        filters = (
            _build_spatial_filters(slots)
            if ("街道" in q or "网格" in q or group_by == ["slot"])
            else []
        )
        date_val = None if group_by == ["date"] else (slots.data_date or default_date)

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
        return spec, 0.93

    # 5. Time-slotted intent ("18点全市充电负荷是多少？")
    if slots.slot is not None or (
        slots.time_explicit
        and slots.metric in ("charge_load_kw", "veh_count", "charging_veh_count", "load_ratio", "missing_rate")
    ):
        metric = slots.metric or "charge_load_kw"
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


def _build_llm_system_prompt() -> str:
    metrics_desc = ", ".join(f"{k}({v.label}/{v.unit})" for k, v in METRIC_REGISTRY.items())
    districts_desc = ", ".join(SHANGHAI_DISTRICTS)
    return (
        "You convert Shanghai EV charging NL questions into a strict JSON QuerySpec object.\n"
        f"Valid intents: aggregate, ranking, filter, time, compare, navigate.\n"
        f"Valid metrics: {metrics_desc}.\n"
        f"Valid group_by/filter fields: date, slot, district, street, grid_id, group_key, pile_type.\n"
        f"Valid Shanghai districts: {districts_desc}.\n"
        f"Valid dates: {VALID_DATE_MIN} to {VALID_DATE_MAX}. Valid slot: integer 1..96.\n"
        "Return ONLY a JSON object matching QuerySpec fields: "
        "{intent, metrics, group_by, filters, measure_filters, date, slot, order, limit, count_of, compare_values}.\n"
        "Omit unused keys. metrics and group_by are arrays of field names. "
        "filters is an array of {field, op, value}; use [] for no filters. "
        "For city-wide questions omit district, street, grid_id and group_by. "
        "Do not use null for arrays. Use the supplied data_date unless asked for all dates. "
        'Example for the total installed charging units: {"intent":"aggregate","metrics":["pile_count"]}. '
        'If the request is unrelated to EV charging or cannot be represented, return {}.'
    )


def _matches_request(spec: QuerySpec, slots: ExtractedSlots) -> bool:
    """A proposed DSL expression must not replace approved filters or entity keys."""
    if spec.street_keys or spec.count_of not in (None, "grid_id", "pile_id"):
        return False
    if slots.count_of and slots.count_of != spec.count_of:
        return False
    if slots.metric and slots.metric not in spec.metrics and not any(
            flt.metric == slots.metric for flt in spec.measure_filters):
        return False
    if slots.top_n and spec.limit != slots.top_n:
        return False
    if slots.threshold is not None and not any(
            flt.metric == slots.metric and flt.op == slots.op and flt.value == slots.threshold
            for flt in spec.measure_filters):
        return False
    if spec.order and spec.order.field not in (*spec.metrics, *spec.group_by):
        return False
    compare = set(slots.compare_districts) if len(slots.compare_districts) >= 2 else set()
    if compare != set(spec.compare_values):
        return False
    for field in ("district", "street", "grid_id", "date", "slot"):
        expected = slots.data_date if field == "date" else getattr(slots, field)
        if field == "district" and compare:
            expected = None
        filters = [f for f in spec.filters if f.field == field]
        if any(f.op != "=" or f.value != expected or expected is None for f in filters):
            return False
        if field in ("date", "slot"):
            supplied = getattr(spec, field)
            if supplied is not None and supplied != expected and (field == "slot" or expected):
                return False
            if expected is not None:
                setattr(spec, field, expected)
        elif expected and not filters:
            spec.filters.append(FilterSpec(field=field, value=expected))
    return True


def _validate_llm_queryspec(raw: dict, slots: ExtractedSlots) -> QuerySpec | None:
    try:
        # Local JSON-mode models can serialize an absent optional list as null.
        # Only normalize unused grouping metadata; never discard a malformed filter.
        if raw.get("compare_values") is None:
            raw = {**raw, "compare_values": []}
        spec = QuerySpec.model_validate(raw)
    except Exception:
        return None

    if spec.date is not None and not (VALID_DATE_MIN <= spec.date <= VALID_DATE_MAX):
        return None

    # Normalize short district aliases if LLM emitted short names
    normalized_filters: list[FilterSpec] = []
    for flt in spec.filters:
        if flt.field == "district" and isinstance(flt.value, str):
            norm = normalize_district(flt.value)
            if norm is None:
                return None
            normalized_filters.append(FilterSpec(field="district", op=flt.op, value=norm))
        else:
            normalized_filters.append(flt)
    spec.filters = normalized_filters

    if spec.compare_values:
        norm_cmp: list[str] = []
        for v in spec.compare_values:
            norm = normalize_district(v)
            norm_cmp.append(norm or v)
        spec.compare_values = norm_cmp

    if not spec.metrics and not spec.count_of and not spec.measure_filters:
        return None
    if not _matches_request(spec, slots):
        return None

    try:
        compile_queryspec(spec)
    except Exception:
        return None

    return spec


async def parse_to_queryspec(
    question: str,
    slots: ExtractedSlots,
    *,
    llm_client: LLMClient | None = None,
    default_date: str = "2026-09-07",
) -> ParseResult:
    """Parse question to `QuerySpec`: rule path first, LLM JSON-mode if confidence < 0.7, else fallback."""
    rule_spec, confidence = parse_rule_based(question, slots, default_date=default_date)
    if rule_spec is not None and confidence >= 0.7:
        try:
            compile_queryspec(rule_spec, default_date=default_date)
            return ParseResult(spec=rule_spec, confidence=confidence, strategy="template")
        except Exception:
            pass

    if slots.date_out_of_range:
        return ParseResult(
            spec=None,
            confidence=0.0,
            strategy="fallback",
            reason=f"查询日期 {slots.date_out_of_range} 超出系统数据范围（仅支持 {VALID_DATE_MIN} 至 {VALID_DATE_MAX}）",
        )

    user_prompt = json.dumps(
        {
            "question": question,
            "extracted_slots": {
                "district": slots.district,
                "street": slots.street,
                "grid_id": slots.grid_id,
                "metric": slots.metric,
                "slot": slots.slot,
                "data_date": slots.data_date,
                "threshold": slots.threshold,
                "top_n": slots.top_n,
                "compare_districts": slots.compare_districts,
            },
        },
        ensure_ascii=False,
    )
    llm_raw = await generate_json(_build_llm_system_prompt(), user_prompt, client=llm_client, purpose="semantic")
    if llm_raw is not None:
        validated = _validate_llm_queryspec(llm_raw, slots)
        if validated is not None:
            return ParseResult(spec=validated, confidence=0.8, strategy="llm")

    return ParseResult(
        spec=rule_spec,
        confidence=confidence,
        strategy="fallback",
        reason="未使用模型或模型输出未通过受控 DSL 校验，按规则降级",
    )


__all__ = [
    "ParseResult",
    "ParseStrategy",
    "parse_rule_based",
    "parse_to_queryspec",
]
