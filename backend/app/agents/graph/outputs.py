"""Versioned, self-contained result projections shared by the stream and history."""
from __future__ import annotations

from typing import Any

from app.schemas.chat import ChatOutput

DISPLAY = ("answer", "chart", "chart_type", "table", "chart_spec", "link", "sql", "semantic",
           "sources", "trace", "checks", "follow_up_questions")
SCOPE = ("district", "street", "grid_id")


def single_output(state: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    route = state.get("route")
    result = {k: data[k] for k in DISPLAY if k in data}
    slots = state.get("slots") or {}
    facts = state.get("facts") or {}
    meta = state.get("query_meta") or {}
    window = {"date": facts.get("date") or slots.get("data_date"), "slot": facts.get("slot") or slots.get("slot")}
    window.update({k: facts[k] for k in ("window_start", "window_end", "target_date", "target_slots") if facts.get(k)})
    rows = (data.get("table") or {}).get("rows") or []
    status = "ok" if rows else "empty"
    if state.get("error") or state.get("meta_status") == "unavailable":
        status = "unavailable"
    if meta.get("status"):
        status = meta["status"]
    method = {"semantic": "semantic", "explore_sql": "model_sql", "playbook": "template"}.get(route, "lookup")
    title = (data.get("chart_spec") or {}).get("title") or {
        "lookup": "点查结果", "realtime": "实时统计", "forecast": "预测结果",
    }.get(route, "查询结果")
    evidence = []
    for i, source in enumerate(data.get("sources") or []):
        evidence.append(dict(
            evidence_id=f"query-{i+1}", task_id="query",
            expected_source=meta.get("expected_source") or source["source_type"],
            actual_source=source["name"], mode=source["mode"],
            scope={k: slots[k] for k in SCOPE if slots.get(k)}, window=window,
            coverage={"rows": len(rows), **meta.get("coverage", {})},
            unit=(data.get("chart_spec") or {}).get("unit") or "", rows_ref="main.table",
            error=(state.get("error") or {}).get("message") or "",
        ))
    return ChatOutput(**result, output_id="main", title=title, status=status, query_method=method,
                      facts=facts, window=window, evidence=evidence, evidence_ids=[e["evidence_id"] for e in evidence],
                      limitations=meta.get("limitations", [])).model_dump()


def snapshot(state: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Never infer a scope from the first map hit. Preserve compound business keys."""
    rows = (data.get("table") or {}).get("rows") or []
    entities = [{k: row[k] for k in SCOPE if row.get(k)} for row in rows]
    slots = {k: v for k, v in (state.get("slots") or {}).items() if v is not None and v != []}
    if slots.get("lock_entities"):
        entities = (state.get("parent_snapshot") or {}).get("entities") or entities
    return dict(slots=slots, query_specs=state.get("query_specs", []),
                entities=[e for e in entities if e][:500], **(state.get("snapshot") or {}))


def finish_single(state: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    data.update(parent_output_id=state.get("parent_output_id"), graph_version=state.get("graph_version", "v2"))
    if data["status"] == "answered" and data["trace"]:
        data.update(snapshot=snapshot(state, data), primary_output_id="main", outputs=[single_output(state, data)])
    return data
