"""Compare observed 15-minute loads using only the supplied, dated evidence."""
from __future__ import annotations

from datetime import date, timedelta
from math import fsum

from app.agents.formatting import display_decimal
from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify, safe_float, slot_to_time_label,
)
from app.agents.analysis.registry import BaseAnalysisOperator


def _day(raw):
    if not raw:
        raise ValueError("曲线缺少日期，不能按时段对齐。")
    try:
        return date.fromisoformat(str(raw)).isoformat()
    except ValueError as exc:
        raise ValueError("曲线日期格式不正确。") from exc


def _bounds(pair):
    if (not isinstance(pair, (list, tuple)) or len(pair) != 2
            or any(type(i) is not int for i in pair) or not 1 <= pair[0] <= pair[1] <= 96):
        raise ValueError("曲线起止时段必须为 1 至 96 之间的整数并按时间排列。")
    return tuple(pair)


def curve_reading(row: dict) -> tuple[float | None, int | None]:
    """Return observed kW and the reported count of missing grids (None when unknown)."""
    if row.get("unit") not in (None, "", "kW"):
        raise ValueError("曲线行的负荷单位必须为 kW。")
    value = safe_float(row.get("charge_load_kw"))
    if row.get("charge_load_kw") is not None and (value is None or value < 0):
        raise ValueError("充电负荷必须为有限非负数。")
    counts = {}
    for key in ("grid_count", "observed_count", "missing_count"):
        if row.get(key) is not None:
            number = safe_float(row[key])
            if number is None or not number.is_integer() or number < 0:
                raise ValueError("网格覆盖数量无效。")
            counts[key] = int(number)
    total, observed, missing = (counts.get(k) for k in ("grid_count", "observed_count", "missing_count"))
    if total is not None:
        if observed is not None and missing is None:
            missing = total - observed
        if (missing is not None and (not 0 <= missing <= total
                                     or observed is not None and observed + missing != total)):
            raise ValueError("有效、缺测和总网格数不相符。")
    # Missing point flags override any placeholder value. A missing_count on a
    # street aggregate instead describes its coverage, not a missing observation.
    if (row.get("missing_power") or row.get("missing") or observed == 0
            or total == 0 or total is not None and total == missing):
        value = None
    return value, missing


