"""Supervisor acceptance and deterministic, evidence-linked rendering for scheduled results."""
from __future__ import annotations

import math

from app.agents.chart import build_table_and_spec, legacy_chart, slot_to_time_label
from app.agents.graph.outputs import DISPLAY
from app.schemas.chat import ChatOutput, ChatTurnData, Evidence

LABELS = {
    "observed_count": ("有效网格", "个"), "common_count": ("共同网格", "个"),
    "grid_count": ("范围网格", "个"), "missing_count": ("缺测网格", "个"),
    "load_pct": ("预测负载率", "%"), "warning": ("过载判断", ""),
    "predicted_charge_load_kw": ("预测功率", "kW"),
}
COLUMNS = {key: dict(label=label, unit=unit, role="dimension" if key == "warning" else "measure")
           for key, (label, unit) in LABELS.items()}


def _verify(finding, evidence):
    """Check claims against independent totals, before any partial event reaches the user."""
    if set(finding["evidence_ids"]) != {e["evidence_id"] for e in evidence.values()}:
        return False
    if any(e["status"] != "ok" or e["unit"] != "kW" for e in evidence.values()):
        return False
    rows, facts = finding["rows"], finding["facts"]
    if not rows:
        return False
    if finding["method"] in ("compare", "common"):
        daily = sorted(evidence["history"]["rows"], key=lambda r: r["date"])
        if finding["method"] == "common":
            details = evidence["details"]["rows"]
            ids = set(facts["common_grid_ids"])
            daily_sets = [{r["grid_id"] for r in details if r["date"] == day["date"]
                           and not r["missing_power"] and r["charge_load_kw"] is not None} for day in daily]
            if not ids or ids != set.intersection(*daily_sets):
                return False
            powers = [sum(r["charge_load_kw"] for r in details if r["date"] == d["date"] and
                          r["grid_id"] in ids) for d in daily]
        else:
            powers = [d["charge_load_kw"] for d in daily]
        baseline = sum(powers[:-1]) / (len(powers) - 1)
        pct = None if not baseline else 100 * (powers[-1] / baseline - 1)
        return (len(rows) == len(daily) and all(row["date"] == day["date"] and
                math.isclose(row["charge_load_kw"], power, abs_tol=.001) for row, day, power in zip(rows, daily, powers))
                and math.isclose(facts["baseline_kw"], baseline, abs_tol=.001)
                and math.isclose(facts["current_kw"], powers[-1], abs_tol=.001)
                and (pct is None and facts["change_pct"] is None or pct is not None and
                     math.isclose(pct, facts["change_pct"], abs_tol=.005001)))
    if finding["method"] == "risk":
        cells = evidence["forecast"]["rows"]
        hits = {(r["target_slot"], r["grid_id"]) for r in cells if
                r.get("predicted_charge_load_kw", r.get("predicted_kw")) > r["capacity_kw"] * r["overload_threshold"]}
        return (len(rows) == len(cells) and len(hits) == facts["overload_count"] and
                hits == {(r["slot"], r["grid_id"]) for r in rows if r["warning"] == "过载"})
    if finding["method"] == "curve":
        return rows == evidence["curve"]["rows"]
    return facts["current_kw"] == evidence["latest"]["rows"][0]["charge_load_kw"]


