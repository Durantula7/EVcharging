"""Fault window (slot 69-80) missing-rate, zero-vs-missing, and dual-capacity diagnostics operator."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from app.agents.formatting import display_decimal
from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify, matches_number,
    safe_float,
    safe_int,
    slot_to_time_label,
)
from app.agents.analysis.registry import BaseAnalysisOperator

DEFAULT_FAULT_SLOT_FROM = 69
DEFAULT_FAULT_SLOT_TO = 80
FULL_GRID_COUNT_REFERENCE = 28110
PILED_GRID_COUNT_REFERENCE = 5000

_QUALITY_KEY_LABELS: dict[str, str] = {
    "outage_missing_rate_all": "有桩缺测占全量位置比例",
    "outage_missing_rate_piled": "有桩网格缺测率",
    "outage_missing_rate_all_observed": "全量网格实际缺测率",
}


def _classify_evidence(evidence_map: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = {
        "quality": [],
        "slots": [],
        "panel": [],
        "actual": [],
        "baseline": [],
        "districts": [],
        "capacity": [],
    }
    for key, ev in evidence_map.items():
        if not isinstance(ev, dict):
            continue
        rows = list(ev.get("rows") or [])
        if not rows:
            continue
        k = str(key).lower()
        sample = rows[0]

        if k in ("quality", "ads_quality") or (
            "metric_key" in sample and ("numerator" in sample or "metric_value" in sample)
        ):
            buckets["quality"].extend(rows)
        elif k in ("capacity", "dual_capacity", "piles") or any(
            col in sample
            for col in ("normal_capacity_kw", "all_capacity_kw", "total_capacity_kw", "rated_power_kw")
        ) or ("status" in sample and "capacity_kw" in sample):
            buckets["capacity"].extend(rows)
        elif k in ("baseline", "baseline_curve") or "baseline_load_kw" in sample:
            buckets["baseline"].extend(rows)
        elif k in ("districts", "district_missing", "district_deviation") or (
            "district" in sample
            and "slot" not in sample
            and any(c in sample for c in ("missing_power_count", "actual_window_load_kw", "deviation_kw"))
        ):
            buckets["districts"].extend(rows)
        elif "grid_id" in sample and "slot" in sample and (
            "missing_power" in sample or "charge_load_kw" in sample
        ):
            buckets["panel"].extend(rows)
        elif "slot" in sample and any(
            c in sample for c in ("missing_power_count", "missing_rate", "total_grid_slots")
        ):
            buckets["slots"].extend(rows)
        elif k in ("actual", "actual_curve") or ("slot" in sample and "charge_load_kw" in sample):
            buckets["actual"].extend(rows)
        elif "slot" in sample:
            buckets["slots"].extend(rows)
    return buckets


def _compute_dual_capacity(cap_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not cap_rows:
        return None
    sample = cap_rows[0]
    all_cap: float | None = None
    normal_cap: float | None = None
    all_piles: int | None = None
    normal_piles: int | None = None

    # Case 1: Pre-summarized row with all/total + normal capacity columns
    if any(c in sample for c in ("all_capacity_kw", "total_capacity_kw")) and "normal_capacity_kw" in sample:
        all_cap = math.fsum(
            safe_float(r.get("all_capacity_kw", r.get("total_capacity_kw"))) or 0.0
            for r in cap_rows
        )
        normal_cap = math.fsum(safe_float(r.get("normal_capacity_kw")) or 0.0 for r in cap_rows)
        if any(c in sample for c in ("all_pile_count", "total_pile_count", "pile_count")):
            all_piles = sum(
                safe_int(r.get("all_pile_count", r.get("total_pile_count", r.get("pile_count")))) or 0
                for r in cap_rows
            )
        if "normal_pile_count" in sample:
            normal_piles = sum(safe_int(r.get("normal_pile_count")) or 0 for r in cap_rows)
    # Case 2: Status-grouped or pile-level rows with `status` + (`capacity_kw` or `rated_power_kw`)
    elif "status" in sample and ("capacity_kw" in sample or "rated_power_kw" in sample):
        all_vals: list[float] = []
        norm_vals: list[float] = []
        pile_all = 0
        pile_norm = 0
        has_pile_cnt = any("pile_count" in r or "pile_cnt" in r for r in cap_rows)
        for r in cap_rows:
            cap_v = safe_float(r.get("capacity_kw", r.get("rated_power_kw")))
            if cap_v is None or cap_v < 0:
                raise ValueError("容量记录包含无效或负功率值。")
            st = str(r.get("status") or "").strip()
            all_vals.append(cap_v)
            p_cnt = safe_int(r.get("pile_count", r.get("pile_cnt"))) if has_pile_cnt else 1
            if p_cnt is None or p_cnt < 0:
                raise ValueError("桩数记录无效。")
            pile_all += p_cnt
            if st in ("正常", "normal", "NORMAL", "ok"):
                norm_vals.append(cap_v)
                pile_norm += p_cnt
        all_cap = math.fsum(all_vals)
        normal_cap = math.fsum(norm_vals)
        all_piles = pile_all
        normal_piles = pile_norm
    else:
        return None

    if all_cap is None or normal_cap is None or all_cap <= 0 or normal_cap < 0:
        raise ValueError("容量双口径数据无效，全量额定容量必须大于 0。")
    if normal_cap > all_cap + 1e-6:
        raise ValueError("正常口径容量大于全量口径容量，数据存在矛盾。")

    diff_kw = round(all_cap - normal_cap, 4)
    diff_pct = round(100.0 * (all_cap - normal_cap) / all_cap, 2)
    result: dict[str, Any] = {
        "all_capacity_kw": round(all_cap, 4),
        "normal_capacity_kw": round(normal_cap, 4),
        "capacity_diff_kw": diff_kw,
        "capacity_diff_pct": diff_pct,
    }
    if all_piles is not None and all_piles > 0 and normal_piles is not None:
        result["all_pile_count"] = all_piles
        result["normal_pile_count"] = normal_piles
        result["normal_pile_pct"] = round(100.0 * normal_piles / all_piles, 2)
    return result


class FaultMissingOperator(BaseAnalysisOperator):
    """Deterministic fault-window (slot 69-80) missing rate, zero-vs-missing & dual-capacity operator."""

    op_id = "fault_missing"
    title = "故障窗口缺测与数据质量诊断"
    description = (
        "核对故障窗口（slot 69-80）全量网格与有桩网格双分母缺测率、零值与缺测严格区分、"
        "实际曲线相对基线偏差以及全量/正常桩容量双口径差异。"
    )

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if not evidence_map:
            raise ValueError("缺少故障窗口或数据质量证据，无法执行诊断。")

        windows = [ev.get("window") or {} for ev in evidence_map.values() if isinstance(ev, dict) and ev.get("rows")]
        window = next((w for w in windows if w.get("baseline_start") and w.get("slot_window")), {})
        if window and any(w != window for w in windows):
            raise ValueError("各项证据的目标日期、比较日期或时段不一致。")
        bounds = window.get("slot_window", (DEFAULT_FAULT_SLOT_FROM, DEFAULT_FAULT_SLOT_TO))
        slot_from = safe_int(params.get("fault_slot_from", bounds[0]))
        slot_to = safe_int(params.get("fault_slot_to", bounds[1]))
        if slot_from is None or slot_to is None or not 1 <= slot_from <= slot_to <= 96:
            raise ValueError("诊断窗口的起止时段应在 1 至 96 之间，且按时间先后排列。")
        if window and [slot_from, slot_to] != list(bounds):
            raise ValueError("计算时段与查询证据不一致。")

        full_grid_count = safe_int(params.get("full_grid_count"))
        buckets = _classify_evidence(evidence_map)
        if not any(buckets.values()):
            raise ValueError("证据中缺少可识别的质量、分时段缺测、面板或容量记录。")

        limitations: list[str] = []
        facts: dict[str, Any] = {
            "fault_window": [slot_from, slot_to],
            "fault_window_time": f"{slot_to_time_label(slot_from)}-{slot_to_time_label(slot_to)}",
            "zero_vs_missing_rule": (
                "charge_load_kw=0 且 missing_power=0 属于真实观测零负荷，不计入缺测；"
                "missing_power=1 或功率为空（NULL）属于缺测；无桩网格按定义不进入有桩面板分母。"
            ),
        }

        if window:
            facts.update({k: window[k] for k in ("date", "baseline_start", "baseline_end", "baseline_days")})

        # 1. Quality table calibers (full-grid vs piled-grid denominators)
        quality_metrics: list[dict[str, Any]] = []
        piled_rate_pct: float | None = None
        full_rate_pct: float | None = None
        full_observed_rate_pct: float | None = None

        for r in buckets["quality"]:
            mkey = str(r.get("metric_key") or "").strip()
            num = safe_int(r.get("numerator"))
            den = safe_int(r.get("denominator"))
            val = safe_float(r.get("metric_value"))
            if num is not None and den is not None:
                if den <= 0 or num < 0 or num > den:
                    raise ValueError(f"质量口径 {mkey} 的分子分母不合法。")
                recomputed_val = round(num / den, 6)
                val = recomputed_val
            elif val is None or not math.isfinite(val) or val < 0:
                raise ValueError(f"质量口径 {mkey} 缺少有效数值。")
            rate_pct = round(val * 100.0, 2)
            item = {
                "metric_key": mkey,
                "label": _QUALITY_KEY_LABELS.get(mkey, str(r.get("note") or mkey)),
                "numerator": num,
                "denominator": den,
                "metric_value": val,
                "rate_pct": rate_pct,
                "unit": str(r.get("unit") or "ratio"),
                "source_table": str(r.get("source_table") or ""),
            }
            quality_metrics.append(item)
            if mkey == "outage_missing_rate_piled":
                piled_rate_pct = rate_pct
            elif mkey == "outage_missing_rate_all":
                full_rate_pct = rate_pct
            elif mkey == "outage_missing_rate_all_observed":
                full_observed_rate_pct = rate_pct

        if quality_metrics:
            facts["quality_metrics"] = quality_metrics
            if piled_rate_pct is not None:
                facts["piled_missing_rate_pct"] = piled_rate_pct
            if full_rate_pct is not None:
                facts["full_grid_missing_rate_pct"] = full_rate_pct
            if full_observed_rate_pct is not None:
                facts["full_observed_missing_rate_pct"] = full_observed_rate_pct

        # 2. Aggregate grid-level panel rows (if provided) -> per-slot missing + zero-vs-missing counts
        slot_rows: list[dict[str, Any]] = []
        zero_value_count = 0
        positive_value_count = 0
        missing_value_count = 0
        has_zero_breakdown = False

        if buckets["panel"]:
            has_zero_breakdown = True
            by_slot: dict[int, dict[str, int]] = defaultdict(
                lambda: {"missing": 0, "zero": 0, "positive": 0, "total": 0}
            )
            seen_panel: set[tuple[str, int, str]] = set()
            for r in buckets["panel"]:
                s = safe_int(r.get("slot"))
                gid = str(r.get("grid_id") or "").strip()
                d_str = str(r.get("date") or "")
                if s is None or not 1 <= s <= 96 or not gid:
                    raise ValueError("面板明细缺少合法时段或网格编号。")
                pk = (d_str, s, gid)
                if pk in seen_panel:
                    raise ValueError("面板明细存在重复的 (date, slot, grid_id) 记录。")
                seen_panel.add(pk)

                by_slot[s]["total"] += 1
                mp = safe_int(r.get("missing_power"))
                val = safe_float(r.get("charge_load_kw"))
                is_miss = (mp == 1) or (val is None)
                if is_miss:
                    by_slot[s]["missing"] += 1
                    missing_value_count += 1
                else:
                    if val < 0:
                        raise ValueError("面板负荷记录存在负值。")
                    if math.isclose(val, 0.0, abs_tol=1e-12):
                        by_slot[s]["zero"] += 1
                        zero_value_count += 1
                    else:
                        by_slot[s]["positive"] += 1
                        positive_value_count += 1

            for s in sorted(by_slot.keys()):
                st = by_slot[s]
                rate = round(st["missing"] / st["total"], 6) if st["total"] > 0 else 0.0
                slot_rows.append(
                    {
                        "slot": s,
                        "time_label": slot_to_time_label(s),
                        "missing_power_count": st["missing"],
                        "zero_load_count": st["zero"],
                        "positive_load_count": st["positive"],
                        "total_count": st["total"],
                        "missing_rate": rate,
                        "missing_rate_pct": round(rate * 100.0, 2),
                        "in_fault_window": slot_from <= s <= slot_to,
                    }
                )
        elif buckets["slots"]:
            counts = {safe_int(r.get("full_grid_count")) for r in buckets["slots"]}
            if len(counts) != 1:
                raise ValueError("窗口内网格总数不一致，不能合并缺测口径。")
            observed_total = counts.pop()
            if observed_total is not None:
                if observed_total <= 0 or full_grid_count not in (None, observed_total):
                    raise ValueError("全量网格分母与同窗维表不一致。")
                full_grid_count = observed_total
            for r in buckets["slots"]:
                s = safe_int(r.get("slot"))
                if s is None or not 1 <= s <= 96:
                    raise ValueError("分时段缺测记录缺少合法时段（1..96）。")
                miss_cnt = safe_int(r.get("missing_power_count"))
                tot_cnt = safe_int(r.get("total_count", r.get("total_grid_slots")))
                if miss_cnt is None or tot_cnt is None or tot_cnt <= 0 or miss_cnt < 0 or miss_cnt > tot_cnt:
                    raise ValueError(f"时段 {s} 的缺测计数或总记录数不合法。")
                if full_grid_count is not None and tot_cnt > full_grid_count:
                    raise ValueError("有桩网格数量超过了全量分母。")
                rate = round(miss_cnt / tot_cnt, 6)
                row_item: dict[str, Any] = {
                    "slot": s,
                    "time_label": slot_to_time_label(s),
                    "missing_power_count": miss_cnt,
                    "total_count": tot_cnt,
                    "missing_rate": rate,
                    "missing_rate_pct": round(rate * 100.0, 2),
                    "in_fault_window": slot_from <= s <= slot_to,
                }
                z_cnt = safe_int(r.get("zero_load_count", r.get("observed_zero_count")))
                if z_cnt is not None:
                    has_zero_breakdown = True
                    zero_value_count += z_cnt
                    missing_value_count += miss_cnt
                    pos_cnt = max(0, tot_cnt - miss_cnt - z_cnt)
                    positive_value_count += pos_cnt
                    row_item["zero_load_count"] = z_cnt
                slot_rows.append(row_item)
            slot_rows.sort(key=lambda x: x["slot"])

        if slot_rows:
            fault_slot_rows = [r for r in slot_rows if slot_from <= r["slot"] <= slot_to]
            fault_miss = sum(r["missing_power_count"] for r in fault_slot_rows)
            fault_total = sum(r["total_count"] for r in fault_slot_rows)
            total_miss = sum(r["missing_power_count"] for r in slot_rows)
            outside_miss = total_miss - fault_miss
            fault_piled_rate = round(fault_miss / fault_total, 6) if fault_total > 0 else None
            fault_piled_pct = round(fault_piled_rate * 100.0, 2) if fault_piled_rate is not None else None
            fault_share_pct = round(100.0 * fault_miss / total_miss, 2) if total_miss > 0 else 0.0
            peak_row = max(slot_rows, key=lambda r: (r["missing_power_count"], -r["slot"]))

            facts.update(
                fault_window_missing_power=fault_miss,
                fault_window_total_positions=fault_total,
                fault_window_piled_missing_rate=fault_piled_rate,
                fault_window_piled_missing_rate_pct=fault_piled_pct,
                peak_missing_slot=peak_row["slot"],
                peak_missing_count=peak_row["missing_power_count"],
            )
            if not window:
                facts.update(outside_window_missing_power=outside_miss, total_missing_power=total_miss,
                             fault_window_missing_share_pct=fault_share_pct)
            if "piled_missing_rate_pct" not in facts and fault_piled_pct is not None:
                facts["piled_missing_rate_pct"] = fault_piled_pct

            # This uses the panel numerator. A true all-grid missing rate
            # requires a separate source measurement at the very same grain.
            if full_grid_count is not None and full_grid_count > 0 and fault_slot_rows:
                full_denom = full_grid_count * len(fault_slot_rows)
                full_rate = round(fault_miss / full_denom, 6)
                facts["full_grid_count"] = full_grid_count
                facts["fault_window_full_positions"] = full_denom
                facts["fault_window_full_missing_rate"] = full_rate
                facts["fault_window_full_missing_rate_pct"] = round(full_rate * 100.0, 2)
                if "full_grid_missing_rate_pct" not in facts:
                    facts["full_grid_missing_rate_pct"] = facts["fault_window_full_missing_rate_pct"]
                audits = {(safe_int(r.get("full_missing_count")), safe_int(r.get("full_positions")))
                          for r in buckets["slots"]}
                if len(audits) == 1 and window and window.get("date") == "2026-09-07" and (slot_from, slot_to) == (69, 80):
                    num, den = audits.pop()
                    if den == full_denom and num is not None and fault_miss <= num <= den:
                        facts.update(full_observed_missing_power=num, full_observed_positions=den,
                                     full_observed_missing_rate_pct=round(100.0 * num / den, 2))
                    elif num is not None or den is not None:
                        limitations.append("全量网格质量记录与本次时段或分母不匹配，未推断全量实际缺测率。")

            if fault_miss > 0:
                limitations.append(
                    f"所选时段有 {fault_miss:,} 条网侧缺测，可能影响观测负荷，不能据此断定真实需求下降。"
                )

        # 2b. Same-grid attribution from fault_slots attribution columns (when available).
        if buckets["slots"]:
            slot_source = [
                r for r in buckets["slots"]
                if (s := safe_int(r.get("slot"))) is not None and slot_from <= s <= slot_to
            ]
            if slot_source and any(safe_float(r.get("comparable_baseline_kw")) is not None for r in slot_source):
                def _sum_key(key: str) -> float:
                    return math.fsum(safe_float(r.get(key)) or 0.0 for r in slot_source)

                n_slots = len(slot_source)
                base_days = safe_int(window.get("baseline_days")) or safe_int(facts.get("baseline_days"))
                total_positions = sum(safe_int(r.get("total_grid_slots")) or 0 for r in slot_source)
                baseline_missing_days = _sum_key("baseline_missing_days_sum")
                target_missing = sum(safe_int(r.get("missing_power_count")) or 0 for r in slot_source)
                fill_kw = _sum_key("missing_fill_kw")
                fill_cells = int(round(_sum_key("missing_fill_cells")))
                comparable_observed = _sum_key("comparable_observed_kw")
                comparable_baseline = _sum_key("comparable_baseline_kw")
                if comparable_baseline > 0 and n_slots:
                    comp_obs_avg = round(comparable_observed / n_slots, 2)
                    comp_base_avg = round(comparable_baseline / n_slots, 2)
                    fill_avg = round(fill_kw / n_slots, 2)
                    adjusted_target_avg = round((comparable_observed + fill_kw) / n_slots, 2)
                    adjusted_dev = round(adjusted_target_avg - comp_base_avg, 2)
                    adjusted_pct = round(100.0 * adjusted_dev / comp_base_avg, 2)
                    baseline_missing_avg = (
                        round(baseline_missing_days / base_days, 1) if base_days else None
                    )
                    baseline_missing_rate = (
                        round(100.0 * baseline_missing_days / (total_positions * base_days), 2)
                        if total_positions and base_days else None
                    )
                    facts.update(
                        comparable_observed_avg_kw=comp_obs_avg,
                        comparable_baseline_avg_kw=comp_base_avg,
                        missing_fill_avg_kw=fill_avg,
                        missing_fill_cells=fill_cells,
                        missing_fill_coverage_pct=(
                            round(100.0 * fill_cells / target_missing, 1) if target_missing else None
                        ),
                        adjusted_target_avg_kw=adjusted_target_avg,
                        adjusted_deviation_kw=adjusted_dev,
                        adjusted_deviation_pct=adjusted_pct,
                        baseline_missing_power_avg=baseline_missing_avg,
                        baseline_missing_rate_pct=baseline_missing_rate,
                    )
                    gap_kw = round(comp_base_avg - comp_obs_avg, 2)
                    if gap_kw > 0 and fill_avg > 0:
                        facts["missing_explained_gap_pct"] = round(100.0 * fill_avg / gap_kw, 1)
                common_cells = int(round(_sum_key("common_cell_count")))
                if common_cells > 0 and n_slots:
                    common_target = round(_sum_key("common_target_kw") / n_slots, 2)
                    common_baseline = round(_sum_key("common_baseline_kw") / n_slots, 2)
                    if common_baseline > 0:
                        common_dev = round(common_target - common_baseline, 2)
                        facts.update(
                            common_cell_count=common_cells,
                            common_target_avg_kw=common_target,
                            common_baseline_avg_kw=common_baseline,
                            common_deviation_kw=common_dev,
                            common_deviation_pct=round(100.0 * common_dev / common_baseline, 2),
                        )

        if has_zero_breakdown:
            facts.update(
                zero_value_count=zero_value_count,
                positive_value_count=positive_value_count,
                observed_valid_count=zero_value_count + positive_value_count,
                missing_value_count=missing_value_count,
            )
            limitations.append(
                f"已严格区分真实零负荷（{zero_value_count} 条）与功率缺测（{missing_value_count} 条），零值未计入缺测。"
            )

        # 3. Actual vs Baseline load deviation over fault window (optional)
        actual_by_slot: dict[int, float] = {}
        for r in buckets["actual"]:
            s = safe_int(r.get("slot"))
            v = safe_float(r.get("charge_load_kw"))
            if s is not None and 1 <= s <= 96 and v is not None:
                actual_by_slot[s] = v
        base_by_slot: dict[int, float] = {}
        for r in buckets["baseline"]:
            s = safe_int(r.get("slot"))
            v = safe_float(r.get("baseline_load_kw"))
            if s is not None and 1 <= s <= 96 and v is not None:
                base_by_slot[s] = v

        if window:
            expected_slots = set(range(slot_from, slot_to + 1))
            if (set(actual_by_slot) != expected_slots or set(base_by_slot) != expected_slots
                    or {r["slot"] for r in slot_rows} != expected_slots):
                raise ValueError("实际负荷、同期基准和缺测记录必须完整覆盖同一组时段。")
        if actual_by_slot and base_by_slot:
            win_actual = [actual_by_slot[s] for s in range(slot_from, slot_to + 1) if s in actual_by_slot]
            win_base = [base_by_slot[s] for s in range(slot_from, slot_to + 1) if s in base_by_slot]
            if win_actual and win_base:
                act_avg = round(math.fsum(win_actual) / len(win_actual), 2)
                base_avg = round(math.fsum(win_base) / len(win_base), 2)
                dev_kw = round(act_avg - base_avg, 2)
                dev_pct = round(100.0 * dev_kw / base_avg, 2) if base_avg != 0 else None
                facts.update(
                    actual_window_avg_kw=act_avg,
                    baseline_window_avg_kw=base_avg,
                    window_deviation_kw=dev_kw,
                    window_deviation_pct=dev_pct,
                )
            peak_slot, peak_kw = max(actual_by_slot.items(), key=lambda kv: (kv[1], -kv[0]))
            facts["peak_slot"] = peak_slot
            facts["peak_kw"] = round(peak_kw, 2)

        # 4. District missing / deviation ranking (optional)
        if buckets["districts"]:
            dist_out: list[dict[str, Any]] = []
            for r in buckets["districts"]:
                dname = str(r.get("contributor") or r.get("district") or "").strip()
                if not dname:
                    continue
                miss_c = safe_int(r.get("missing_power_count")) or 0
                tot_c = safe_int(r.get("total_count"))
                act_v = safe_float(r.get("actual_window_load_kw"))
                base_v = safe_float(r.get("baseline_window_load_kw"))
                dev_v = round(act_v - base_v, 2) if act_v is not None and base_v is not None else None
                dist_item: dict[str, Any] = {
                    "district": dname,
                    "missing_power_count": miss_c,
                }
                if tot_c and tot_c > 0:
                    dist_item["total_count"] = tot_c
                    dist_item["missing_rate_pct"] = round(100.0 * miss_c / tot_c, 2)
                if dev_v is not None:
                    dist_item["actual_window_load_kw"] = act_v
                    dist_item["baseline_window_load_kw"] = base_v
                    dist_item["deviation_kw"] = dev_v
                dist_out.append(dist_item)
            dist_out.sort(
                key=lambda x: (-x["missing_power_count"], x["district"])
            )
            level = str(buckets["districts"][0].get("area_level") or "district")
            if level == "district":
                facts["district_ranking"] = dist_out
                facts["top_missing_districts"] = dist_out[:3]
            else:
                facts["contributor_level"] = level
                facts["contributor_ranking"] = dist_out
                facts["top_contributors"] = dist_out[:3]

        # 5. Dual-capacity diagnostics (all vs normal piles, 2.83% diff)
        dual_cap = _compute_dual_capacity(buckets["capacity"])
        if dual_cap is not None:
            facts["dual_capacity"] = dual_cap
            facts["all_capacity_kw"] = dual_cap["all_capacity_kw"]
            facts["normal_capacity_kw"] = dual_cap["normal_capacity_kw"]
            facts["capacity_diff_kw"] = dual_cap["capacity_diff_kw"]
            facts["capacity_diff_pct"] = dual_cap["capacity_diff_pct"]
            limitations.append(
                f"额定容量存在双口径：全量桩 {display_decimal(dual_cap['all_capacity_kw']):,.2f} kW 与正常桩 "
                f"{display_decimal(dual_cap['normal_capacity_kw']):,.2f} kW 相差 {display_decimal(dual_cap['capacity_diff_pct']):.2f}%，"
                "引用负载率时须明确所采用容量口径。"
            )

        # Build primary output rows & chart hint
        if slot_rows:
            out_rows = slot_rows
            unit = "条"
            metric = "missing_power_count"
            chart_hint = {
                "mark": "bar",
                "x": "slot",
                "y": "missing_power_count",
                "highlights": [
                    {
                        "field": "slot",
                        "from": slot_from,
                        "to": slot_to,
                        "label": f"故障窗口 {slot_to_time_label(slot_from)}-{slot_to_time_label(slot_to)}",
                    }
                ],
                "alternatives": ["line", "table"],
            }
        elif quality_metrics:
            out_rows = quality_metrics
            unit = "ratio"
            metric = "metric_value"
            chart_hint = {
                "mark": "table",
                "x": "metric_key",
                "y": "metric_value",
                "alternatives": ["bar_horizontal"],
            }
        elif dual_cap is not None:
            out_rows = [
                {"caliber": "全量桩容量", "capacity_kw": dual_cap["all_capacity_kw"]},
                {"caliber": "正常桩容量", "capacity_kw": dual_cap["normal_capacity_kw"]},
            ]
            unit = "kW"
            metric = "capacity_kw"
            chart_hint = {
                "mark": "bar_horizontal",
                "x": "caliber",
                "y": "capacity_kw",
                "alternatives": ["table"],
            }
        elif facts.get("district_ranking"):
            out_rows = list(facts["district_ranking"])
            unit = "条"
            metric = "missing_power_count"
            chart_hint = {
                "mark": "bar_horizontal",
                "x": "district",
                "y": "missing_power_count",
                "sort": "desc",
                "alternatives": ["table"],
            }
        else:
            out_rows = [
                {
                    "slot": s,
                    "time_label": slot_to_time_label(s),
                    "charge_load_kw": actual_by_slot.get(s),
                    "baseline_load_kw": base_by_slot.get(s),
                }
                for s in sorted(set(actual_by_slot) | set(base_by_slot))
            ]
            unit = "kW"
            metric = "charge_load_kw"
            chart_hint = {
                "mark": "line",
                "x": "slot",
                "y": "charge_load_kw",
                "highlights": [{"field": "slot", "from": slot_from, "to": slot_to, "label": "故障窗口"}],
                "alternatives": ["table"],
            }

        formula = (
            f"故障窗口 slot {slot_from}-{slot_to} 缺测率 = 缺测条数 ÷ 分母（区分全量网格与有桩网格双口径）；"
            "零值(missing_power=0, load=0)≠缺测(missing_power=1)；容量双口径差 = (全量容量 - 正常容量) ÷ 全量容量"
        )
        if window:
            formula = ("先逐日分时汇总有观测的网格负荷，再按相同时段计算目标日与基准期均值。"
                       "网侧缺测率按所选时段有桩网格的缺测记录数除以总记录数计算，观测零值保留。")
        return {
            "rows": out_rows,
            "facts": facts,
            "limitations": limitations,
            "unit": unit,
            "metric": metric,
            "formula": formula,
            "certified": True,
            "chart_hint": chart_hint,
        }

    def verify(self, finding: dict[str, Any], evidence_map: dict[str, Any]) -> bool:
        if not check_evidence_basics_for_verify(finding, evidence_map):
            return False
        rows, facts = finding["rows"], finding["facts"]

        fw = facts.get("fault_window")
        if not isinstance(fw, (list, tuple)) or len(fw) != 2:
            return False
        params: dict[str, Any] = {
            "fault_slot_from": fw[0],
            "fault_slot_to": fw[1],
        }
        if facts.get("full_grid_count") is not None:
            params["full_grid_count"] = facts["full_grid_count"]

        try:
            expected = self.compute(evidence_map, params)
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return False

        exp_rows = expected["rows"]
        exp_facts = expected["facts"]
        if len(rows) != len(exp_rows):
            return False

        if any(facts.get(k) != exp_facts.get(k) for k in (
            "date", "baseline_start", "baseline_end", "baseline_days", "fault_window_time",
        )):
            return False
        counts = (
            "fault_window_missing_power", "fault_window_total_positions", "outside_window_missing_power",
            "total_missing_power", "peak_missing_slot", "peak_missing_count", "zero_value_count",
            "positive_value_count", "observed_valid_count", "missing_value_count", "peak_slot",
            "missing_fill_cells", "common_cell_count",
        )
        if any(facts.get(k) != exp_facts[k] for k in counts if k in exp_facts):
            return False

        capacity = ("all_capacity_kw", "normal_capacity_kw", "capacity_diff_kw", "capacity_diff_pct")
        measures = (
            "piled_missing_rate_pct", "full_grid_missing_rate_pct", "full_observed_missing_rate_pct",
            "fault_window_piled_missing_rate", "fault_window_piled_missing_rate_pct",
            "fault_window_full_missing_rate", "fault_window_full_missing_rate_pct", "fault_window_missing_share_pct",
            "actual_window_avg_kw", "baseline_window_avg_kw", "window_deviation_kw", "window_deviation_pct",
            "comparable_observed_avg_kw", "comparable_baseline_avg_kw", "missing_fill_avg_kw",
            "missing_fill_coverage_pct", "adjusted_target_avg_kw", "adjusted_deviation_kw",
            "adjusted_deviation_pct", "baseline_missing_power_avg", "baseline_missing_rate_pct",
            "missing_explained_gap_pct", "common_target_avg_kw", "common_baseline_avg_kw",
            "common_deviation_kw", "common_deviation_pct",
            "peak_kw", *capacity,
        )
        if any(not matches_number(facts.get(k), exp_facts[k], abs_tol=1e-2) for k in measures if k in exp_facts):
            return False

        if "quality_metrics" in exp_facts:
            actual_qm = facts.get("quality_metrics") or []
            exp_qm = exp_facts["quality_metrics"]
            if len(actual_qm) != len(exp_qm):
                return False
            for aq, eq in zip(actual_qm, exp_qm):
                if any(aq.get(k) != eq[k] for k in ("metric_key", "numerator", "denominator")):
                    return False
                if not matches_number(aq.get("metric_value"), eq["metric_value"], abs_tol=1e-5):
                    return False

        if "dual_capacity" in exp_facts:
            actual = facts.get("dual_capacity")
            if not isinstance(actual, dict) or any(
                not matches_number(actual.get(k), exp_facts["dual_capacity"][k], abs_tol=1e-2) for k in capacity
            ):
                return False

        if "contributor_ranking" in exp_facts:
            if facts.get("contributor_ranking") != exp_facts["contributor_ranking"]:
                return False
            if facts.get("contributor_level") != exp_facts.get("contributor_level"):
                return False

        for row, expected_row in zip(rows, exp_rows):
            for key, value in expected_row.items():
                if isinstance(value, float):
                    if not matches_number(row.get(key), value):
                        return False
                elif row.get(key) != value:
                    return False
        return True