def _curves(evidence, params):
    if not evidence:
        raise ValueError("需要按日期和时段排列的充电负荷曲线。")
    reference = next(iter(evidence.values()))
    scope = reference.get("scope") or {}
    if params.get("metric", "charge_load_kw") != "charge_load_kw" or params.get("unit", "kW") != "kW":
        raise ValueError("该诊断只适用于以 kW 计的充电负荷。")
    if params.get("common_only"):
        raise ValueError("汇总曲线不能验证共同网格，需同一组网格的逐时段有效记录。")
    series, gaps, declared, dates = {}, {}, set(), set()
    by_id = {}
    for ev in evidence.values():
        eid = ev.get("evidence_id")
        if eid and eid in by_id:
            if by_id[eid] != ev:
                raise ValueError("同一证据编号出现冲突的曲线记录。")
            continue
        if eid:
            by_id[eid] = ev
        if ev.get("status") != "ok" or not ev.get("rows") or ev.get("mode") == "placeholder":
            raise ValueError("曲线缺少可用实测数据。")
        if (ev.get("metric"), ev.get("unit")) != ("charge_load_kw", "kW"):
            raise ValueError("证据须为相同指标和单位的充电负荷（kW）。")
        if (ev.get("scope") or {}) != scope or ev.get("mode") != reference.get("mode"):
            raise ValueError("曲线的范围或数据模式不一致。")
        window = ev.get("window") or {}
        if not isinstance(window, dict) or window.get("stale") or window.get("completed") is False:
            raise ValueError("曲线窗口无效、尚未完成或已过期。")
        bounds = _bounds(window["slot_window"]) if window.get("slot_window") is not None else None
        if bounds:
            declared.add(bounds)
        day_range = window.get("date_range")
        day = None if day_range else window.get("date")
        if day_range:
            if not isinstance(day_range, (tuple, list)) or len(day_range) != 2:
                raise ValueError("曲线日期区间应含起止日期。")
            begin, end = (date.fromisoformat(_day(d)) for d in day_range)
            if not 0 <= (end - begin).days <= 6:
                raise ValueError("曲线日期范围无效。")
            dates.update((begin + timedelta(days=i)).isoformat() for i in range((end - begin).days + 1))
        for row in ev["rows"]:
            if not isinstance(row, dict):
                raise ValueError("曲线行格式无效。")
            actual = _day(row.get("date") or row.get("data_date") or day)
            if (day and actual != _day(day)) or (day_range and not day_range[0] <= actual <= day_range[1]):
                raise ValueError("曲线记录与声明的日期不相符。")
            if any(row.get(k) is not None and row[k] != scope.get(k) for k in ("district", "street", "grid_id")):
                raise ValueError("曲线中的地区或网格与范围不符。")
            slot = row.get("slot")
            points = series.setdefault(actual, {})
            if (type(slot) is not int or not 1 <= slot <= 96 or bounds and not bounds[0] <= slot <= bounds[1]
                    or slot in points):
                raise ValueError("曲线时段越界、重复或无效。")
            if "charge_load_kw" not in row:
                raise ValueError("缺少充电负荷列。")
            points[slot], gaps[actual, slot] = curve_reading(row)
    target = _day(params.get("target_date", params.get("date", max(dates | series.keys()))))
    if params.get("date") and target != _day(params["date"]):
        raise ValueError("两个目标日期不一致。")
    if target not in series:
        raise ValueError("没有目标日的有效曲线。")
    baseline = params.get("baseline_dates", sorted((dates | series.keys()) - {target}))
    if not isinstance(baseline, list) or len(baseline) > 6:
        raise ValueError("请指定不超过六个基准日期。")
    baseline = [_day(d) for d in baseline]
    if target in baseline or len(set(baseline)) != len(baseline):
        raise ValueError("基准日期重复或含目标日。")
    if set(baseline) - series.keys():
        raise ValueError("缺少指定基准日的负荷曲线，不能改用其他日期。")
    if "days" in params and params["days"] != len(baseline):
        raise ValueError("基准期天数与所需比较天数不符。")
    if "slot_window" in params:
        start, stop = _bounds(params["slot_window"])
        if params.get("slot") is not None and not start == stop == params["slot"]:
            raise ValueError("单时段与曲线区间不一致。")
    elif "slot" in params:
        start, stop = _bounds([params["slot"], params["slot"]])
    elif len(declared) > 1:
        raise ValueError("各条曲线覆盖不同，请指定要比较的时段。")
    else:
        start, stop = next(iter(declared), (1, 96))
    if any(lo > start or hi < stop for lo, hi in declared):
        raise ValueError("曲线未覆盖请求的完整时段范围。")
    return target, baseline, range(start, stop + 1), series, gaps


def _checks(method, requested, baseline):
    if method not in ("changes", "same_slot", "overview", "auto"):
        raise ValueError("暂不支持指定的曲线分析方法。")
    available = ["extrema", "changes"] + (["same_slot"] if baseline else [])
    if method == "same_slot" and not baseline:
        raise ValueError("分时同期比较需要另一天相同时段的曲线。")
    if requested is None:
        if method == "same_slot":
            return ["same_slot", "changes"]
        return available if method in ("overview", "auto") else [method]
    if (not isinstance(requested, list) or len(requested) > len(available)
            or any(c not in available for c in requested) or len(set(requested)) != len(requested)):
        raise ValueError("所选曲线检查与可用证据不一致。")
    primary = method if method in ("changes", "same_slot") else "extrema"
    return list(dict.fromkeys([primary, *requested]))


def _pct(delta, base):
    return round(100 * delta / base, 2) if base else None


def _changes(facts, values, baseline):
    # Never span a missing point or reach back before the selected window.
    deltas = {s: v - values[s - 1] for s, v in values.items() if s - 1 in values}
    for key, sign in (("rise", 1), ("drop", -1)):
        slot = max((s for s in deltas if sign * deltas[s] > 0),
                   key=lambda s: sign * deltas[s], default=None)
        if slot is None:
            continue
        facts.update({key + "_slot": slot, key + "_time": slot_to_time_label(slot),
                      key + "_kw": round(deltas[slot], 6), key + "_pct": _pct(deltas[slot], values[slot - 1]),
                      key + "_from_kw": values[slot - 1], key + "_to_kw": values[slot]})
        if slot in baseline and slot - 1 in baseline:
            facts["baseline_" + key + "_delta_kw"] = round(baseline[slot] - baseline[slot - 1], 6)
    return deltas


