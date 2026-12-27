"""Stage 1: Intent & slot understanding with precedence `current_input > explicit_context > parent_lineage`."""

from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, extract_slots
from app.agents.semantic.dimensions import get_default_street_cache, normalize_district
from app.agents.semantic.synonyms import COMPARE_CUES

_POINT_LOOKUP_CUES: tuple[str, ...] = (
    "点查",
    "hbase",
    "HBase",
    "最新快照",
    "网格最新",
    "街道曲线",
    "该街道",
    "这个街道",
    "该网格",
    "这个网格",
)

_REFINEMENT_CUES: tuple[str, ...] = (
    "改看",
    "换成",
    "改成",
    "再看",
    "只看",
    "呢",
)

_CITY_WIDE_CUES: tuple[str, ...] = (
    "全市",
    "上海市",
    "上海",
    "全上海",
)


def _slots_to_dict(s: ExtractedSlots) -> dict[str, Any]:
    return {
        "district": s.district,
        "street": s.street,
        "metric": s.metric,
        "slot": s.slot,
        "data_date": s.data_date,
        "threshold": s.threshold,
        "top_n": s.top_n,
        "grid_id": s.grid_id,
        "compare_districts": list(s.compare_districts),
        "date_out_of_range": s.date_out_of_range,
        "slot_window": list(s.slot_window) if s.slot_window else None,
        "time_explicit": s.time_explicit,
        "metric_ambiguous": s.metric_ambiguous,
        "street_candidates": list(s.street_candidates),
        "count_of": s.count_of,
        "op": s.op,
    }


