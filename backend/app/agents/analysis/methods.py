"""Reproducible domain computations over verified, scoped evidence only."""
from __future__ import annotations

import math
from collections import defaultdict

from app.services.forecast import WarningThreshold, evaluate_grid_warning


def change(rows):
    baseline = math.fsum(r["charge_load_kw"] for r in rows[:-1]) / (len(rows) - 1)
    current = rows[-1]["charge_load_kw"]
    delta = current - baseline
    pct = None if baseline == 0 else round(100 * delta / baseline, 2)
    return dict(baseline_kw=round(baseline, 4), current_kw=round(current, 4), delta_kw=round(delta, 4),
                change_pct=pct, direction="持平" if math.isclose(current, baseline) else "上升" if delta > 0 else "下降")


def _compare(evidence, common):
    latest, history = evidence.get("latest"), evidence["history"]
    if latest and latest["window"] != history["window"]:
        raise ValueError("历史与实时窗口不一致。")
    daily = [{"date": r["date"], "charge_load_kw": r["charge_load_kw"], "observed_count": r["observed_count"],
              "grid_count": r["grid_count"]} for r in sorted(history["rows"], key=lambda r: r["date"])]
    if len(daily) < 2 or daily[-1]["date"] != history["window"]["date"]:
        raise ValueError("目标时段或历史样本不足。")
    anchor = latest["rows"][0] if latest else None
    if anchor and (
            not math.isclose(daily[-1]["charge_load_kw"], anchor["charge_load_kw"], abs_tol=.01) or
            daily[-1]["observed_count"] != anchor["observed_count"] or
            daily[-1]["grid_count"] != anchor["grid_count"]):
        raise ValueError("目标日同期汇总与已完成窗口的实测值或覆盖网格数不一致，无法可靠比较。")
    if any(not math.isfinite(r["charge_load_kw"]) or r["charge_load_kw"] < 0 for r in daily):
        raise ValueError("同期功率数据异常。")
    observed = change(daily)
    counts = [r["observed_count"] for r in daily]
    facts = dict(observed_counts=counts, days=len(daily) - 1, **observed)
    limits = []
    if len(set(counts)) > 1 or any(r["observed_count"] < r["grid_count"] for r in daily):
        limits.append("各日覆盖存在缺测，日合计的变化不能单独证明真实需求变化。")
    if common:
        details = evidence["details"]
        if details["window"] != history["window"]:
            raise ValueError("补查窗口与原对比窗口不一致。")
        grids = defaultdict(dict)
        for row in details["rows"]:
            if not row["missing_power"] and row.get("charge_load_kw") is not None:
                val = row["charge_load_kw"]
                if not math.isfinite(val) or val < 0 or row["grid_id"] in grids[row["date"]]:
                    raise ValueError("网格功率无效或重复。")
                grids[row["date"]][row["grid_id"]] = val
        for d in daily:
            values = grids[d["date"]]
            if len(values) != d["observed_count"] or not math.isclose(
                    math.fsum(values.values()), d["charge_load_kw"], abs_tol=.01):
                raise ValueError("明细无法复算各日观测值，当前证据不足以判断共同网格变化。")
        shared = set.intersection(*(set(grids[d["date"]]) for d in daily))
        if not shared:
            raise ValueError("没有每天都有有效观测的共同网格。")
        for d in daily:
            d["charge_load_kw"] = round(math.fsum(grids[d["date"]][gid] for gid in shared), 6)
            d["common_count"] = len(shared)
        facts.update(change(daily), common_count=len(shared), common_grid_ids=sorted(shared),
                     observed_change_pct=observed["change_pct"], observed_direction=observed["direction"])
        if facts["direction"] != observed["direction"]:
            limits.append("两种口径的变化方向不同，样本范围会影响判断，不能据此断言真实需求下降。")
    if facts["change_pct"] is None:
        limits.append("历史均值为零，变化率无定义，仅比较绝对差值。")
    return dict(rows=daily, facts=facts, limitations=limits, method="common" if common else "compare")


def _risk(evidence):
    forecast = evidence["forecast"]
    window = forecast["window"]
    cells = forecast["rows"]
    thresholds = {r.get("overload_threshold") for r in cells}
    if len(thresholds) != 1 or None in thresholds or not 0 < next(iter(thresholds)) <= 1:
        raise ValueError("过载规则未启用或阈值不一致。")
    ratio = next(iter(thresholds))
    rule = WarningThreshold(overload_ratio=ratio, queue_enabled=False)
    counts = defaultdict(int)
    at_risk = defaultdict(list)
    rows = []
    for row in cells:
        slot = row["target_slot"]
        predicted = row.get("predicted_charge_load_kw", row.get("predicted_kw"))
        capacity = row.get("capacity_kw")
        if (not capacity or not math.isfinite(capacity) or capacity <= 0 or predicted is None
                or not math.isfinite(predicted) or predicted < 0):
            raise ValueError("存在缺少有效预测功率或容量的网格，不能判断全范围风险。")
        risk = evaluate_grid_warning(predicted, capacity, None, 0, rule)
        if risk == "missing":
            raise ValueError("预测功率缺失。")
        if risk == "overload":
            at_risk[slot].append(row["grid_id"])
        counts[slot] += 1
        rows.append(dict(slot=slot, grid_id=row["grid_id"], predicted_charge_load_kw=round(predicted, 4),
                         capacity_kw=capacity, load_pct=round(100 * predicted / capacity, 2),
                         warning="过载" if risk == "overload" else "未过载"))
    grid_count = forecast["coverage"]["grid_count"]
    if (any(counts[s] != grid_count for s in window["target_slots"]) or
            grid_count != evidence["latest"]["coverage"]["grid_count"]):
        raise ValueError("预测与实测的网格覆盖不一致，无法判断全部网格的风险。")
    summary = [dict(slot=s, grid_count=counts[s], overload_count=len(at_risk[s])) for s in window["target_slots"]]
    facts = dict(overload_count=sum(len(ids) for ids in at_risk.values()), grid_count=grid_count,
                 overload_by_slot={str(s): sorted(ids) for s, ids in at_risk.items()}, slots=summary,
                 threshold=ratio, model=forecast["coverage"]["model"], issued_at=forecast["coverage"]["issued_at"],
                 batch_id=forecast["coverage"]["batch_id"])
    rows.sort(key=lambda r: (r["slot"], -r["load_pct"], r["grid_id"]))
    return dict(rows=rows, facts=facts, method="risk", limitations=[])


def compute(goal, evidence):
    if any(e["unit"] != "kW" or e["scope"] != next(iter(evidence.values()))["scope"] for e in evidence.values()):
        raise ValueError("证据的对象范围或功率单位不一致。")
    if goal in ("compare", "common"):
        return _compare(evidence, goal == "common")
    if goal == "risk":
        return _risk(evidence)
    if goal == "current":
        row = evidence["latest"]["rows"][0]
        return dict(method="current", rows=[{k: row[k] for k in ("date", "slot", "charge_load_kw", "observed_count")}],
                    facts={"current_kw": row["charge_load_kw"]}, limitations=[])
    raise ValueError("分析方法未授权。")