class CurveDiagnosticsOperator(BaseAnalysisOperator):
    op_id = "curve_diagnostics"
    title = "分时负荷诊断"
    description = "在给定日期和时段内核对负荷峰谷、相邻突变、同期偏差及缺测覆盖。"

    def check_requirements(self, evidence_map, params):
        try:
            _, dates, _, _, _ = _curves(evidence_map, params)
            _checks(params.get("method", "overview"), params.get("checks"), dates)
        except (ValueError, TypeError, KeyError) as exc:
            return dict(goal="curve", metric="charge_load_kw", unit="kW",
                        reason=str(exc) if isinstance(exc, ValueError) else "缺少可对齐的分时负荷曲线。")
        return None

    def compute(self, evidence_map, params):
        day, dates, slots, series, gaps = _curves(evidence_map, params)
        method = params.get("method", "overview")
        checks = _checks(method, params.get("checks"), dates)
        if dates and "same_slot" not in checks and params.get("baseline_dates"):
            checks = [*checks, "same_slot"]
        values = {s: series[day][s] for s in slots if series[day].get(s) is not None}
        if not values:
            raise ValueError("目标区间没有有效观测，不能当作零负荷。")
        missing = [s for s in slots if s not in values]
        partial = [s for s in values if gaps[day, s]]
        mean = fsum(values.values()) / len(values)
        facts = dict(date=day, baseline_dates=dates, slot_from=slots[0], slot_to=slots[-1],
                     method=method, checks=checks, expected_slots=len(slots), observed_slots=len(values),
                     missing_slots=missing, partial_slots=partial, mean_kw=round(mean, 6))
        if partial:
            facts["missing_grid_records"] = sum(gaps[day, s] for s in partial)
        notes = []
        if missing:
            notes.append(f"目标日缺测 {len(missing)} 个时段，仅计算有效观测，不跨缺口计算跳变。")
        if "extrema" in checks:
            peak, trough = max(values, key=values.get), min(values, key=values.get)
            facts.update(peak_slot=peak, peak_kw=values[peak], trough_slot=trough, trough_kw=values[trough])
        base, gap, deltas = {}, {}, {}
        if "same_slot" in checks:
            # Require every selected day at a slot. Never average different day sets.
            base = {s: fsum(series[d][s] for d in dates) / len(dates)
                    for s in slots if all(series[d].get(s) is not None for d in dates)}
            gap = {s: v - base[s] for s, v in values.items() if s in base}
            facts["paired_slots"] = len(gap)
            if gap:
                s = max(gap, key=lambda i: abs(gap[i]))
                facts.update(largest_gap_slot=s, largest_gap_kw=round(gap[s], 6),
                             largest_gap_pct=_pct(gap[s], base[s]), gap_current_kw=values[s], gap_baseline_kw=base[s])
            if len(gap) == len(slots):
                ref = fsum(base.values()) / len(slots)
                facts.update(baseline_mean_kw=round(ref, 6), change_pct=_pct(mean - ref, ref),
                             mean_gap_kw=round(mean - ref, 6))
                if ref == 0:
                    notes.append("基准均值为零，不计算窗口变化率。")
            else:
                notes.append("同期有效时段不完整，仅对齐双方都有记录的时段，不报告全窗口变化率。")
        if "changes" in checks:
            deltas = _changes(facts, values, base)
            if not deltas:
                notes.append("所选时段缺少连续有效观测，无法判断相邻变化。")
        if partial or any(gaps.get((d, s)) for d in dates for s in slots):
            notes.append("部分网格缺测，合计仅含有效观测，不能认定真实需求变化或故障原因。")
        elif any(gaps.get((d, s)) is None for d in [day, *dates] for s in slots):
            notes.append("未提供完整的网格覆盖信息，不能凭时段齐全认定各网格均有观测。")
        rows = []
        for s in slots:
            row = dict(slot=s, time_label=slot_to_time_label(s), charge_load_kw=values.get(s))
            if "changes" in checks:
                row["delta_kw"] = round(deltas[s], 6) if s in deltas else None
            if "same_slot" in checks:
                row.update(baseline_load_kw=base.get(s), gap_kw=round(gap[s], 6) if s in gap else None)
            if gaps.get((day, s)) is not None:
                row["missing_count"] = gaps[day, s]
            rows.append(row)
        return dict(rows=rows, facts=facts, limitations=notes, unit="kW", metric="charge_load_kw",
                    formula="相邻差为当前负荷减上一有效连续时段负荷，同期差为当前负荷减指定日期同一时段均值。"
                            "相对变化以对应的前值或基准均值为分母，零分母不计算百分比。",
                    chart_hint=dict(mark="line", x="slot", y="charge_load_kw", alternatives=["bar", "table"]))

    def verify(self, finding, evidence_map):
        if not check_evidence_basics_for_verify(finding, evidence_map):
            return False
        try:
            f = finding["facts"]
            params = dict(slot_window=[f["slot_from"], f["slot_to"]], target_date=f["date"],
                          method=f["method"], checks=f["checks"])
            if "same_slot" in f["checks"] or not f["baseline_dates"]:
                params["baseline_dates"] = f["baseline_dates"]
            expected = self.compute(evidence_map, params)
            return all(finding.get(k) == v for k, v in expected.items())
        except (TypeError, ValueError, KeyError, ArithmeticError):
            return False


