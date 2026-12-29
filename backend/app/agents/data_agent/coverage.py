"""Check proposed evidence bindings against actual receipts, without interpreting prose."""
from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, TypeAdapter, model_validator

from app.agents.runtime.execution import ClosedInput, Requirement
from app.agents.semantic.metrics import get_metric


class Check(ClosedInput):
    id: str = Field(min_length=1, max_length=48)
    kind: Literal["metric", "ordered_entities", "series", "extrema", "total", "ranking", "window", "column", "grouped"]
    field: str | None = Field(default=None, pattern=r"^[a-zA-Z_][a-zA-Z_0-9]{0,63}$")

    @model_validator(mode="after")
    def check_field(self):
        if self.kind in ("ordered_entities", "window"):
            if self.field is not None:
                raise ValueError("名单或窗口不接受指标名")
        elif not self.field:
            raise ValueError("缺少核验字段")
        return self


_CHECKS = TypeAdapter(list[Check])


def validated_checks(raw, requirements: list[Requirement]) -> list[Check]:
    ids = {item.id for item in requirements}
    if len(ids) != len(requirements) or not isinstance(raw, list) or len(raw) > 24:
        raise ValueError("要求编号重复或核验项格式无效。")
    checks = _CHECKS.validate_python(raw)
    if any(c.id not in ids for c in checks):
        raise ValueError("查询计划引用了未登记的要求编号。")
    if len({(c.kind, c.field) for c in checks}) != len(checks):
        raise ValueError("同一项证据不能重复用于不同的核验要求。")
    return checks


def _evaluate(check: Check, ev: dict) -> tuple[str, str]:
    if ev["status"] != "ok" or not ev["rows"]:
        return "unmet", ev.get("error") or "未取得可用记录"
    rows, field = ev["rows"], check.field
    semantic = ev.get("semantic") or {}
    spec = semantic.get("query_spec") or {}
    coverage = ev["coverage"]
    if check.kind == "ordered_entities":
        if spec.get("street_keys") and spec["street_keys"] == [[r.get("district"), r.get("street")] for r in rows]:
            return "met", ""
        if spec.get("compare_districts") and spec["compare_districts"] == [r.get("district") for r in rows]:
            return "met", ""
        return "unmet", "未证明结果与引用名单相同且顺序一致"
    if check.kind == "window":
        if ev.get("window") and not ev["window"].get("stale"):
            return "met", ""
        return "unmet", "缺少有效时间窗口"
    if check.kind == "grouped":
        dimensions = spec.get("group_by") or semantic.get("group_by") or []
        if field not in dimensions or any(r.get(field) is None for r in rows):
            return "unmet", "分组字段未在实际聚合结果中得到核验"
        return "met", ""
    aliases = semantic.get("aggregates") or {}
    if check.kind != "column" and ev.get("metric") != field and field not in aliases:
        return "unmet", "执行指标与要求不一致"
    if field == ev.get("metric") and len(aliases) == 1 and not any(field in row for row in rows):
        field = next(iter(aliases))
    values = [row.get(field) for row in rows]
    present = [v for v in values if v is not None and (not isinstance(v, float) or math.isfinite(v))]
    if not present:
        return "unmet", "没有取得要求的有效字段"
    if check.kind == "ranking":
        order = semantic.get("ranked_by") or {}
        if spec.get("intent") != "ranking" and order.get("field") != field:
            return "unmet", "未执行已核验的排名"
        if spec.get("top_n", 0) > len(rows):
            return "partial", "排名对象数量不足"
    if check.kind in ("series", "total", "extrema"):
        if check.kind == "total" and not getattr(get_metric(field), "additive", False):
            return "unmet", "该指标不可按时段直接加总"
        if spec.get("intent") != "time" and not (len(rows) == 96 and all("slot" in r for r in rows)):
            return "unmet", "缺少完整的时间序列"
        if (coverage.get("missing_dates") or coverage.get("missing_count")
                or coverage.get("observed_rows") != coverage.get("expected_rows")):
            return "partial", "时序覆盖不完整"
    if len(present) < len(rows):
        return "partial", "部分对象或时段没有有效读数"
    return "met", ""


def attach_coverage(items: list[dict], receipts: list[dict]) -> None:
    """One delegation can use several reads. Only attach a positive claim after checking its evidence."""
    outcomes = {}
    for ev in receipts:
        for check in ev.pop("_checks", []):
            state, reason = _evaluate(check, ev)
            outcomes.setdefault(check.id, []).append((state, reason, ev["evidence_id"]))
    ledger, unmet = [], []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        records = outcomes.get(item["id"], [])
        states = {row[0] for row in records}
        state = ("met" if states == {"met"} else
                 "partial" if states.intersection({"met", "partial"}) else "unmet")
        receipt = {"id": item["id"], "state": state,
                   "evidence_ids": list(dict.fromkeys(eid for status, _, eid in records if status != "unmet"))}
        if state != "met":
            reason = "，".join(dict.fromkeys(r for _, r, _ in records if r)) or "缺少可核验的结果"
            receipt["reason"] = reason
            unmet.append(f"{item.get('text', item['id'])}（{reason}）")
        ledger.append(receipt)
    partial = bool(unmet or any(ev.get("status") != "ok" for ev in receipts))
    for ev in receipts:
        ev["requirements"] = ledger
        ev["unmet"] = unmet
        gaps = ev.get("coverage", {}).get("missing_positions")
        ev["data_status"] = "partial" if ev["status"] == "ok" and (partial or gaps) else ev["status"]
