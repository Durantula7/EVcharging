"""Project verified read metadata onto v2. Never infer a source from the answer."""
from __future__ import annotations

BADGES = {
    "waiting": "等待数据", "running": "实时流", "review": "回看",
    "stale": "断流", "completed": "回放已结束",
}


def _scope(location):
    if location.get("grid_id"):
        return "grid"
    if location.get("street"):
        return "street"
    if location.get("focus") or location.get("district"):
        return "district"
    return "city"


def annotate(card: dict, receipts: dict) -> dict:
    evidence = [e for e in receipts.values() if isinstance(e, dict) and e.get("actual_source") not in ("", None, "未执行")]
    window = card.get("window") or {}
    if card["status"] == "empty" and window.get("requested_slot") and "stream_state" in window:
        card.update(status="out_of_range", answer=(
            f"{window.get('requested_date') or ''} 第 {window['requested_slot']} 段没有已发布的完整实时数据，"
            "未改用其他窗口或历史统计。"))
    if not evidence:
        return card
    facts = card["facts"]
    if card["status"] != "ok":
        if any(e.get("expected_source") == "forecast" and (e.get("baseline_note")
                or (e.get("data_fallback") or {}).get("kind") == "forecast_baseline") for e in evidence):
            facts["data_fallback"] = {"kind":"forecast_baseline"}
        return card
    forecast = next((e for e in evidence if e.get("expected_source") == "forecast"
                     and e.get("kind") != "forecast_rules"), None)
    live = next((e for e in evidence if e.get("expected_source") == "realtime"), None)
    primary = forecast or live or evidence[0]
    window = {**card["window"], **(primary.get("window") or {})}
    coverage = primary.get("coverage") or {}
    source = primary.get("expected_source")
    if source not in {"mysql", "hive", "hbase", "realtime", "forecast"}:
        return card
    channel = source if source in ("forecast", "realtime") else "history"
    title = {"history":"历史离线数据", "forecast":"预测数据", "realtime":"实时数据"}[channel]
    # Use executed receipts only. The individual evidence items retain the
    # mapping of channel, scope and window to each physical source.
    tables = list(dict.fromkeys(t.strip() for e in evidence
                                for t in e["actual_source"].split(",") if t.strip()))
    mode = primary.get("mode")
    nature = mode if mode in ("replay", "mock", "placeholder") else (
        "live" if channel == "realtime" else channel)
    kind = window.get("window_kind")
    if not kind:
        kind = ("range" if window.get("date_range") or window.get("slot_window")
                else "window" if window.get("slot") or window.get("target_slot")
                else "day" if window.get("date") or window.get("target_date") else None)
    freshness = {"channel": channel, "badge": title, "data_mode": nature,
                 "source_tables": tables, "source_table": ", ".join(tables),
                 "is_realtime": channel == "realtime", "is_historical": channel == "history"}
    if kind:
        freshness["window_kind"] = kind
    experiment = None
    if channel == "realtime":
        state = window.get("stream_state")
        if state in BADGES:
            freshness.update(stream_state=state, stale=state == "stale", badge=BADGES[state])
        if window.get("live_state"):
            freshness["live_state"] = window["live_state"]
        if closing := window.get("finalization"):
            freshness["finalization"] = closing
            note = "收尾核对超时" if closing == "overdue" else "正在核对末窗"
            freshness["badge"] = ("回看 · " if state == "review" else "") + note
            card["limitations"].append(note + "，仅显示已落库窗口。")
        if window.get("run_id") is not None:
            freshness["run_id"] = window["run_id"]
    elif channel == "forecast":
        if primary.get("mode") == "placeholder" or primary.get("placeholder") or primary.get("baseline_note"):
            facts["data_fallback"] = {"kind":"forecast_baseline"}
        experiment = window.get("experiment") or coverage.get("experiment") or facts.get("model_experiment")
        if experiment in ("rolling","blind"):
            context = {"experiment":experiment, "scope":_scope(primary.get("scope") or {})}
            for key in ("model_name","batch_id","date","slot","origin_slot","target_slots","valid_count","expected_count",
                        "aggregation","paired_grids","expected_grids","paired_kw","full_total_kw"):
                value = window.get(key, coverage.get(key, facts.get(key)))
                if value is not None:
                    context[key] = value
            facts.update(model_experiment=experiment, forecast_context=context)
            freshness["badge"] = "整日盲测预测" if experiment == "blind" else "滚动预测"
        else:
            experiment = None
    facts["data_freshness"] = freshness
    for key in ("link","map_spec"):
        loc = card.get(key)
        if not loc:
            continue
        loc["scope"] = _scope(loc)
        if channel == "forecast":
            loc.update(experiment=experiment, page="forecast")
        elif channel == "realtime":
            loc["page"] = "realtime"
        if key == "link" and loc.get("slot") is None:
            loc["slot"] = 0
        if key == "link" and not loc["slot"] and window.get("date_range") and not facts.get("extreme_date"):
            loc["date_range"] = list(window["date_range"])
            loc["date"] = loc["date_range"][-1]
    if channel == "forecast" and experiment:
        if freshness["badge"] not in card["answer"]:
            card["answer"] = freshness["badge"] + " · " + card["answer"]
    if channel == "realtime" and freshness.get("stream_state"):
        card["answer"] = freshness["badge"] + " · " + card["answer"]
    if channel == "history" and card["window"].get("slot") and card.get("query_method") != "analysis":
        card["answer"] = title + " · " + card["answer"]
    return card
