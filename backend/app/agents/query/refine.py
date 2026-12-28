"""Resolve follow-ups against a validated parent query and stable entity keys."""
from __future__ import annotations

import re
from datetime import date, timedelta

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.semantic.dsl import FilterSpec, QuerySpec


def resolve_reference(message, explicit, inherited, parent):
    """Bind a named level only when its identity is unambiguous across the parent result."""
    if any(explicit.get(k) for k in ("district", "street", "grid_id")) or "全市" in message:
        return
    if "该区" in message or "这个区" in message:
        fields = ("district",)
    elif "该街道" in message or "这个街道" in message:
        fields = ("district", "street")
    else:
        return
    if all(inherited.get(k) for k in fields) and len(inherited.get("compare_districts") or []) < 2:
        explicit.update({k: inherited[k] for k in fields})
        return
    keys = {tuple(e.get(k) for k in fields) for e in parent.get("entities", [])}
    if len(keys) == 1 and all(next(iter(keys))):
        explicit.update(dict(zip(fields, next(iter(keys)), strict=True)))
    else:
        explicit["missing_level"] = fields[-1]


def refine_slots(message, explicit, slots, state, *, action=None):
    parent = state.get("parent_snapshot") or {}
    prior = parent.get("slots") or state.get("inherited") or {}
    relative = re.search("昨天|昨日|前一天|前天", message)
    if not explicit.get("data_date") and relative and not re.search("同期|同一?时段|同一?时间", message):
        base = date.fromisoformat(slots.get("data_date") or VALID_DATE_MAX)
        day = (base - timedelta(days=2 if relative[0] == "前天" else 1)).isoformat()
        if day < VALID_DATE_MIN:
            slots["date_out_of_range"] = day
        slots["data_date"] = day
    refer = any(word in message for word in ("它们", "这几个", "这些街道", "这些网格", "这些区", "原来那", "刚才那", "同一批"))
    refer |= action == "entities"
    refine = bool(prior) and (refer or action in ("replace", "clear") or
        (explicit.get("metric") == prior.get("metric") and re.search("换成|改成|改为|换到|改看", message)) or
        (not explicit.get("metric") and re.search(r"换成|改成|改为|换到|改看|昨天|前一天|呢[?？]?$|只看|全市|清空范围|不限地区|只比较", message)))
    if not refine or any(word in message for word in ("新话题", "重新开始", "另一个问题")):
        return False
    for key in ("metric", "threshold", "op", "count_of", "top_n", "slot", "district", "street", "grid_id", "data_date"):
        if key == "data_date" and relative:
            continue
        if explicit.get(key) is None and prior.get(key) is not None:
            slots[key] = prior[key]
    if explicit.get("district"):
        slots.update(district=explicit["district"], street=explicit.get("street"), grid_id=explicit.get("grid_id"))
    if any(word in message for word in ("全市", "清空范围", "不限地区")) or (
            action == "clear" and not any(explicit.get(k) for k in ("district", "street", "grid_id"))):
        slots.update(district=None, street=None, grid_id=None)
    if "全天" in message or "一天" in message and "前一天" not in message:
        slots["slot"] = None
    cleared = re.search("全市|清空范围|不限地区", message) or action == "clear"
    slots["lock_entities"] = bool((refer or prior.get("lock_entities")) and not cleared and not any(
        explicit.get(k) for k in ("district", "street", "grid_id")))
    return True


def refine_spec(state):
    slots = state.get("slots") or {}
    parent = state.get("parent_snapshot") or {}
    previous = parent.get("query_specs")
    if not previous or not slots.get("refine_spec"):
        return None
    spec = QuerySpec.model_validate(previous[0])
    if slots.get("metric") != (parent.get("slots") or {}).get("metric") and not slots.get("lock_entities"):
        return None
    if not slots.get("lock_entities"):
        spec.street_keys = []
        if spec.compare_values and (slots.get("district") or re.search("全市|清空范围|不限地区", state["message"])):
            return None
        # For a single aggregate these dimensions identified the old location.
        # A district or city total must not group by a street that was cleared.
        if spec.intent == "aggregate" and not spec.measure_filters and set(spec.group_by) <= {"district", "street", "grid_id"}:
            spec.group_by = (["grid_id"] if slots.get("grid_id") else ["district", "street"] if slots.get("street")
                             else ["district"] if slots.get("district") else [])
    spec.date = slots.get("data_date")
    spec.slot = slots.get("slot")
    spec.filters = [f for f in spec.filters if f.field not in ("district", "street", "grid_id", "date", "slot")]
    for field in ("district", "street", "grid_id"):
        if slots.get(field):
            spec.filters.append(FilterSpec(field=field, value=slots[field]))
    if spec.measure_filters and slots.get("threshold") is not None:
        spec.measure_filters[0].value = slots["threshold"]
        spec.measure_filters[0].op = slots.get("op") or spec.measure_filters[0].op
    if spec.intent == "ranking" and slots.get("top_n"):
        spec.limit = min(20, int(slots["top_n"]))
    if slots.get("lock_entities"):
        entities = parent.get("entities") or []
        if not entities or len(entities) > 20:
            raise ValueError("没有可锁定的实体，请先选择一项排名结果。")
        key = next((field for field in ("grid_id", "street", "district") if all(e.get(field) for e in entities)), None)
        if not key:
            raise ValueError("原结果没有完整的实体编号，无法固定样本。")
        if key == "street":
            if not all(e.get("district") for e in entities):
                raise ValueError("原街道缺少所属区，无法固定样本。")
            spec.street_keys = [(e["district"], e["street"]) for e in entities]
        else:
            spec.filters.append(FilterSpec(field=key, op="IN", value=[e[key] for e in entities]))
        spec.limit = len(entities)
        if slots.get("metric") and not spec.measure_filters:
            if spec.order and spec.order.field in spec.metrics:
                spec.order.field = slots["metric"]
            spec.metrics = [slots["metric"]]
    return spec
