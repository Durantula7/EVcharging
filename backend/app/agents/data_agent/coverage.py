"""Check proposed evidence bindings against actual receipts, without interpreting prose."""
from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import Field, TypeAdapter, model_validator

from app.agents.lexicon import extract_slots
from app.agents.conversation.delivery import DIRECTION, operations
from app.agents.runtime.execution import ClosedInput, Requirement
from app.agents.semantic.metrics import METRIC_REGISTRY, get_metric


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
_EXTREMA_RE = re.compile(r"最高|最低|最大|最小|最多|最少|排名|前\s*[一二三四五六七八九十\d]+|极值|首位|末位")
_DETAIL_LIST_RE = re.compile(r"列出|清单|明细|逐个|编号及其|各自负载率|网格编号|各自|具体名单")
_COUNT_RE = re.compile(r"数量|个数|几个|多少个|总数|共几")
_TOTAL_RE = re.compile(r"总量|合计|累计|总计|全天总")
_FILTER_RE = re.compile(r"超过|高于|低于|大于|小于|不低于|不超过|阈值|超阈值|[<>]=?")


def validated_checks(raw, requirements: list[Requirement]) -> list[Check]:
    ids = {item.id for item in requirements}
    if len(ids) != len(requirements) or not isinstance(raw, list) or len(raw) > 24:
        raise ValueError("要求编号重复或核验项格式无效。")
    checks = _CHECKS.validate_python(raw)
    if any(c.id not in ids for c in checks):
        raise ValueError("查询计划引用了未登记的要求编号。")
    deduped: list[Check] = []
    seen: set[tuple[str, str, str | None]] = set()
    for check in checks:
        key = (check.id, check.kind, check.field)
        if key not in seen:
            seen.add(key)
            deduped.append(check)
    return deduped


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
            complete_series = (
                not coverage.get("truncated")
                and (
                    spec.get("intent") in ("time", "compare")
                    or (bool(spec.get("group_by")) and len(rows) > 1)
                )
            )
            if not complete_series:
                return "unmet", "未执行已核验的排名"
            if (coverage.get("missing_dates") or coverage.get("missing_count")
                    or coverage.get("observed_rows") != coverage.get("expected_rows")):
                return "partial", "时序覆盖不完整"
        if spec.get("top_n", 0) > len(rows):
            return "partial", "排名对象数量不足"
    if check.kind in ("series", "total", "extrema"):
        if check.kind == "total" and not getattr(get_metric(field), "additive", False):
            return "unmet", "该指标不可按时段直接加总"
        is_time = spec.get("intent") == "time" or (len(rows) == 96 and all("slot" in r for r in rows))
        is_ranked_extrema = check.kind == "extrema" and (
            spec.get("intent") == "ranking" or (semantic.get("ranked_by") or {}).get("field") == field
        )
        if not is_time and not is_ranked_extrema:
            return "unmet", "缺少完整的时间序列"
        if (coverage.get("missing_dates") or coverage.get("missing_count")
                or coverage.get("observed_rows") != coverage.get("expected_rows")):
            return "partial", "时序覆盖不完整"
    if len(present) < len(rows):
        return "partial", "部分对象或时段没有有效读数"
    return "met", ""