def _describe(method, facts, window, scope):
    name = scope.get("grid_id") or scope.get("street") or scope.get("district") or "全市"
    if method == "curve":
        return f"{name} {window['date']} 全天充电负荷按 15 分钟展示，共 96 段。"
    start = slot_to_time_label(window["slot"])
    prefix = f"{name} {window['date']} {start}"
    if method == "current":
        return f"{prefix} 已完成窗口的实测负荷为 {facts['current_kw']:,.2f} kW。"
    if method == "risk":
        horizon = window["horizon"]
        count = facts["overload_count"]
        threshold = facts["threshold"] * 100
        period = f"第 {window['slot']} 段" if horizon == 1 else f"起的 {horizon} 个时段"
        result = f"{count} 个网格" if horizon == 1 else f"{count} 个网格时段"
        return (f"{prefix} {period}覆盖 {facts['grid_count']} 个网格，"
                f"预计有 {result}超过容量的 {threshold:g}%。")
    sample = f"固定 {facts['common_count']} 个共同网格" if method == "common" else "按各日有记录的网格合计"
    pct = facts["change_pct"]
    if pct is None:
        relative = f"相差 {facts['delta_kw']:+,.2f} kW，基线为零，无法计算变化率"
    elif facts["direction"] == "持平":
        relative = "持平"
    else:
        relative = f"{facts['direction']} {abs(pct):.2f}%"
    text = (f"{prefix}，{sample}，负荷为 {facts['current_kw']:,.2f} kW，"
            f"比前 {facts['days']} 天同期均值 {facts['baseline_kw']:,.2f} kW {relative}。")
    if method == "common" and facts["observed_direction"] != facts["direction"]:
        text += "与按各日观测汇总的方向不同，不能据此认定真实需求下降。"
    elif method == "compare" and len(set(facts["observed_counts"])) > 1:
        text += "各日有效网格数不同，缺测可能影响对比。"
    return text


def accept_output(task, finding, evidence, *, offline):
    method = finding.get("method") or task["goal"]
    status = finding["status"]
    if status == "ok" and not _verify(finding, evidence):
        status = "insufficient"
        finding = dict(error="发现与源记录无法相互验证，暂不展示结论。")
    scope = task["inputs"]["scope"]
    ref = evidence.get("forecast") or evidence.get("curve") or evidence.get("latest") or evidence.get("history") or {}
    window = ref.get("window") or {}
    if method == "risk" and not evidence.get("forecast"):
        window = {}
    refs = [Evidence.model_validate(e) for e in evidence.values()]
    sources = [dict(name=e["actual_source"], source_type=e["expected_source"], mode=e["mode"],
                    data_time=e.get("data_time")) for e in evidence.values() if e["actual_source"] != "未执行"]
    trace = [e["trace"] for e in evidence.values() if e.get("trace")]
    checks = [{"name": "scope_window_coverage", "passed": status == "ok",
               "detail": "范围、时段、单位和覆盖检查通过" if status == "ok" else finding.get("error", "证据不足")}]
    facts = finding.get("facts", {})
    limitations = list(finding.get("limitations", []))
    if offline:
        limitations.append("模型未参与本项解读，使用已校验的计算模板。")
    if evidence.get("latest", {}).get("window", {}).get("stale"):
        limitations.append("最新统计已过期，结果仅代表标注的历史窗口。")
    if any(e.mode == "replay" for e in refs):
        limitations.append("使用业务时间回放，不代表当前实况。")
    if any(e.mode == "mock" for e in refs) and any(e.mode != "mock" and e.actual_source != "未执行" for e in refs):
        limitations.append("本项混用了样例与已接入来源，仅供联调，不能用于实况判断。")
    output = dict(output_id=task["output_id"], title=task["summary"], status=status,
                  query_method="lookup" if method == "curve" else "analysis",
                  facts=facts, limitations=limitations, evidence=refs, window=window,
                  evidence_ids=[e.evidence_id for e in refs], sources=sources, trace=trace,
                  checks=checks, sql=next((t["sql"] for t in reversed(trace) if t.get("sql")), None))
    if status != "ok":
        return ChatOutput(**output, answer=finding["error"]).model_dump()
    checks.append(dict(name="recomputed", passed=True, detail="已根据原始证据复核本项结果"))
    answer = _describe(method, facts, window, scope)
    risk, compare = method == "risk", method in ("compare", "common")
    unit = "%" if risk else "kW"
    table, spec = build_table_and_spec(
        finding["rows"], title=task["summary"], unit=unit, metric_meta=COLUMNS,
        mark_hint="table" if risk else "kpi" if method == "current" else "line",
        highlights=[{"field": "charge_load_kw", "from": facts["baseline_kw"], "to": facts["baseline_kw"],
                     "label": f"前 {facts['days']} 天同期均值"}] if compare else [],
        x_field="grid_id" if risk else "date" if compare else "slot",
        y_field="load_pct" if risk else "charge_load_kw")
    chart_type, chart = legacy_chart(table, spec)
    link = dict(page="forecast" if risk else "history", focus=scope.get("district"),
                street=scope.get("street"), grid_id=scope.get("grid_id"), date=window["date"],
                slot=window.get("slot", 0), metric="charge_load_kw")
    formula = {"compare": "各日有效观测总和与前 N 日同期均值比较",
               "common": "按每日均有实测值的网格交集计算各日总和",
               "risk": "预测功率 > 额定容量 × 过载阈值"}.get(method, "按 15 分钟窗口汇总实测功率")
    semantic = dict(metrics=[dict(key="load_pct" if risk else "charge_load_kw", label=task["summary"],
                                  formula=formula, unit=unit)], filters={**scope, **window}, grain="15min",
                    tables=[e.actual_source for e in refs], playbook="realtime_risk", certified=True)
    follow = []
    if method == "compare":
        follow.append(f"只比较这 {facts['days'] + 1} 天都有记录的网格呢？")
    elif risk and window["horizon"] == 1:
        follow.append("同一窗口往后四个时段有过载风险吗？")
    return ChatOutput(**output, answer=answer, table=table, chart_spec=spec, chart_type=chart_type,
                      chart=chart, link=link, semantic=semantic, follow_up_questions=follow).model_dump()