def curve_summary(facts):
    """Only use values independently recomputed by the curve operator."""
    clock = slot_to_time_label
    parts = [f"{facts['date']} {clock(facts['slot_from'])}–{clock(facts['slot_to'])}，"
             f"{facts['observed_slots']} 个有效时段平均负荷 {display_decimal(facts['mean_kw']):,.2f} kW"]
    if "paired_slots" in facts:
        baseline = f"{'、'.join(facts['baseline_dates'])} 同期"
        if "baseline_mean_kw" in facts:
            pct = facts["change_pct"]
            if pct is None:
                comparison = f"基准均值为零，差值 {display_decimal(facts['mean_gap_kw']):+,.2f} kW，不计变化率"
            elif pct == 0:
                comparison = "按两位小数计算变化率为 0.00%"
            else:
                comparison = f"目标日{'上升' if pct > 0 else '下降'} {display_decimal(abs(pct)):.2f}%"
            parts.append(f"{baseline}均值 {display_decimal(facts['baseline_mean_kw']):,.2f} kW，{comparison}")
        else:
            parts.append(f"{baseline}因缺测仅对齐 {facts['paired_slots']}/{facts['expected_slots']} 段，不计算全窗口变化率")
        if "largest_gap_slot" in facts:
            parts.append(f"已对齐时段中绝对差最大在 {clock(facts['largest_gap_slot'])}，"
                         f"目标日 {display_decimal(facts['gap_current_kw']):,.2f} kW，基准 {display_decimal(facts['gap_baseline_kw']):,.2f} kW，"
                         f"相差 {display_decimal(facts['largest_gap_kw']):+,.2f} kW")
    if "peak_kw" in facts:
        parts.append(f"峰值 {clock(facts['peak_slot'])} {display_decimal(facts['peak_kw']):,.2f} kW，"
                     f"谷值 {clock(facts['trough_slot'])} {display_decimal(facts['trough_kw']):,.2f} kW")
    for key, label in (("rise", "最大上升"), ("drop", "最大回落")):
        slot = facts.get(key + "_slot")
        if not slot:
            continue
        pct = facts[key + "_pct"]
        rate = f"{display_decimal(pct):+.2f}%" if pct is not None else "前值为零，不计变化率"
        text = (f"相邻时段{label}在 {clock(slot-1)}–{clock(slot)}，"
                f"{display_decimal(facts[key + '_from_kw']):,.2f}→{display_decimal(facts[key + '_to_kw']):,.2f} kW"
                f"（{display_decimal(facts[key + '_kw']):+,.2f} kW，{rate}）")
        ref = facts.get("baseline_" + key + "_delta_kw")
        if ref is not None:
            text += f"，基准同期变化 {display_decimal(ref):+,.2f} kW"
        parts.append(text)
    if facts["missing_slots"]:
        parts.append(f"目标日缺测 {len(facts['missing_slots'])} 个时段")
    if facts["partial_slots"]:
        label = "、".join(map(clock, facts["partial_slots"][:4]))
        if len(facts["partial_slots"]) > 4:
            label += " 等时段"
        parts.append(f"{label} 共缺测 {facts['missing_grid_records']} 条网格记录，不能据此推断原因")
    return "。".join(parts) + "。"