def _normalize_context(ctx: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(ctx, dict):
        return {}
    out: dict[str, Any] = {}
    raw_dist = ctx.get("district") or ctx.get("focus")
    if isinstance(raw_dist, str) and raw_dist.strip():
        out["district"] = normalize_district(raw_dist.strip()) or raw_dist.strip()
    if isinstance(ctx.get("street"), str) and ctx["street"].strip():
        out["street"] = ctx["street"].strip()
    raw_grid = ctx.get("grid_id") or ctx.get("grid")
    if isinstance(raw_grid, str) and raw_grid.strip():
        out["grid_id"] = raw_grid.strip()
    if isinstance(ctx.get("date"), str) and ctx["date"].strip():
        d = ctx["date"].strip()
        if VALID_DATE_MIN <= d <= VALID_DATE_MAX:
            out["data_date"] = d
    raw_slot = ctx.get("slot")
    if isinstance(raw_slot, int) and 1 <= raw_slot <= 96:
        out["slot"] = raw_slot
    if isinstance(ctx.get("metric"), str) and ctx["metric"].strip():
        out["metric"] = ctx["metric"].strip()
    if isinstance(ctx.get("page"), str) and ctx["page"].strip():
        out["page"] = ctx["page"].strip()
    return out


async def understand_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    emit_step("understand", "running", detail="解析问题槽位与上下文继承")

    configurable = (config or {}).get("configurable") or {}
    ports = configurable.get("ports")
    street_cache = configurable.get("street_cache") or get_default_street_cache()
    if ports is not None and not street_cache.loaded_from_db:
        try:
            await street_cache.refresh(ports)
        except Exception:
            pass

    message = str(state.get("message") or "").strip()
    raw_context = state.get("context") or {}
    ctx_norm = _normalize_context(raw_context)
    inherited = dict(state.get("inherited") or {})
    expired_notice = bool(state.get("expired_notice", False))

    extracted = extract_slots(message, street_cache=street_cache)
    cur_dict = _slots_to_dict(extracted)

    # 1. Start from parent_lineage
    merged: dict[str, Any] = {
        "district": inherited.get("district"),
        "street": inherited.get("street"),
        "grid_id": inherited.get("grid_id"),
        "data_date": inherited.get("data_date"),
        "slot": inherited.get("slot"),
        "metric": None,
        "threshold": None,
        "top_n": None,
        "compare_districts": [],
        "date_out_of_range": None,
        "slot_window": None,
        "time_explicit": False,
        "metric_ambiguous": False,
        "street_candidates": [],
        "count_of": None,
        "op": None,
    }

    # 2. Apply explicit_context (clears old street/grid if context changes district)
    if ctx_norm.get("district"):
        if merged.get("district") and ctx_norm["district"] != merged["district"]:
            if not ctx_norm.get("street"):
                merged["street"] = None
            if not ctx_norm.get("grid_id"):
                merged["grid_id"] = None
        merged["district"] = ctx_norm["district"]
    if ctx_norm.get("street"):
        if merged.get("street") and ctx_norm["street"] != merged["street"] and not ctx_norm.get("grid_id"):
            merged["grid_id"] = None
        merged["street"] = ctx_norm["street"]
    if ctx_norm.get("grid_id"):
        merged["grid_id"] = ctx_norm["grid_id"]
    if ctx_norm.get("data_date"):
        merged["data_date"] = ctx_norm["data_date"]

    # 3. Apply current_input (highest precedence)
    mentions_city_wide = any(c in message for c in _CITY_WIDE_CUES)
    if mentions_city_wide and not cur_dict["district"] and not cur_dict["street"] and not cur_dict["grid_id"]:
        merged["district"] = None
        merged["street"] = None
        merged["grid_id"] = None

    if cur_dict["district"]:
        # District explicitly stated in current turn: clear stale street/grid unless also stated in current turn
        if not cur_dict["street"]:
            merged["street"] = None
        if not cur_dict["grid_id"]:
            merged["grid_id"] = None
        merged["district"] = cur_dict["district"]

    if cur_dict["street"]:
        if not cur_dict["grid_id"]:
            merged["grid_id"] = None
        merged["street"] = cur_dict["street"]

    if cur_dict["grid_id"]:
        merged["grid_id"] = cur_dict["grid_id"]

    if cur_dict["date_out_of_range"]:
        merged["date_out_of_range"] = cur_dict["date_out_of_range"]
        merged["data_date"] = None
    elif cur_dict["data_date"]:
        merged["data_date"] = cur_dict["data_date"]
    elif not merged.get("data_date"):
        merged["data_date"] = VALID_DATE_MAX

    # Slot precedence: current_input > explicit_context (only if current query doesn't specify daily/all-day)
    is_daily_or_ranking = any(
        k in message for k in ("日均", "日充电量", "每日", "全天", "前五", "前十", "对比", "最高", "最多", "哪一天", "哪天")
    )
    if cur_dict["slot"] is not None:
        merged["slot"] = cur_dict["slot"]
    elif cur_dict["slot_window"] is not None or cur_dict["time_explicit"] or is_daily_or_ranking:
        merged["slot"] = None
    elif ctx_norm.get("slot") is not None and any(k in message for k in ("同时段", "该时段", "这个时段", "此时")):
        merged["slot"] = ctx_norm["slot"]
    elif not inherited.get("slot"):
        # Do not force dashboard's background slot onto unrelated queries
        merged["slot"] = None

    # Metric & modifiers from current input (inherit metric only on explicit refinement cues)
    is_refinement = bool(inherited) and any(c in message for c in _REFINEMENT_CUES) and cur_dict["metric"] is None
    if cur_dict["metric"] is not None:
        merged["metric"] = cur_dict["metric"]
    elif is_refinement and inherited.get("metric"):
        merged["metric"] = inherited["metric"]
    else:
        merged["metric"] = None

    for key in (
        "threshold",
        "top_n",
        "compare_districts",
        "slot_window",
        "time_explicit",
        "metric_ambiguous",
        "street_candidates",
        "count_of",
        "op",
    ):
        merged[key] = cur_dict[key]

    # Ambiguity & candidate detection for clarify_gate
    ambiguous_load = bool(merged.get("metric_ambiguous"))
    duplicate_street = len(merged.get("street_candidates") or []) > 1 and not cur_dict["district"]

    # Point lookup missing street/grid (only when user explicitly asks for point lookup / street / grid without specifying target)
    asks_street_lookup = ("街道" in message and any(k in message for k in ("曲线", "点查", "负荷", "电量")) and "哪些街道" not in message and "前" not in message and "最高" not in message and "最多" not in message)
    asks_grid_lookup = any(k in message for k in ("网格最新", "最新快照", "该网格", "这个网格", "点查"))
    missing_lookup_scope = False
    if asks_grid_lookup and not merged.get("grid_id"):
        missing_lookup_scope = True
    elif asks_street_lookup and not merged.get("street") and not merged.get("grid_id"):
        # Do not trigger missing_lookup_scope if duplicate_street already caught it
        if not duplicate_street:
            missing_lookup_scope = True

    has_compare_cue = any(cue in message for cue in ("对比", "比较", "相比"))
    compare_too_few = bool(has_compare_cue and len(merged.get("compare_districts") or []) < 2 and len(cur_dict["compare_districts"]) < 2)
    # Comparing forecasts against observations does not require two districts.
    if any(k in message.casefold() for k in ("差多少", "实时", "最新窗口", "预测", "回测", "wape", "mae", "rmse")):
        compare_too_few = False

    blocking_reasons: list[str] = []
    if ambiguous_load:
        blocking_reasons.append("ambiguous_load")
    if duplicate_street:
        blocking_reasons.append("duplicate_street")
    if missing_lookup_scope:
        blocking_reasons.append("missing_lookup_scope")
    if compare_too_few:
        blocking_reasons.append("compare_too_few")

    candidates = {
        "ambiguous_load": ambiguous_load,
        "duplicate_street": duplicate_street,
        "missing_lookup_scope": missing_lookup_scope,
        "compare_too_few": compare_too_few,
        "blocking_reasons": blocking_reasons,
        "street_candidates": list(merged.get("street_candidates") or []),
        "compare_districts": list(merged.get("compare_districts") or []),
        "is_refinement": is_refinement,
    }

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    detail_parts = []
    if expired_notice:
        detail_parts.append("上下文已过期，已按当前请求与页面筛选恢复")
    if merged.get("district"):
        detail_parts.append(f"区={merged['district']}")
    if merged.get("street"):
        detail_parts.append(f"街道={merged['street']}")
    if merged.get("grid_id"):
        detail_parts.append(f"网格={merged['grid_id']}")
    if merged.get("data_date"):
        detail_parts.append(f"日期={merged['data_date']}")
    if merged.get("metric"):
        detail_parts.append(f"指标={merged['metric']}")
    if blocking_reasons:
        detail_parts.append(f"待澄清={','.join(blocking_reasons)}")

    step_rec = emit_step("understand", "ok", elapsed_ms=elapsed_ms, detail="；".join(detail_parts) or "槽位解析完成")
    steps = upsert_step(state.get("steps"), step_rec)

    return {
        "slots": merged,
        "candidates": candidates,
        "steps": steps,
    }


__all__ = ["understand_node"]