def finish_plan(state, tasks, evidence, findings, outputs, steps, trace):
    ordered = [outputs[t["output_id"]] for t in tasks if t.get("output_id") and t["attempt"] == 1]
    primary = next((o for o in ordered if o["status"] == "ok"), ordered[0])
    active = [o for o in ordered if o["status"] == "ok"]
    fields = {k: primary[k] for k in DISPLAY}
    fields["answer"] = " ".join(o["answer"] if o["status"] == "ok" else
                                f"{o['title']}未完成。{o['answer']}" for o in ordered)
    sources = [dict(name=e["actual_source"], source_type=e["expected_source"], mode=e["mode"],
                    data_time=e.get("data_time")) for e in evidence.values() if e["actual_source"] != "未执行"]
    fields.update(sources=sources, trace=trace)
    modes = {e["mode"] for e in evidence.values()}
    mode = next((m for m in ("mock", "placeholder", "replay", "real") if m in modes), "real")
    latest = evidence.get("latest") or evidence.get("history") or {}
    window = latest.get("window", {})
    slots = {**state["slots"], "slot": window.get("slot"), "data_date": window.get("date", state["slots"].get("data_date"))}
    request = {k: state["window_request"][k] for k in ("days", "horizon", "source")}
    if state["window_request"].get("historical"):
        request["historical"] = True
    snapshot = dict(slots=slots, window_request=request, window_evidence=evidence)
    data = ChatTurnData(**fields, session_id=state["session_id"], turn_id=state["turn_id"], mode=state["mode"],
                        parent_turn_id=state.get("parent_turn_id"), parent_output_id=state.get("parent_output_id"),
                        graph_version="v2", intent="multi_source", status="answered", steps=steps, plan=tasks,
                        snapshot=snapshot, primary_output_id=primary["output_id"], outputs=ordered)
    status = "unavailable" if not active else "partial" if len(active) < len(ordered) else "ok"
    if window.get("stale") and status == "ok":
        status = "stale"
    return dict(data=data.model_dump(), outputs=ordered, evidence=evidence, findings=findings, snapshot=snapshot,
                steps=steps, tasks=tasks, trace=trace, plan=tasks, sources=sources, meta_status=status, meta_mode=mode,
                stale=bool(window.get("stale")), placeholder="placeholder" in modes, data_time=window.get("window_end"))
