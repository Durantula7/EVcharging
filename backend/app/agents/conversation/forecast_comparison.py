"""Compare aggregate load errors only for two fully observed forecasts at one point."""
from __future__ import annotations

import math
import re
from decimal import Decimal

from app.agents.lexicon import point_slots


def forecast_mode_edit(history, slots) -> dict:
    """An experiment is independent of the observation time. Bind only an
    unambiguous mode edit to a visible, verified point from the previous turn."""
    if not history.visible(history.focus) or not history.question:
        return {}
    text = history.question
    if ("盲测" in text) == ("滚动" in text):
        return {}
    previous = history.index[history.focus]
    conditions, window = previous["conditions"], previous["window"]
    if (previous["tool"] != "analyze_forecast_risk" or previous["status"] != "ok"
            or conditions.get("method") != "series" or not window.get("slot")):
        return {}
    if (slots.date_range or slots.slot_window
            or (not slots.slot and (slots.time_explicit or re.search(r"\d+\s*个时段", text)))
            or slots.data_date or slots.district or slots.street or slots.grid_id
            or any(term in text.replace("整日盲测", "") for term in ("全市", "全天", "全日", "整日", "曲线", "最新"))):
        return {}
    experiment = "blind" if "盲测" in text else "rolling"
    if experiment == window.get("experiment"):
        return {}
    scope = {key: conditions[key] for key in ("district", "street", "grid_id") if conditions.get(key)}
    scope["date"] = window["date"]
    points = point_slots(text)
    if points is None:
        return {}
    points = points or (window["slot"],)
    if len(points) == 1:
        scope["slot"] = points[0]
    return dict(experiment=experiment, scope=scope, points=points)


def asks_for_accuracy_comparison(question: str) -> bool:
    """A mode change or two values alone do not request a winner."""
    for clause in re.split(r"[，。！？,!?\n]", question):
        if re.search(r"不用|不要|无需|(?<!分)别|不必|不比较|不对比", clause):
            continue
        if re.search(r"更(?:精)?准|更接近实测|误差(?:更小|小些|相差)|(?:对比|比较).{0,8}(?:精度|准确性|误差)", clause):
            return True
    return False


def requested_point_comparison(question: str, refs: list[dict]) -> bool:
    """Leave daily scores, curves and other forecast tasks to normal verification."""
    if len(refs) != 2:
        return False
    modes = set()
    for ref in refs:
        facts = ref.get("facts") or {}
        context = facts.get("forecast_context") or {}
        if facts.get("primary_metric") != "predicted_kw" or not context.get("slot"):
            return False
        modes.add(context.get("experiment"))
    return modes == {"rolling", "blind"} and asks_for_accuracy_comparison(question)


def compare_forecast_errors(evidence: list[dict]) -> str | None:
    """Never infer equal grid sets from equal partial counts or compare unpaired totals."""
    if len(evidence) != 2:
        return None
    errors = {}
    point = None
    for ev in evidence:
        win, rows = ev.get("window") or {}, ev.get("rows") or []
        mode, day, slot = win.get("experiment"), win.get("date"), win.get("slot")
        if (ev.get("kind") != "forecast_series" or ev.get("status") != "ok"
                or ev.get("expected_source") != "forecast" or ev.get("mode") not in ("mock", "real")
                or ev.get("metric") != "predicted_kw" or ev.get("unit") != "kW"
                or ev.get("placeholder") or ev.get("truncated") or ev.get("baseline_note")
                or (ev.get("coverage") or {}).get("truncated")
                or mode not in ("rolling", "blind") or mode in errors or len(rows) != 1
                or not isinstance(ev.get("scope"), dict) or not day or type(slot) is not int
                or not 1 <= slot <= 96 or win.get("target_slots") != [slot] or win.get("target_date", day) != day):
            return None
        row = rows[0]
        count = row.get("valid_count")
        actual, pred = row.get("actual_kw"), row.get("paired_predicted_kw")
        if (row.get("placeholder") or row.get("quality") != "ok" or row.get("prediction_only_count")
                or type(count) is not int or count <= 0 or count != row.get("expected_count")
                or row.get("experiment", mode) != mode or row.get("slot") != slot
                or row.get("target_slot", slot) != slot or row.get("target_date", day) != day
                or row.get("date", day) != day or pred != row.get("predicted_kw")
                or not all(type(x) in (float, int) and math.isfinite(x) for x in (actual, pred))):
            return None
        basis = (ev["mode"], ev["scope"], day, slot, count, actual)
        if point is not None and basis != point:
            return None
        point = basis
        error = Decimal(str(pred)) - Decimal(str(actual))
        for key, value in (("error_kw", error), ("absolute_error_kw", abs(error))):
            if key in row and (type(row[key]) not in (float, int) or
                               not math.isclose(row[key], float(value), abs_tol=1e-8)):
                return None
        errors[mode] = abs(error)

    blind, rolling = errors["blind"], errors["rolling"]
    gap = abs(blind - rolling)
    verdict = ("两种模式同样准确" if not gap else
               "整日盲测更准" if blind < rolling else "滚动预测更准")
    return (f"仅看该时点，{verdict}。整日盲测的绝对误差为 {blind.normalize():f} kW，"
            f"滚动预测为 {rolling.normalize():f} kW，两者相差 {gap.normalize():f} kW。")