def _infer_checks_when_omitted(items: list[dict], ev: dict) -> list[Check]:
    """Deterministically infer conservative checks only when the model omitted checks entirely."""
    if ev.get("status") != "ok" or not ev.get("rows"):
        return []
    ev_metric = str(ev.get("metric") or "")
    if not ev_metric:
        return []
    rows = ev["rows"]
    row_keys = set(rows[0].keys()) if isinstance(rows[0], dict) else set()
    semantic = ev.get("semantic") or {}
    spec = semantic.get("query_spec") or {}
    spec_metric = str(spec.get("metric") or "")
    dims = set(spec.get("group_by") or semantic.get("group_by") or [])
    metric_def = METRIC_REGISTRY.get(ev_metric)
    metric_label = metric_def.label if metric_def else ""

    inferred: list[Check] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        rid = item["id"]
        text = str(item.get("text") or "")
        # Never claim a 1-row scalar count satisfies a request for an entity-level detail list.
        if _DETAIL_LIST_RE.search(text) and len(rows) == 1 and "grid_id" not in row_keys and "street" not in row_keys:
            continue

        # Threshold-filtered grid count (intent=filter, count_of=grid_id, ev_metric=grid_count)
        if ev_metric == "grid_count" and spec.get("intent") == "filter" and spec.get("count_of") == "grid_id":
            if _COUNT_RE.search(text) and _FILTER_RE.search(text) and "对照" not in text:
                inferred.append(Check(id=rid, kind="metric", field="grid_count"))
            continue

        req_slots = extract_slots(text)
        # Region consistency guard: a receipt for District A cannot satisfy a requirement naming District B.
        ev_scope = ev.get("scope") or {}
        if req_slots.district:
            row_districts = {r.get("district") for r in rows if isinstance(r, dict) and r.get("district")}
            if ev_scope.get("district") and ev_scope["district"] != req_slots.district and req_slots.district not in row_districts:
                continue
            if not ev_scope.get("district") and row_districts and req_slots.district not in row_districts:
                continue
        if req_slots.street:
            row_streets = {r.get("street") for r in rows if isinstance(r, dict) and r.get("street")}
            if ev_scope.get("street") and ev_scope["street"] != req_slots.street and req_slots.street not in row_streets:
                continue
            if not ev_scope.get("street") and row_streets and req_slots.street not in row_streets:
                continue

        req_metric = req_slots.metric
        if req_metric and req_metric not in {ev_metric, spec_metric} and req_metric not in row_keys:
            continue
        if not req_metric and metric_label and metric_label not in text and ev_metric not in text:
            if not (_EXTREMA_RE.search(text) and (spec.get("intent") in ("time", "ranking") or dims)):
                continue

        if _TOTAL_RE.search(text) and (spec.get("intent") == "time" or "slot" in dims or "date" in dims):
            inferred.append(Check(id=rid, kind="total", field=ev_metric))
        elif _EXTREMA_RE.search(text):
            kind = "extrema" if spec.get("intent") == "time" else "ranking"
            inferred.append(Check(id=rid, kind=kind, field=ev_metric))
        elif spec.get("intent") == "time" or "date" in dims or "slot" in dims:
            inferred.append(Check(id=rid, kind="series", field=ev_metric))
        else:
            inferred.append(Check(id=rid, kind="metric", field=ev_metric))
    return inferred


def attach_coverage(items: list[dict], receipts: list[dict]) -> None:
    """One delegation can use several reads. Only attach a positive claim after checking its evidence."""
    explicit_per_receipt = [ev.pop("_checks", []) for ev in receipts]
    claimed = {check.id for checks in explicit_per_receipt for check in checks}
    unbound = [i for i in items if i["id"] not in claimed]
    outcomes = {}
    targets = {i["id"]: operations(i["text"]) for i in items}
    for ev, checks in zip(receipts, explicit_per_receipt, strict=True):
        effective = list(checks)
        if not checks:
            for candidate in _infer_checks_when_omitted(unbound, ev):
                spec = (ev.get("semantic") or {}).get("query_spec") or {}
                if spec.get("intent") == "ranking" and any(
                    op in DIRECTION and DIRECTION[op] != spec.get("direction") for op in targets[candidate.id]
                ):
                    continue
                effective.append(candidate)
        # Count distinct requirement IDs sharing the exact same (kind, field) on this single receipt.
        shared_ids: dict[tuple[str, str | None], set[str]] = {}
        for c in effective:
            shared_ids.setdefault((c.kind, c.field), set()).add(c.id)
        rows_count = len(ev.get("rows") or [])
        for check in effective:
            state, reason = _evaluate(check, ev)
            spec = (ev.get("semantic") or {}).get("query_spec") or {}
            if state == "met" and (ev.get("truncated") or ev.get("coverage", {}).get("truncated")):
                state, reason = "partial", "返回数据已截断"
            if state == "met" and spec.get("intent") == "ranking":
                for op in targets.get(check.id, ()):
                    if op in DIRECTION and DIRECTION[op] != spec.get("direction"):
                        state, reason = "unmet", "实际排序方向与该项要求不一致"
                    if op == "sum" and len(targets[check.id]) == 1:
                        state, reason = "unmet", "排名不能证明区间合计"
            if state == "met" and check.kind in ("metric", "ranking", "extrema", "grouped"):
                need = len(shared_ids[(check.kind, check.field)])
                if need > 1 and rows_count < need:
                    state, reason = "unmet", f"仅返回 {rows_count} 行，不足以同时满足 {need} 项独立要求"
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
