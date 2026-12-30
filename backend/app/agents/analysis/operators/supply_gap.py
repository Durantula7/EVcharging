"""Supply-demand gap expansion ranking & piled idle-candidate diagnostics operator.

Preserves domain formula & zero-pile grid formula degradation caveat (任务书 §2.5 / 00-数据部分 §5.3).
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from app.agents.analysis.operators._common import (
    check_evidence_basics_for_verify,
    safe_float,
    safe_int,
)
from app.agents.analysis.registry import BaseAnalysisOperator

DEFAULT_HIGH_GAP_THRESHOLD = 60.0
ZERO_PILE_DEGENERACY_CAVEAT = (
    "旧版缺口公式以充电车辆(chg)计需求项时，无桩网格因 "
    "chg=0、supply=0、pressure=0 退化为常数 25.0 分。现行修正公式改用总车流(veh_avg)衡量需求"
    "（gap_score = 0.45*D + 0.25*(100-S) + 0.30*P，无桩网格压力项 load_ratio 无定义取 0），"
    "扩容候选侧重高车流无桩/少桩网格，而闲置桩候选严格限定有桩（pile_count > 0）且日负载率有效网格。"
)


def _classify_supply_evidence(evidence_map: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = {
        "gap": [],
        "idle": [],
        "districts": [],
    }
    for key, ev in evidence_map.items():
        if not isinstance(ev, dict):
            continue
        rows = list(ev.get("rows") or [])
        if not rows:
            continue
        k = str(key).lower()
        sample = rows[0]
        if k in ("districts", "district_high_gap", "district_summary") or (
            "district" in sample and "high_gap_grid_count" in sample and "grid_id" not in sample
        ):
            buckets["districts"].extend(rows)
        elif k in ("idle", "idle_candidates", "piled_idle") or (
            "idle_score" in sample and "gap_score" not in sample
        ):
            buckets["idle"].extend(rows)
        elif "gap_score" in sample or k in ("gap", "top_gaps", "supply_gap"):
            buckets["gap"].extend(rows)
        elif "idle_score" in sample:
            buckets["idle"].extend(rows)
    return buckets


def _is_zero_pile_grid(row: dict[str, Any]) -> bool:
    p_cnt = safe_int(row.get("pile_count", row.get("pile_cnt")))
    if p_cnt is not None:
        return p_cnt == 0
    s_score = safe_float(row.get("supply_score"))
    p_score = safe_float(row.get("pressure_score"))
    if s_score is not None and math.isclose(s_score, 0.0, abs_tol=1e-9):
        if p_score is None or math.isclose(p_score, 0.0, abs_tol=1e-9):
            return True
    return False


class SupplyGapOperator(BaseAnalysisOperator):
    """Deterministic supply-demand gap & piled idle-candidate ranking/grouping operator."""

    op_id = "supply_gap"
    title = "供需缺口与空闲桩诊断"
    description = (
        "基于提供的网格供需缺口与空闲得分证据，输出扩容候选排名、行政区高缺口分组汇总、"
        "有桩闲置候选筛选，并附带无桩网格缺口公式退化与修正口径说明。"
    )

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if not evidence_map:
            raise ValueError("缺少供需缺口或闲置候选证据。")

        if "energy" in evidence_map:
            return _shortlist_by_energy(evidence_map["energy"], params["top_n"])

        buckets = _classify_supply_evidence(evidence_map)
        if not buckets["gap"] and not buckets["idle"] and not buckets["districts"]:
            raise ValueError("证据中缺少可识别的供需缺口（gap_score）或闲置（idle_score）记录。")

        threshold = safe_float(params.get("high_gap_threshold"))
        if threshold is None:
            threshold = DEFAULT_HIGH_GAP_THRESHOLD
        top_n_param = safe_int(params.get("top_n"))
        idle_top_n = safe_int(params.get("idle_top_n")) or 10

        # 1. Normalize and rank gap candidates
        normalized_gaps: list[dict[str, Any]] = []
        seen_gap_ids: set[str] = set()
        for r in buckets["gap"]:
            gid = str(r.get("grid_id") or "").strip()
            gscore = safe_float(r.get("gap_score"))
            if not gid or gscore is None or not math.isfinite(gscore):
                raise ValueError("供需缺口记录缺少有效网格编号或 gap_score。")
            if gid in seen_gap_ids:
                raise ValueError(f"供需缺口记录存在重复网格 {gid}。")
            seen_gap_ids.add(gid)

            item: dict[str, Any] = {
                "grid_id": gid,
                "district": str(r.get("district") or ""),
                "street": str(r.get("street") or ""),
                "gap_score": round(gscore, 4),
            }
            for opt_col in ("demand_score", "supply_score", "pressure_score", "idle_score", "load_ratio"):
                if opt_col in r:
                    v = safe_float(r.get(opt_col))
                    item[opt_col] = round(v, 6 if opt_col == "load_ratio" else 4) if v is not None else None
            p_cnt = safe_int(r.get("pile_count", r.get("pile_cnt")))
            if p_cnt is not None:
                if p_cnt < 0:
                    raise ValueError(f"网格 {gid} 的桩数为负值。")
                item["pile_count"] = p_cnt
            item["is_zero_pile"] = _is_zero_pile_grid(r)
            normalized_gaps.append(item)

        normalized_gaps.sort(key=lambda x: (-x["gap_score"], x["grid_id"]))
        effective_top_n = (
            max(1, min(len(normalized_gaps), top_n_param))
            if top_n_param is not None and normalized_gaps
            else len(normalized_gaps)
        )
        ranked_gaps = []
        for idx, g in enumerate(normalized_gaps[:effective_top_n], start=1):
            ranked_gaps.append({"rank": idx, **g})

        high_gap_count = sum(1 for g in normalized_gaps if g["gap_score"] >= threshold)
        zero_pile_gap_count = sum(1 for g in ranked_gaps if g["is_zero_pile"])
        zero_pile_top_share_pct = (
            round(100.0 * zero_pile_gap_count / len(ranked_gaps), 2) if ranked_gaps else 0.0
        )
        zero_pile_rows = [g for g in normalized_gaps if g["is_zero_pile"]]
        degeneracy_old_formula_detected = bool(
            zero_pile_rows
            and all(math.isclose(g["gap_score"], 25.0, abs_tol=1e-4) for g in zero_pile_rows)
        )

        # 2. District grouping summary
        district_summary: list[dict[str, Any]] = []
        if buckets["districts"]:
            for r in buckets["districts"]:
                dname = str(r.get("district") or "").strip()
                if not dname:
                    continue
                cnt = safe_int(r.get("high_gap_grid_count"))
                avg_s = safe_float(r.get("avg_gap_score"))
                if cnt is None or cnt < 0:
                    raise ValueError(f"行政区 {dname} 高缺口网格数无效。")
                district_summary.append(
                    {
                        "district": dname,
                        "high_gap_grid_count": cnt,
                        "avg_gap_score": round(avg_s, 4) if avg_s is not None else None,
                    }
                )
            district_summary.sort(
                key=lambda x: (
                    -x["high_gap_grid_count"],
                    -(x["avg_gap_score"] if x["avg_gap_score"] is not None else -1.0),
                    x["district"],
                )
            )
        elif normalized_gaps:
            by_dist: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for g in normalized_gaps:
                if g["district"]:
                    by_dist[g["district"]].append(g)
            for dname, items in by_dist.items():
                scores = [x["gap_score"] for x in items]
                hi_cnt = sum(1 for s in scores if s >= threshold)
                district_summary.append(
                    {
                        "district": dname,
                        "grid_count": len(items),
                        "high_gap_grid_count": hi_cnt,
                        "avg_gap_score": round(math.fsum(scores) / len(scores), 4),
                        "max_gap_score": round(max(scores), 4),
                    }
                )
            district_summary.sort(
                key=lambda x: (-x["high_gap_grid_count"], -x["avg_gap_score"], x["district"])
            )

        # 3. Piled idle candidates (STRICTLY pile_count > 0 and valid load_ratio)
        raw_idle_source = buckets["idle"] if buckets["idle"] else buckets["gap"]
        idle_candidates: list[dict[str, Any]] = []
        excluded_zero_pile_idle = 0
        seen_idle_ids: set[str] = set()
        for r in raw_idle_source:
            gid = str(r.get("grid_id") or "").strip()
            iscore = safe_float(r.get("idle_score"))
            p_cnt = safe_int(r.get("pile_count", r.get("pile_cnt")))
            lratio = safe_float(r.get("load_ratio"))
            if not gid or iscore is None:
                continue
            if p_cnt is None or p_cnt <= 0:
                if p_cnt == 0:
                    excluded_zero_pile_idle += 1
                continue
            if lratio is None or not math.isfinite(lratio):
                continue
            if gid in seen_idle_ids:
                continue
            seen_idle_ids.add(gid)
            idle_candidates.append(
                {
                    "grid_id": gid,
                    "district": str(r.get("district") or ""),
                    "street": str(r.get("street") or ""),
                    "idle_score": round(iscore, 4),
                    "pile_count": p_cnt,
                    "load_ratio": round(lratio, 6),
                }
            )
        idle_candidates.sort(key=lambda x: (-x["idle_score"], -x["pile_count"], x["grid_id"]))
        top_idle = [
            {"rank": idx, **row}
            for idx, row in enumerate(idle_candidates[:idle_top_n], start=1)
        ]

        # Low-utilization share among piled grids when load_ratio is available
        piled_with_ratio = [
            g for g in normalized_gaps
            if (g.get("pile_count") or 0) > 0 and g.get("load_ratio") is not None
        ]
        low_util_count = sum(1 for g in piled_with_ratio if (g["load_ratio"] or 0.0) < 0.01)
        low_util_pct = (
            round(100.0 * low_util_count / len(piled_with_ratio), 2)
            if piled_with_ratio
            else None
        )

        limitations = [ZERO_PILE_DEGENERACY_CAVEAT, "候选排名只适合作为初筛依据，需结合站址、变压器余量及现场核实。"]
        if buckets["gap"] and not buckets["districts"]:
            limitations.append("高缺口数量和分区统计仅针对本次候选榜单。")
        if degeneracy_old_formula_detected:
            limitations.append(
                "检测到无桩网格缺口得分均为 25.0 常数，疑似采用旧公式（chg=0 导致公式退化），请核查数据源是否已切换为车流修正口径。"
            )
        if excluded_zero_pile_idle > 0:
            limitations.append(
                f"已自动剔除 {excluded_zero_pile_idle} 个无桩网格，空闲桩候选仅保留有桩且负载率有效网格。"
            )

        top1 = ranked_gaps[0] if ranked_gaps else None
        facts: dict[str, Any] = {
            "top_grid": top1["grid_id"] if top1 else None,
            "top_gap_score": top1["gap_score"] if top1 else None,
            "top_district": top1["district"] if top1 else None,
            "top_street": top1["street"] if top1 else None,
            "candidate_count": len(ranked_gaps),
            "total_gap_grids": len(normalized_gaps),  # v2: returned sample, not the full city.
            "gap_count_scope": "仅本次返回的网格，不能推断全市总数",
            "high_gap_threshold": threshold,
            "high_gap_count": high_gap_count,
            "top_n": effective_top_n,
            "idle_top_n": idle_top_n,
            "district_summary": district_summary,
            "idle_candidates": top_idle,
            "idle_candidate_count": len(top_idle),
            "zero_pile_gap_count": zero_pile_gap_count,
            "zero_pile_top_share_pct": zero_pile_top_share_pct,
            "degeneracy_old_formula_detected": degeneracy_old_formula_detected,
            "zero_pile_degradation_caveat": ZERO_PILE_DEGENERACY_CAVEAT,
        }
        if low_util_pct is not None:
            facts["low_util_piled_count"] = low_util_count
            facts["low_util_piled_total"] = len(piled_with_ratio)
            facts["low_util_piled_pct"] = low_util_pct

        if ranked_gaps:
            out_rows = ranked_gaps
            metric = "gap_score"
            unit = "score"
            chart_hint = {
                "mark": "bar_horizontal",
                "x": "grid_id",
                "y": "gap_score",
                "sort": "desc",
                "alternatives": ["scatter", "bar", "table"],
            }
        elif top_idle:
            out_rows = top_idle
            metric = "idle_score"
            unit = "score"
            chart_hint = {
                "mark": "bar_horizontal",
                "x": "grid_id",
                "y": "idle_score",
                "sort": "desc",
                "alternatives": ["table"],
            }
        else:
            out_rows = district_summary
            metric = "high_gap_grid_count"
            unit = "个"
            chart_hint = {
                "mark": "bar_horizontal",
                "x": "district",
                "y": "high_gap_grid_count",
                "sort": "desc",
                "alternatives": ["table"],
            }

        formula = (
            "gap_score = 0.45*D + 0.25*(100-S) + 0.30*P（无桩网格需求项以总车流修正，压力项无定义取0）；"
            "idle_score = 100 - P（仅限 pile_count > 0 且 load_ratio 有效网格）"
        )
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

    def verify(
        self,
        finding: dict[str, Any],
        evidence_map: dict[str, Any],
    ) -> bool:
        if not check_evidence_basics_for_verify(finding, evidence_map):
            return False
        rows = finding.get("rows")
        facts = finding.get("facts")
        if not isinstance(rows, list) or not rows or not isinstance(facts, dict):
            return False

        params: dict[str, Any] = {
            "high_gap_threshold": facts.get("high_gap_threshold", DEFAULT_HIGH_GAP_THRESHOLD),
            "idle_top_n": facts.get("idle_top_n", 10),
        }
        if facts.get("top_n"):
            params["top_n"] = facts["top_n"]

        try:
            expected = self.compute(evidence_map, params)
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return False

        exp_rows = expected["rows"]
        exp_facts = expected["facts"]
        if "energy" in evidence_map:
            return facts == exp_facts and rows == exp_rows and finding.get("metric") == "energy_kwh"
        if len(rows) != len(exp_rows):
            return False

        # Verify scalar facts
        for k in (
            "top_grid",
            "candidate_count",
            "total_gap_grids",
            "high_gap_count",
            "idle_candidate_count",
            "zero_pile_gap_count",
            "degeneracy_old_formula_detected",
        ):
            if facts.get(k) != exp_facts[k]:
                return False

        if exp_facts["top_gap_score"] is not None:
            av = safe_float(facts.get("top_gap_score"))
            if av is None or not math.isclose(av, exp_facts["top_gap_score"], abs_tol=1e-3):
                return False

        actual_zero_share = safe_float(facts.get("zero_pile_top_share_pct"))
        if actual_zero_share is None or not math.isclose(
            actual_zero_share,
            exp_facts["zero_pile_top_share_pct"],
            abs_tol=0.01,
        ):
            return False

        # Verify idle candidates strictly exclude zero-pile grids and match recomputed list
        actual_idle = facts.get("idle_candidates") or []
        exp_idle = exp_facts["idle_candidates"]
        if len(actual_idle) != len(exp_idle):
            return False
        for ai, ei in zip(actual_idle, exp_idle):
            if ai.get("grid_id") != ei["grid_id"] or (ai.get("pile_count") or 0) <= 0:
                return False
            if ai.get("pile_count") != ei["pile_count"]:
                return False
            ais = safe_float(ai.get("idle_score"))
            if ais is None or not math.isclose(ais, ei["idle_score"], abs_tol=1e-3):
                return False

        # Verify district summary
        actual_ds = facts.get("district_summary") or []
        exp_ds = exp_facts["district_summary"]
        if len(actual_ds) != len(exp_ds):
            return False
        for ad, ed in zip(actual_ds, exp_ds):
            if ad.get("district") != ed["district"] or ad.get("high_gap_grid_count") != ed["high_gap_grid_count"]:
                return False
            if ed.get("avg_gap_score") is not None:
                adv = safe_float(ad.get("avg_gap_score"))
                if adv is None or not math.isclose(adv, ed["avg_gap_score"], abs_tol=1e-3):
                    return False

        # Verify output rows exact rank and score
        for ar, er in zip(rows, exp_rows):
            if ar.get("rank") != er.get("rank"):
                return False
            if ar.get("grid_id") != er.get("grid_id") or ar.get("district") != er.get("district"):
                return False
            for score_key in ("gap_score", "idle_score", "demand_score", "supply_score", "pressure_score"):
                if score_key in er and er[score_key] is not None:
                    av = safe_float(ar.get(score_key))
                    if av is None or not math.isclose(av, er[score_key], abs_tol=1e-3):
                        return False
        return True


def _shortlist_by_energy(receipt: dict[str, Any], limit: int) -> dict[str, Any]:
    """Keep high utilization screening separate from the official supply-gap score."""
    rows = []
    seen = set()
    for item in receipt.get("rows") or []:
        grid = item.get("grid_id")
        value = safe_float(item.get("energy_kwh"))
        count = safe_int(item.get("pile_count"))
        if (not grid or grid in seen or value is None or not math.isfinite(value)
                or value < 0 or count is None or count <= 0):
            raise ValueError("电量初筛缺少有效网格、桩数或充电量。")
        seen.add(grid)
        rows.append({k: item.get(k) for k in ("grid_id", "district", "street", "energy_kwh", "pile_count")})
    if not rows or not 1 <= limit <= 20 or len(rows) > limit:
        raise ValueError("电量初筛没有符合条件的候选或超出榜单长度。")
    rows.sort(key=lambda row: (-float(row["energy_kwh"]), row["grid_id"]))
    return {
        "rows": [{"rank": i, **r} for i, r in enumerate(rows, 1)],
        "facts": {"method": "energy", "candidate_count": len(rows), "top_n": limit,
                  "top_grid": rows[0]["grid_id"], "top_energy_kwh": rows[0]["energy_kwh"]},
        "metric": "energy_kwh", "unit": "kWh", "formula": "有桩网格按当日充电量降序排列。",
        "limitations": ["仅按电量初筛，无法衡量无桩网格的潜在需求或直接据此决定扩容。"],
        "chart_hint": {"mark": "bar_horizontal", "x": "grid_id", "y": "energy_kwh", "sort": "desc"},
    }
