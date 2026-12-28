"""Comprehensive unit tests for Module 3: Extensible Analysis Sub-Agent, 5 deterministic operators & physical tool isolation."""
from __future__ import annotations

import ast
import asyncio
import copy
import math
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest

from app.agents.analysis import (
    OPERATOR_REGISTRY,
    AnalysisOperator,
    BaseAnalysisOperator,
    get_operator,
    list_operators,
    register_operator,
)
from app.agents.analysis.graph import (
    ALLOWED_EVIDENCE_KEYS,
    AnalysisState,
    build_analysis_graph,
    build_unified_analysis_graph,
    sanitize_evidence_map,
)
from app.agents.local_ports import DAY, SamplePorts

STANDARD_FINDING_KEYS = {
    "operator_id",
    "title",
    "status",
    "rows",
    "facts",
    "limitations",
    "evidence_ids",
    "unit",
    "metric",
    "formula",
    "certified",
    "chart_hint",
    "need_data",
    "error",
}

SCOPE_CHANGHAI = {"district": "杨浦区", "street": "长海路街道"}


async def _load_changhai_sample_evidence(*, include_details: bool = True) -> dict[str, Any]:
    """Build exact 2026-09-07 slot 79 Changhai Rd evidence directly from SamplePorts."""
    ports = SamplePorts()
    rt = await ports.realtime_read("completed", SCOPE_CHANGHAI)
    rt_row = rt["rows"][0]
    window = {
        "date": rt_row["date"],
        "slot": rt_row["slot"],
        "window_start": rt_row["window_start"],
        "window_end": rt_row["window_end"],
        "timezone": "Asia/Shanghai",
        "completed": True,
        "stale": False,
    }
    hist_sql = (
        "SELECT p.date, p.slot, "
        "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN p.charge_load_kw END) AS charge_load_kw, "
        "SUM(CASE WHEN p.missing_power = 0 AND p.charge_load_kw IS NOT NULL THEN 1 ELSE 0 END) AS observed_count, "
        "COUNT(DISTINCT p.grid_id) AS grid_count, COUNT(*) AS record_count "
        "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
        "WHERE p.date BETWEEN ? AND ? AND p.slot = ? AND g.district = ? AND g.street = ? "
        "GROUP BY p.date, p.slot ORDER BY p.date"
    )
    hist = await ports.select("hive", hist_sql, ("2026-09-02", "2026-09-07", 79, "杨浦区", "长海路街道"))
    evidence: dict[str, Any] = {
        "latest": {
            "evidence_id": "t1.latest",
            "scope": SCOPE_CHANGHAI,
            "window": window,
            "unit": "kW",
            "metric": "charge_load_kw",
            "coverage": {
                "rows": 1,
                "grid_count": rt_row["grid_count"],
                "observed_count": rt_row["observed_count"],
                "missing_count": rt_row["missing_count"],
            },
            "rows": [rt_row],
            "status": "ok",
            "mode": "mock",
            "actual_source": "mock.realtime.rt_grid_15min",
        },
        "history": {
            "evidence_id": "t1.history",
            "scope": SCOPE_CHANGHAI,
            "window": window,
            "unit": "kW",
            "metric": "charge_load_kw",
            "coverage": {"rows": len(hist["rows"]), "days": 6},
            "rows": hist["rows"],
            "status": "ok",
            "mode": "mock",
            "actual_source": "mock.hive",
        },
    }
    if include_details:
        det_sql = (
            "SELECT p.date, p.slot, p.grid_id, p.charge_load_kw, p.missing_power "
            "FROM dws_panel AS p JOIN dim_grid AS g ON p.grid_id = g.grid_id "
            "WHERE p.date BETWEEN ? AND ? AND p.slot = ? AND g.district = ? AND g.street = ? "
            "ORDER BY p.date, p.grid_id"
        )
        det = await ports.select("hive", det_sql, ("2026-09-02", "2026-09-07", 79, "杨浦区", "长海路街道"))
        evidence["details"] = {
            "evidence_id": "t1.details",
            "scope": SCOPE_CHANGHAI,
            "window": window,
            "unit": "kW",
            "metric": "charge_load_kw",
            "coverage": {"rows": len(det["rows"]), "days": 6},
            "rows": det["rows"],
            "status": "ok",
            "mode": "mock",
            "actual_source": "mock.hive",
        }
    return evidence


# ---------------------------------------------------------------------------
# 1. Registry & Protocol Contract
# ---------------------------------------------------------------------------


def test_registry_has_all_five_builtin_operators_and_supports_extension():
    expected_ids = {
        "period_compare",
        "forecast_risk",
        "fault_missing",
        "supply_gap",
        "multi_compare",
    }
    assert expected_ids.issubset(set(OPERATOR_REGISTRY.keys()))
    listed = {item["op_id"] for item in list_operators()}
    assert expected_ids.issubset(listed)
    for op_id in expected_ids:
        op = get_operator(op_id)
        assert op is not None
        assert isinstance(op, AnalysisOperator)
        assert op.op_id == op_id
        assert op.title

    class _DummyCustomOp(BaseAnalysisOperator):
        op_id = "_test_dummy_custom_op"
        title = "测试扩展算子"

        def compute(self, evidence_map: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
            return {
                "rows": [{"x": 1}],
                "facts": {"x": 1},
                "limitations": [],
                "unit": "",
                "metric": "x",
                "formula": "x = 1",
                "certified": True,
                "chart_hint": {"mark": "kpi"},
            }

        def verify(self, finding: dict[str, Any], evidence_map: dict[str, Any]) -> bool:
            return finding.get("facts", {}).get("x") == 1

    custom = _DummyCustomOp()
    try:
        register_operator(custom)
        assert get_operator("_test_dummy_custom_op") is custom
        with pytest.raises(ValueError):
            register_operator(_DummyCustomOp())
    finally:
        OPERATOR_REGISTRY.pop("_test_dummy_custom_op", None)


# ---------------------------------------------------------------------------
# 2. Period Compare Operator (Changhai Rd exact math + arbitrary metrics + need_data + verify)
# ---------------------------------------------------------------------------


def test_period_compare_changhai_exact_observed_and_common_34_grids():
    evidence_no_det = asyncio.run(_load_changhai_sample_evidence(include_details=False))
    evidence_full = asyncio.run(_load_changhai_sample_evidence(include_details=True))
    op = get_operator("period_compare")
    assert op is not None

    # 1. Observed comparison: exact -4.04% drop with varying observed grid counts
    assert op.check_requirements(evidence_no_det, {"common_only": False}) is None
    observed = op.compute(evidence_no_det, {"common_only": False})
    assert observed["metric"] == "charge_load_kw"
    assert observed["unit"] == "kW"
    assert observed["certified"] is True
    assert observed["facts"]["observed_counts"] == [39, 39, 39, 40, 40, 37]
    assert observed["facts"]["change_pct"] == -4.04
    assert observed["facts"]["direction"] == "下降"
    assert observed["facts"]["days"] == 5
    assert observed["facts"]["baseline_kw"] == observed["facts"]["baseline_value"]
    assert observed["facts"]["current_kw"] == observed["facts"]["current_value"]
    assert any("缺测" in lim for lim in observed["limitations"])
    assert op.verify(observed, evidence_no_det) is True

    # 2. Requesting common_only without details triggers structured need_data
    need = op.check_requirements(evidence_no_det, {"common_only": True})
    assert need is not None
    assert need["goal"] == "details"
    assert need["scope"] == SCOPE_CHANGHAI
    assert need["window"] == evidence_no_det["latest"]["window"]
    assert need["days"] == 5
    assert need["metric"] == "charge_load_kw"
    assert isinstance(need["question"], str) and "长海路街道" in need["question"]

    # 3. With details: exact +1.56% rise across 34 common grids (100_122 measured 0 is real, not missing!)
    assert op.check_requirements(evidence_full, {"common_only": True}) is None
    common = op.compute(evidence_full, {"common_only": True})
    facts = common["facts"]
    assert facts["common_count"] == 34
    assert facts["change_pct"] == 1.56
    assert facts["direction"] == "上升"
    assert facts["observed_change_pct"] == -4.04
    assert facts["observed_direction"] == "下降"
    assert facts["direction_diverged"] is True
    assert "100_122" in facts["common_grid_ids"]
    assert any("方向不同" in lim for lim in common["limitations"])
    assert op.verify(common, evidence_full) is True

    # 4. Tampered facts MUST be caught by verify()
    for field, bad_val in (
        ("change_pct", -4.04),
        ("common_count", 33),
        ("direction", "下降"),
        ("baseline_value", facts["baseline_value"] + 10.0),
        ("current_value", facts["current_value"] - 5.0),
    ):
        tampered = copy.deepcopy(common)
        tampered["facts"][field] = bad_val
        assert op.verify(tampered, evidence_full) is False, f"verify missed tamper on {field}"

    tampered_row = copy.deepcopy(common)
    tampered_row["rows"][-1]["charge_load_kw"] += 1.0
    assert op.verify(tampered_row, evidence_full) is False


def test_period_compare_generalized_energy_kwh_veh_count_load_ratio_and_zero_baseline():
    op = get_operator("period_compare")
    assert op is not None

    # A. energy_kwh observed & common-grid comparison
    win = {"date": "2026-09-07", "slot": 73}
    scope = {"district": "浦东新区", "street": "张江镇"}
    energy_ev = {
        "history": {
            "evidence_id": "e.hist",
            "scope": scope,
            "window": win,
            "unit": "kWh",
            "metric": "energy_kwh",
            "status": "ok",
            "rows": [
                {"date": "2026-09-05", "energy_kwh": 100.0, "observed_count": 2, "grid_count": 3},
                {"date": "2026-09-06", "energy_kwh": 120.0, "observed_count": 3, "grid_count": 3},
                {"date": "2026-09-07", "energy_kwh": 110.0, "observed_count": 2, "grid_count": 3},
            ],
        },
        "details": {
            "evidence_id": "e.det",
            "scope": scope,
            "window": win,
            "unit": "kWh",
            "metric": "energy_kwh",
            "status": "ok",
            "rows": [
                # g1 is 0.0 (real observed zero!), g2 is common, g3 missing on 09-05 and 09-07
                {"date": "2026-09-05", "grid_id": "g1", "energy_kwh": 0.0, "missing_power": 0},
                {"date": "2026-09-05", "grid_id": "g2", "energy_kwh": 100.0, "missing_power": 0},
                {"date": "2026-09-05", "grid_id": "g3", "energy_kwh": None, "missing_power": 1},
                {"date": "2026-09-06", "grid_id": "g1", "energy_kwh": 0.0, "missing_power": 0},
                {"date": "2026-09-06", "grid_id": "g2", "energy_kwh": 90.0, "missing_power": 0},
                {"date": "2026-09-06", "grid_id": "g3", "energy_kwh": 30.0, "missing_power": 0},
                {"date": "2026-09-07", "grid_id": "g1", "energy_kwh": 0.0, "missing_power": 0},
                {"date": "2026-09-07", "grid_id": "g2", "energy_kwh": 110.0, "missing_power": 0},
                {"date": "2026-09-07", "grid_id": "g3", "energy_kwh": None, "missing_power": 1},
            ],
        },
    }
    res_obs = op.compute({"history": energy_ev["history"]}, {"metric": "energy_kwh"})
    assert res_obs["metric"] == "energy_kwh"
    assert res_obs["unit"] == "kWh"
    # Baseline = (100+120)/2 = 110, Current = 110 -> 0.0% 持平
    assert res_obs["facts"]["baseline_value"] == 110.0
    assert res_obs["facts"]["change_pct"] == 0.0
    assert res_obs["facts"]["direction"] == "持平"
    assert "baseline_kw" not in res_obs["facts"]
    assert op.verify(res_obs, {"history": energy_ev["history"]}) is True

    res_com = op.compute(energy_ev, {"metric": "energy_kwh", "common_only": True})
    # Common grids = {g1, g2}: 09-05=100, 09-06=90 -> baseline=95, current=110 -> +15.79%
    assert res_com["facts"]["common_count"] == 2
    assert res_com["facts"]["common_grid_ids"] == ["g1", "g2"]
    assert res_com["facts"]["baseline_value"] == 95.0
    assert res_com["facts"]["current_value"] == 110.0
    assert res_com["facts"]["change_pct"] == 15.79
    assert res_com["facts"]["direction"] == "上升"
    assert res_com["facts"]["direction_diverged"] is True
    assert op.verify(res_com, energy_ev) is True

    # B. veh_count respects missing_vehicle even when missing_power=1
    veh_ev = {
        "history": {
            "evidence_id": "v.hist",
            "scope": scope,
            "window": win,
            "unit": "辆",
            "metric": "veh_count",
            "status": "ok",
            "rows": [
                {"date": "2026-09-06", "veh_count": 50.0, "observed_count": 2, "grid_count": 2},
                {"date": "2026-09-07", "veh_count": 60.0, "observed_count": 2, "grid_count": 2},
            ],
        },
        "details": {
            "evidence_id": "v.det",
            "scope": scope,
            "window": win,
            "unit": "辆",
            "metric": "veh_count",
            "status": "ok",
            "rows": [
                {"date": "2026-09-06", "grid_id": "g1", "veh_count": 20.0, "missing_power": 1, "missing_vehicle": 0},
                {"date": "2026-09-06", "grid_id": "g2", "veh_count": 30.0, "missing_power": 0, "missing_vehicle": 0},
                {"date": "2026-09-07", "grid_id": "g1", "veh_count": 25.0, "missing_power": 1, "missing_vehicle": 0},
                {"date": "2026-09-07", "grid_id": "g2", "veh_count": 35.0, "missing_power": 0, "missing_vehicle": 0},
            ],
        },
    }
    res_veh = op.compute(veh_ev, {"metric": "veh_count", "common_only": True})
    assert res_veh["unit"] == "辆"
    assert res_veh["facts"]["change_pct"] == 20.0
    assert op.verify(res_veh, veh_ev) is True

    # C. load_ratio non-additive weighted common-grid comparison
    ratio_ev = {
        "history": {
            "evidence_id": "r.hist",
            "scope": scope,
            "window": win,
            "unit": "ratio",
            "metric": "load_ratio",
            "status": "ok",
            "rows": [
                {"date": "2026-09-06", "load_ratio": 0.25},
                {"date": "2026-09-07", "load_ratio": 0.50},
            ],
        },
    }
    res_ratio = op.compute(ratio_ev, {"metric": "load_ratio"})
    assert res_ratio["facts"]["change_pct"] == 100.0
    assert op.verify(res_ratio, ratio_ev) is True

    # D. Baseline = 0 reports absolute delta only, change_pct is None
    zero_ev = {
        "history": {
            "evidence_id": "z.hist",
            "scope": scope,
            "window": win,
            "unit": "kWh",
            "metric": "energy_kwh",
            "status": "ok",
            "rows": [
                {"date": "2026-09-05", "energy_kwh": 0.0},
                {"date": "2026-09-06", "energy_kwh": 0.0},
                {"date": "2026-09-07", "energy_kwh": 25.5},
            ],
        }
    }
    res_zero = op.compute(zero_ev, {"metric": "energy_kwh"})
    assert res_zero["facts"]["change_pct"] is None
    assert res_zero["facts"]["delta_value"] == 25.5
    assert any("基线" in lim or "零" in lim for lim in res_zero["limitations"])
    assert op.verify(res_zero, zero_ev) is True

    # E. energy_kwh derived from 15-min charge_load_kw * 0.25 in details + charging_veh_count
    derived_ev = {
        "history": {
            "evidence_id": "d.hist",
            "scope": scope,
            "window": win,
            "unit": "kWh",
            "metric": "energy_kwh",
            "status": "ok",
            "rows": [
                {"date": "2026-09-06", "energy_kwh": 25.0, "observed_count": 1, "grid_count": 1},
                {"date": "2026-09-07", "energy_kwh": 30.0, "observed_count": 1, "grid_count": 1},
            ],
        },
        "details": {
            "evidence_id": "d.det",
            "scope": scope,
            "window": win,
            "unit": "kWh",
            "metric": "energy_kwh",
            "status": "ok",
            "rows": [
                {"date": "2026-09-06", "grid_id": "g1", "charge_load_kw": 100.0, "missing_power": 0},
                {"date": "2026-09-07", "grid_id": "g1", "charge_load_kw": 120.0, "missing_power": 0},
            ],
        },
    }
    res_derived = op.compute(derived_ev, {"metric": "energy_kwh", "common_only": True})
    assert res_derived["facts"]["change_pct"] == 20.0
    assert op.verify(res_derived, derived_ev) is True

    # F. Scope mismatch and unit mismatch are strictly rejected
    bad_scope = copy.deepcopy(energy_ev)
    bad_scope["details"]["scope"] = {"district": "杨浦区"}
    with pytest.raises(ValueError, match="范围不一致"):
        op.compute(bad_scope, {"metric": "energy_kwh", "common_only": True})

    bad_unit = copy.deepcopy(energy_ev)
    bad_unit["details"]["unit"] = "kW"
    with pytest.raises(ValueError, match="单位不一致"):
        op.compute(bad_unit, {"metric": "energy_kwh", "common_only": True})


# ---------------------------------------------------------------------------
# 3. Forecast Risk Operator (Overload + Queue dual risk + dynamic thresholds + verify)
# ---------------------------------------------------------------------------


def _make_dual_forecast_evidence(*, target_slots: list[int] | None = None, latest_grids: int | None = 4) -> dict[str, Any]:
    slots = target_slots or [80, 81]
    rows: list[dict[str, Any]] = []
    for idx, slot in enumerate(slots, start=1):
        # g_overload: 498 > 520 * 0.9 (=468) -> overload (task book §5.3 exact example)
        # g_queue: 200 <= 520*0.9, 46 > 50 * 0.8 (=40) -> queue (task book §5.3 exact example)
        # g_both: 500 > 520*0.9 AND 45 > 50*0.8 -> overload (dual risk noted)
        # g_normal: 300 <= 520*0.9 AND 20 <= 50*0.8 -> normal
        rows.extend([
            {
                "grid_id": "g_overload",
                "target_date": DAY,
                "target_slot": slot,
                "horizon": idx,
                "predicted_charge_load_kw": 498.0,
                "capacity_kw": 520.0,
                "predicted_charging_veh_count": 20.0,
                "pile_count": 50,
                "overload_threshold": 0.9,
                "queue_threshold": 0.8,
                "model_name": "swin_moe",
                "issued_at": "2026-09-07T19:45:00+08:00",
                "batch_id": "b-0907",
            },
            {
                "grid_id": "g_queue",
                "target_date": DAY,
                "target_slot": slot,
                "horizon": idx,
                "predicted_charge_load_kw": 200.0,
                "capacity_kw": 520.0,
                "predicted_charging_veh_count": 46.0,
                "pile_count": 50,
                "overload_threshold": 0.9,
                "queue_threshold": 0.8,
                "model_name": "swin_moe",
                "issued_at": "2026-09-07T19:45:00+08:00",
                "batch_id": "b-0907",
            },
            {
                "grid_id": "g_both",
                "target_date": DAY,
                "target_slot": slot,
                "horizon": idx,
                "predicted_charge_load_kw": 500.0 if slot == slots[0] else 310.0,
                "capacity_kw": 520.0,
                "predicted_charging_veh_count": 45.0 if slot == slots[0] else 10.0,
                "pile_count": 50,
                "overload_threshold": 0.9,
                "queue_threshold": 0.8,
                "model_name": "swin_moe",
                "issued_at": "2026-09-07T19:45:00+08:00",
                "batch_id": "b-0907",
            },
            {
                "grid_id": "g_normal",
                "target_date": DAY,
                "target_slot": slot,
                "horizon": idx,
                "predicted_charge_load_kw": 300.0,
                "capacity_kw": 520.0,
                "predicted_charging_veh_count": 20.0,
                "pile_count": 50,
                "overload_threshold": 0.9,
                "queue_threshold": 0.8,
                "model_name": "swin_moe",
                "issued_at": "2026-09-07T19:45:00+08:00",
                "batch_id": "b-0907",
            },
        ])
    ev: dict[str, Any] = {
        "forecast": {
            "evidence_id": "t2.forecast",
            "scope": SCOPE_CHANGHAI,
            "window": {"date": DAY, "slot": slots[0], "target_slots": slots, "horizon": len(slots)},
            "unit": "kW",
            "metric": "predicted_charge_load_kw",
            "coverage": {
                "rows": len(rows),
                "grid_count": 4,
                "model": "swin_moe",
                "issued_at": "2026-09-07T19:45:00+08:00",
                "batch_id": "b-0907",
            },
            "rows": rows,
            "status": "ok",
            "mode": "real",
            "actual_source": "cpw_app.ads_forecast",
        }
    }
    if latest_grids is not None:
        ev["latest"] = {
            "evidence_id": "t2.latest",
            "scope": SCOPE_CHANGHAI,
            "window": {"date": DAY, "slot": 79},
            "unit": "kW",
            "coverage": {"grid_count": latest_grids, "observed_count": latest_grids},
            "rows": [{"date": DAY, "slot": 79, "charge_load_kw": 1200.0}],
            "status": "ok",
            "mode": "real",
            "actual_source": "cpw_app.rt_grid_15min",
        }
    return ev


def test_forecast_risk_overload_and_queue_dual_thresholds_and_verify():
    op = get_operator("forecast_risk")
    assert op is not None
    ev = _make_dual_forecast_evidence(target_slots=[80, 81], latest_grids=4)

    # 1. Default thresholds: 0.9 overload, 0.8 queue
    res = op.compute(ev, {})
    facts = res["facts"]
    assert facts["overload_enabled"] is True and facts["queue_enabled"] is True
    assert facts["overload_threshold"] == 0.9 and facts["queue_threshold"] == 0.8
    # Slot 80: g_overload + g_both -> 2 overload, g_queue -> 1 queue, g_normal -> 1 normal
    # Slot 81: g_overload -> 1 overload, g_queue -> 1 queue, g_both + g_normal -> 2 normal
    assert facts["overload_count"] == 3
    assert facts["queue_count"] == 2
    assert facts["risk_count"] == 5
    assert facts["overload_by_slot"] == {"80": ["g_both", "g_overload"], "81": ["g_overload"]}
    assert facts["queue_by_slot"] == {"80": ["g_queue"], "81": ["g_queue"]}
    assert facts["dual_risk_cells"] == ["80:g_both"]
    assert op.verify(res, ev) is True

    # 2. Dynamic thresholds lowered (0.55 overload, 0.35 queue) -> g_normal (300/520=57.7%) becomes overload!
    res_strict = op.compute(ev, {"overload_ratio": 0.55, "queue_ratio": 0.35})
    assert res_strict["facts"]["overload_count"] == 6  # g_overload(2), g_both(2), g_normal(2)
    assert res_strict["facts"]["queue_count"] == 2     # g_queue(2)
    assert op.verify(res_strict, ev) is True

    # 3. Dynamic thresholds raised (0.99 overload, 0.99 queue) -> 0 warnings!
    res_loose = op.compute(ev, {"overload_ratio": 0.99, "queue_ratio": 0.99})
    assert res_loose["facts"]["overload_count"] == 0
    assert res_loose["facts"]["queue_count"] == 0
    assert op.verify(res_loose, ev) is True

    # 4. Strict coverage check catches mismatch against latest grid count
    bad_cov_ev = _make_dual_forecast_evidence(target_slots=[80], latest_grids=5)
    with pytest.raises(ValueError, match="网格覆盖不一致"):
        op.compute(bad_cov_ev, {})

    # 5. Horizon > 4 rejected
    bad_horizon_ev = _make_dual_forecast_evidence(target_slots=[80, 81, 82, 83, 84], latest_grids=4)
    with pytest.raises(ValueError, match="1~4"):
        op.compute(bad_horizon_ev, {})

    # 6. Overload-only fallback (no queue fields), placeholder rejection, and invalid capacity rejection
    overload_only_ev = {
        "forecast": {
            "evidence_id": "f.only",
            "scope": SCOPE_CHANGHAI,
            "window": {"date": DAY, "slot": 80, "target_slots": [80], "horizon": 1},
            "unit": "kW",
            "coverage": {"grid_count": 2, "model": "sample", "issued_at": "2026-09-07T19:30:00+08:00", "batch_id": "b1"},
            "rows": [
                {"grid_id": "g1", "target_slot": 80, "predicted_charge_load_kw": 95.0, "capacity_kw": 100.0, "overload_threshold": 0.9},
                {"grid_id": "g2", "target_slot": 80, "predicted_charge_load_kw": 50.0, "capacity_kw": 100.0, "overload_threshold": 0.9},
            ],
            "status": "ok",
            "mode": "real",
        }
    }
    res_ov_only = op.compute(overload_only_ev, {})
    assert res_ov_only["facts"]["overload_count"] == 1
    assert res_ov_only["facts"]["queue_enabled"] is False
    assert any("仅评估过载风险" in lim for lim in res_ov_only["limitations"])
    assert op.verify(res_ov_only, overload_only_ev) is True

    placeholder_ev = copy.deepcopy(overload_only_ev)
    placeholder_ev["forecast"]["mode"] = "placeholder"
    with pytest.raises(ValueError, match="占位"):
        op.compute(placeholder_ev, {})

    zero_cap_ev = copy.deepcopy(overload_only_ev)
    zero_cap_ev["forecast"]["rows"][0]["capacity_kw"] = 0.0
    with pytest.raises(ValueError, match="容量"):
        op.compute(zero_cap_ev, {})

    # 7. Tampered facts or warning labels caught by verify()
    for tamper_fn in (
        lambda d: d["facts"].__setitem__("overload_count", 2),
        lambda d: d["facts"].__setitem__("queue_count", 0),
        lambda d: d["facts"]["queue_by_slot"].__setitem__("80", []),
        lambda d: d["rows"][0].__setitem__("warning", "正常"),
        lambda d: d["rows"][0].__setitem__("risk", "normal"),
        lambda d: d["facts"].__setitem__("overload_threshold", 0.5),
    ):
        tampered = copy.deepcopy(res)
        tamper_fn(tampered)
        assert op.verify(tampered, ev) is False


# ---------------------------------------------------------------------------
# 4. Fault Missing Operator (slot 69-80 dual denominators + zero vs missing + dual capacity 2.83%)
# ---------------------------------------------------------------------------


def test_fault_missing_dual_denominators_zero_vs_missing_and_dual_capacity():
    op = get_operator("fault_missing")
    assert op is not None

    evidence = {
        "quality": {
            "evidence_id": "q.qual",
            "status": "ok",
            "rows": [
                {
                    "date": DAY,
                    "metric_key": "outage_missing_rate_all",
                    "numerator": 10519,
                    "denominator": 337320,
                    "metric_value": 0.031184,
                    "unit": "ratio",
                    "source_table": "dws_panel",
                },
                {
                    "date": DAY,
                    "metric_key": "outage_missing_rate_piled",
                    "numerator": 10519,
                    "denominator": 60000,
                    "metric_value": 0.175317,
                    "unit": "ratio",
                    "source_table": "dws_panel",
                },
            ],
        },
        "panel": {
            "evidence_id": "q.panel",
            "status": "ok",
            "rows": [
                # Fault window slot 69: 1 missing, 1 real zero, 2 positive (out of 4 piled grids)
                {"date": DAY, "slot": 69, "grid_id": "g1", "charge_load_kw": None, "missing_power": 1},
                {"date": DAY, "slot": 69, "grid_id": "g2", "charge_load_kw": 0.0, "missing_power": 0},
                {"date": DAY, "slot": 69, "grid_id": "g3", "charge_load_kw": 45.0, "missing_power": 0},
                {"date": DAY, "slot": 69, "grid_id": "g4", "charge_load_kw": 60.0, "missing_power": 0},
                # Fault window slot 70: 2 missing, 1 real zero, 1 positive
                {"date": DAY, "slot": 70, "grid_id": "g1", "charge_load_kw": None, "missing_power": 1},
                {"date": DAY, "slot": 70, "grid_id": "g2", "charge_load_kw": None, "missing_power": 1},
                {"date": DAY, "slot": 70, "grid_id": "g3", "charge_load_kw": 0.0, "missing_power": 0},
                {"date": DAY, "slot": 70, "grid_id": "g4", "charge_load_kw": 55.0, "missing_power": 0},
                # Outside fault window slot 68: 0 missing, 1 real zero, 3 positive
                {"date": DAY, "slot": 68, "grid_id": "g1", "charge_load_kw": 0.0, "missing_power": 0},
                {"date": DAY, "slot": 68, "grid_id": "g2", "charge_load_kw": 30.0, "missing_power": 0},
                {"date": DAY, "slot": 68, "grid_id": "g3", "charge_load_kw": 40.0, "missing_power": 0},
                {"date": DAY, "slot": 68, "grid_id": "g4", "charge_load_kw": 50.0, "missing_power": 0},
            ],
        },
        "capacity": {
            "evidence_id": "q.cap",
            "status": "ok",
            "rows": [
                {"status": "正常", "capacity_kw": 6972965.0, "pile_count": 54987},
                {"status": "故障", "capacity_kw": 70000.0, "pile_count": 587},
                {"status": "检修", "capacity_kw": 68000.0, "pile_count": 572},
                {"status": "离线", "capacity_kw": 65179.0, "pile_count": 562},
            ],
        },
    }

    res = op.compute(evidence, {"full_grid_count": 20})
    facts = res["facts"]

    # Dual denominator missing rates from ads_quality
    assert facts["full_grid_missing_rate_pct"] == 3.12
    assert facts["piled_missing_rate_pct"] == 17.53

    # Panel fault-window missing + zero-vs-missing distinction
    assert facts["fault_window"] == [69, 80]
    assert facts["fault_window_missing_power"] == 3  # slot 69 (1) + slot 70 (2)
    assert facts["outside_window_missing_power"] == 0
    assert facts["fault_window_missing_share_pct"] == 100.0
    assert facts["fault_window_piled_missing_rate_pct"] == 37.5   # 3 / 8
    assert facts["fault_window_full_missing_rate_pct"] == 7.5     # 3 / (20 * 2)
    assert facts["zero_value_count"] == 3       # strictly NOT missing!
    assert facts["positive_value_count"] == 6
    assert facts["missing_value_count"] == 3
    assert facts["peak_missing_slot"] == 70

    # Dual capacity exact 2.83% difference (7,176,144 vs 6,972,965)
    assert facts["all_capacity_kw"] == 7176144.0
    assert facts["normal_capacity_kw"] == 6972965.0
    assert facts["capacity_diff_kw"] == 203179.0
    assert facts["capacity_diff_pct"] == 2.83
    assert facts["dual_capacity"]["all_pile_count"] == 56708
    assert facts["dual_capacity"]["normal_pile_count"] == 54987

    assert op.verify(res, evidence) is True

    # Tampered facts caught
    for field, bad_val in (
        ("capacity_diff_pct", 5.0),
        ("fault_window_missing_power", 0),
        ("zero_value_count", 0),
        ("piled_missing_rate_pct", 10.0),
    ):
        tampered = copy.deepcopy(res)
        tampered["facts"][field] = bad_val
        assert op.verify(tampered, evidence) is False


# ---------------------------------------------------------------------------
# 5. Supply Gap Operator (Ranking + District Grouping + Piled Idle + §2.5 Caveat)
# ---------------------------------------------------------------------------


def test_supply_gap_ranking_idle_filtering_and_zero_pile_degradation_caveat():
    op = get_operator("supply_gap")
    assert op is not None

    evidence = {
        "gap": {
            "evidence_id": "s.gap",
            "status": "ok",
            "rows": [
                # Zero-pile high demand grid (corrected formula)
                {"grid_id": "g_zero_1", "district": "浦东新区", "street": "张江镇", "gap_score": 78.5, "demand_score": 80.0, "supply_score": 0.0, "pressure_score": 0.0, "idle_score": 100.0, "pile_count": 0, "load_ratio": None},
                {"grid_id": "g_piled_1", "district": "浦东新区", "street": "陆家嘴街道", "gap_score": 72.0, "demand_score": 75.0, "supply_score": 40.0, "pressure_score": 77.5, "idle_score": 22.5, "pile_count": 30, "load_ratio": 0.12},
                {"grid_id": "g_piled_idle", "district": "奉贤区", "street": "南桥镇", "gap_score": 35.0, "demand_score": 20.0, "supply_score": 80.0, "pressure_score": 2.0, "idle_score": 98.0, "pile_count": 24, "load_ratio": 0.002},
                {"grid_id": "g_piled_low", "district": "杨浦区", "street": "长海路街道", "gap_score": 61.5, "demand_score": 60.0, "supply_score": 50.0, "pressure_score": 73.3, "idle_score": 26.7, "pile_count": 15, "load_ratio": 0.005},
            ],
        }
    }

    res = op.compute(evidence, {"high_gap_threshold": 60.0})
    facts = res["facts"]
    assert facts["top_grid"] == "g_zero_1"
    assert facts["top_gap_score"] == 78.5
    assert facts["high_gap_count"] == 3  # 78.5, 72.0, 61.5
    assert facts["zero_pile_gap_count"] == 1
    assert facts["degeneracy_old_formula_detected"] is False
    # District summary grouped accurately: 浦东新区 has 2 high-gap grids, 杨浦区 has 1, 奉贤区 has 0
    assert facts["district_summary"][0]["district"] == "浦东新区"
    assert facts["district_summary"][0]["high_gap_grid_count"] == 2
    # Idle candidates MUST exclude g_zero_1 (pile_count == 0) even though idle_score == 100!
    idle_ids = [c["grid_id"] for c in facts["idle_candidates"]]
    assert "g_zero_1" not in idle_ids
    assert idle_ids[0] == "g_piled_idle"
    # Zero-pile formula degradation caveat present
    assert "25.0" in facts["zero_pile_degradation_caveat"]
    assert any("退化" in lim for lim in res["limitations"])
    # Low-utilization share: g_piled_idle (0.002) and g_piled_low (0.005) out of 3 piled grids = 66.67%
    assert facts["low_util_piled_count"] == 2
    assert facts["low_util_piled_pct"] == 66.67

    assert op.verify(res, evidence) is True

    # Old formula degeneracy detection (all zero-pile grids == 25.0)
    old_ev = {
        "gap": {
            "evidence_id": "s.old",
            "status": "ok",
            "rows": [
                {"grid_id": "z1", "district": "崇明区", "street": "城桥镇", "gap_score": 25.0, "pile_count": 0},
                {"grid_id": "z2", "district": "崇明区", "street": "堡镇", "gap_score": 25.0, "pile_count": 0},
            ],
        }
    }
    res_old = op.compute(old_ev, {})
    assert res_old["facts"]["degeneracy_old_formula_detected"] is True
    assert op.verify(res_old, old_ev) is True

    # Tampered facts / sneaking zero-pile grid into idle candidates caught by verify()
    tampered_top = copy.deepcopy(res)
    tampered_top["facts"]["top_grid"] = "g_piled_1"
    assert op.verify(tampered_top, evidence) is False

    tampered_idle = copy.deepcopy(res)
    tampered_idle["facts"]["idle_candidates"][0]["pile_count"] = 0
    assert op.verify(tampered_idle, evidence) is False


# ---------------------------------------------------------------------------
# 6. Multi Compare Operator (Cross-district / Cross-slot / Current Window + verify)
# ---------------------------------------------------------------------------


def test_multi_compare_cross_district_cross_slot_non_additive_and_current():
    op = get_operator("multi_compare")
    assert op is not None

    # A. Cross-district comparison across 2 separate evidence sets
    two_dist_ev = {
        "pudong": {
            "evidence_id": "m.pd",
            "scope": {"district": "浦东新区"},
            "unit": "根",
            "metric": "pile_count",
            "status": "ok",
            "rows": [{"district": "浦东新区", "pile_count": 12000}],
        },
        "yangpu": {
            "evidence_id": "m.yp",
            "scope": {"district": "杨浦区"},
            "unit": "根",
            "metric": "pile_count",
            "status": "ok",
            "rows": [{"district": "杨浦区", "pile_count": 3000}],
        },
    }
    res_pair = op.compute(two_dist_ev, {})
    f = res_pair["facts"]
    assert f["mode"] == "compare"
    assert f["dimension"] == "district"
    assert f["total"] == 15000.0
    assert f["mean"] == 7500.0
    assert f["spread"] == 9000.0
    assert f["max_to_min_ratio"] == 4.0
    assert f["max_item"] == {"label": "浦东新区", "value": 12000.0}
    assert f["min_item"] == {"label": "杨浦区", "value": 3000.0}
    assert f["pairwise"]["diff"] == 9000.0
    assert f["pairwise"]["diff_pct"] == 300.0
    assert res_pair["rows"][0]["share_pct"] == 80.0
    assert res_pair["rows"][1]["share_pct"] == 20.0
    assert op.verify(res_pair, two_dist_ev) is True

    # Tampered share / spread / rank caught
    tampered = copy.deepcopy(res_pair)
    tampered["rows"][0]["share_pct"] = 75.0
    assert op.verify(tampered, two_dist_ev) is False

    # B. Cross-slot comparison (chronological display, ranked by value)
    slot_ev = {
        "slots": {
            "evidence_id": "m.slots",
            "unit": "kW",
            "metric": "charge_load_kw",
            "status": "ok",
            "rows": [
                {"slot": 36, "charge_load_kw": 80000.0},
                {"slot": 72, "charge_load_kw": 200000.0},
                {"slot": 80, "charge_load_kw": 120000.0},
            ],
        }
    }
    res_slots = op.compute(slot_ev, {})
    assert [r["slot"] for r in res_slots["rows"]] == [36, 72, 80]
    assert [r["rank"] for r in res_slots["rows"]] == [3, 1, 2]
    assert res_slots["chart_hint"]["mark"] == "line"
    assert op.verify(res_slots, slot_ev) is True

    # C. Non-additive metric (load_ratio) refuses summing total/share
    ratio_ev = {
        "districts": {
            "evidence_id": "m.ratio",
            "unit": "ratio",
            "metric": "load_ratio",
            "status": "ok",
            "rows": [
                {"district": "浦东新区", "load_ratio": 0.025},
                {"district": "杨浦区", "load_ratio": 0.015},
            ],
        }
    }
    res_ratio = op.compute(ratio_ev, {})
    assert res_ratio["facts"]["total"] is None
    assert "share_pct" not in res_ratio["rows"][0]
    assert op.verify(res_ratio, ratio_ev) is True

    # D. Unit mismatch rejected
    mismatch_ev = copy.deepcopy(two_dist_ev)
    mismatch_ev["yangpu"]["unit"] = "kW"
    with pytest.raises(ValueError, match="单位不一致"):
        op.compute(mismatch_ev, {})

    # E. Single completed-window "current" summary
    cur_ev = {
        "latest": {
            "evidence_id": "m.cur",
            "scope": SCOPE_CHANGHAI,
            "window": {"date": DAY, "slot": 79, "stale": True},
            "unit": "kW",
            "metric": "charge_load_kw",
            "coverage": {"observed_count": 37, "grid_count": 40},
            "status": "ok",
            "rows": [{"date": DAY, "slot": 79, "charge_load_kw": 4728.1, "observed_count": 37, "grid_count": 40}],
        }
    }
    res_cur = op.compute(cur_ev, {"mode": "current"})
    assert res_cur["facts"]["mode"] == "current"
    assert res_cur["facts"]["current_value"] == 4728.1
    assert res_cur["facts"]["current_kw"] == 4728.1
    assert res_cur["chart_hint"]["mark"] == "kpi"
    assert len(res_cur["limitations"]) == 2  # partial coverage + stale
    assert op.verify(res_cur, cur_ev) is True

    tampered_cur = copy.deepcopy(res_cur)
    tampered_cur["facts"]["current_value"] = 5000.0
    assert op.verify(tampered_cur, cur_ev) is False


# ---------------------------------------------------------------------------
# 7. Unified Graph, Auto Selection, LLM common_only Suggestion & Physical Isolation
# ---------------------------------------------------------------------------


def test_unified_analysis_graph_auto_selection_need_data_and_llm_suggestion():
    graph = build_unified_analysis_graph()

    async def run() -> None:
        # 1. Auto-select period_compare + LLM suggests common_only ONLY when question mentions sample/missing cues
        ev_no_det = await _load_changhai_sample_evidence(include_details=False)
        # Inject forbidden fields to verify physical stripping!
        poisoned = copy.deepcopy(ev_no_det)
        poisoned["history"]["sql"] = "SELECT secret_password FROM mysql.user"
        poisoned["history"]["ports"] = object()
        poisoned["history"]["tools"] = {"hive_query": object()}
        poisoned["history"]["credentials"] = "TOP_SECRET"

        class _FakeLLM:
            is_configured = True

        with patch(
            "app.agents.analysis.graph.generate_json",
            AsyncMock(return_value={"common_only": True, "need_data": "details"}),
        ) as mock_gen:
            # Question mentions "缺测" & "影响" -> LLM suggestion accepted -> triggers need_data
            out_need = await graph.ainvoke(
                {
                    "question": "排除缺测影响后长海路街道负荷还在下降吗？",
                    "operator_id": "auto",
                    "attempt": 1,
                    "evidence": poisoned,
                },
                config={"configurable": {"llm_client": _FakeLLM(), "ports": object(), "tools": {}}},
            )
            finding = out_need["finding"]
            assert set(finding.keys()) == STANDARD_FINDING_KEYS
            assert finding["operator_id"] == "period_compare"
            assert finding["status"] == "insufficient"
            assert finding["need_data"] is not None
            assert finding["need_data"]["goal"] == "details"
            assert finding["need_data"]["days"] == 5
            assert finding["need_data"]["metric"] == "charge_load_kw"
            assert out_need["suggested_by"] == "llm"
            # Verify LLM never received SQL or credentials
            llm_user_prompt = mock_gen.await_args.args[1]
            assert "SELECT" not in llm_user_prompt
            assert "TOP_SECRET" not in llm_user_prompt

            # Question does NOT mention sample/missing cues -> LLM common_only flip is blocked!
            out_obs = await graph.ainvoke(
                {
                    "question": "长海路街道最新负荷比前五天同期怎样？",
                    "operator_id": "auto",
                    "attempt": 1,
                    "evidence": poisoned,
                },
                config={"configurable": {"llm_client": _FakeLLM()}},
            )
            assert out_obs["finding"]["status"] == "ok"
            assert out_obs["finding"]["facts"]["change_pct"] == -4.04
            assert out_obs["finding"]["facts"]["common_only"] is False

        # 2. Attempt 2 with details completes common-grid comparison
        ev_full = await _load_changhai_sample_evidence(include_details=True)
        out_common = await graph.ainvoke(
            {
                "question": "只比较六天都有记录的网格呢？",
                "operator_id": "period_compare",
                "params": {"common_only": True},
                "attempt": 2,
                "evidence": ev_full,
            }
        )
        f_com = out_common["finding"]
        assert set(f_com.keys()) == STANDARD_FINDING_KEYS
        assert f_com["status"] == "ok"
        assert f_com["facts"]["common_count"] == 34
        assert f_com["facts"]["change_pct"] == 1.56
        assert get_operator("period_compare").verify(f_com, ev_full) is True

        # 3. Auto-select forecast_risk, fault_missing, supply_gap, and multi_compare (multi + current)
        ev_fc = _make_dual_forecast_evidence(target_slots=[80], latest_grids=4)
        out_fc = await graph.ainvoke({"question": "下个时段有过载或排队风险吗？", "operator_id": "auto", "evidence": ev_fc})
        assert set(out_fc["finding"].keys()) == STANDARD_FINDING_KEYS
        assert out_fc["finding"]["operator_id"] == "forecast_risk"
        assert out_fc["finding"]["status"] == "ok"
        assert out_fc["finding"]["facts"]["overload_count"] == 2
        assert out_fc["finding"]["facts"]["queue_count"] == 1
        assert get_operator("forecast_risk").verify(out_fc["finding"], ev_fc) is True

        ev_fm = {
            "capacity": {
                "evidence_id": "fm.cap",
                "status": "ok",
                "rows": [{"all_capacity_kw": 7176144.0, "normal_capacity_kw": 6972965.0}],
            },
            "actual": {
                "evidence_id": "fm.act",
                "status": "ok",
                "rows": [{"slot": 69, "charge_load_kw": 120000.0}, {"slot": 70, "charge_load_kw": 130000.0}],
            },
            "baseline": {
                "evidence_id": "fm.base",
                "status": "ok",
                "rows": [{"slot": 69, "baseline_load_kw": 150000.0}, {"slot": 70, "baseline_load_kw": 150000.0}],
            },
        }
        out_fm = await graph.ainvoke({"question": "容量双口径和故障窗口偏差如何？", "operator_id": "auto", "evidence": ev_fm})
        assert set(out_fm["finding"].keys()) == STANDARD_FINDING_KEYS
        assert out_fm["finding"]["operator_id"] == "fault_missing"
        assert out_fm["finding"]["status"] == "ok"
        assert out_fm["finding"]["facts"]["capacity_diff_pct"] == 2.83
        assert out_fm["finding"]["facts"]["window_deviation_kw"] == -25000.0
        assert get_operator("fault_missing").verify(out_fm["finding"], ev_fm) is True

        ev_sg = {
            "gap": {
                "evidence_id": "sg.1",
                "status": "ok",
                "rows": [
                    {"grid_id": "g1", "district": "浦东新区", "street": "张江镇", "gap_score": 82.0, "pile_count": 0},
                    {"grid_id": "g2", "district": "杨浦区", "street": "长海路街道", "gap_score": 65.0, "idle_score": 80.0, "pile_count": 12, "load_ratio": 0.008},
                ],
            }
        }
        out_sg = await graph.ainvoke({"question": "哪里最该扩容？", "operator_id": "auto", "evidence": ev_sg})
        assert set(out_sg["finding"].keys()) == STANDARD_FINDING_KEYS
        assert out_sg["finding"]["operator_id"] == "supply_gap"
        assert out_sg["finding"]["status"] == "ok"
        assert out_sg["finding"]["facts"]["top_grid"] == "g1"
        assert get_operator("supply_gap").verify(out_sg["finding"], ev_sg) is True

        ev_cur = {
            "latest": {
                "evidence_id": "cur.1",
                "scope": SCOPE_CHANGHAI,
                "window": {"date": DAY, "slot": 79},
                "unit": "kW",
                "metric": "charge_load_kw",
                "status": "ok",
                "rows": [{"date": DAY, "slot": 79, "charge_load_kw": 4728.1}],
            }
        }
        out_cur = await graph.ainvoke({"question": "长海路街道最新负荷是多少？", "operator_id": "auto", "evidence": ev_cur})
        assert set(out_cur["finding"].keys()) == STANDARD_FINDING_KEYS
        assert out_cur["finding"]["operator_id"] == "multi_compare"
        assert out_cur["finding"]["status"] == "ok"
        assert out_cur["finding"]["facts"]["mode"] == "current"
        assert out_cur["finding"]["facts"]["current_value"] == 4728.1
        assert get_operator("multi_compare").verify(out_cur["finding"], ev_cur) is True

        # 4. Unknown operator returns standardized error finding (never crashes)
        out_err = await graph.ainvoke({"question": "测试", "operator_id": "nonexistent_op", "evidence": ev_fc})
        assert set(out_err["finding"].keys()) == STANDARD_FINDING_KEYS
        assert out_err["finding"]["status"] == "error"
        assert out_err["finding"]["error"]

    asyncio.run(run())


def test_physical_tool_isolation_state_sanitization_and_zero_db_imports():
    # 1. AnalysisState declares NO ports, tools, sql, credentials, db fields
    forbidden_state_fields = {"ports", "tools", "sql", "credentials", "db", "connection", "engine"}
    assert forbidden_state_fields.isdisjoint(set(AnalysisState.__annotations__.keys()))

    # 2. sanitize_evidence_map strips all non-whitelisted fields
    dirty = {
        "x": {
            "evidence_id": "e1",
            "scope": {"district": "杨浦区"},
            "window": {"date": DAY, "slot": 79},
            "unit": "kW",
            "metric": "charge_load_kw",
            "coverage": {"rows": 1},
            "rows": [{"charge_load_kw": 100.0}],
            "status": "ok",
            "mode": "real",
            "actual_source": "cpw_app.dws_panel",
            # Forbidden extras
            "sql": "SELECT * FROM dws_panel",
            "ports": object(),
            "tools": {"hive_query": object()},
            "credentials": "pw123",
            "trace": {"sql": "SELECT 1"},
        }
    }
    clean = sanitize_evidence_map(dirty)
    assert set(clean["x"].keys()) == ALLOWED_EVIDENCE_KEYS
    for bad in ("sql", "ports", "tools", "credentials", "trace"):
        assert bad not in clean["x"]

    # 3. Static AST import audit of EVERY Python file under backend/app/agents/analysis/
    analysis_dir = Path(__file__).resolve().parents[2] / "app" / "agents" / "analysis"
    forbidden_prefixes = (
        "app.data_sources",
        "app.agents.tools",
        "app.agents.hive",
        "app.agents.hbase",
        "app.agents.realtime",
        "app.agents.query",
        "app.agents.guard",
        "app.services.forecast.service",
        "pymysql",
        "sqlite3",
        "sqlglot",
    )
    py_files = list(analysis_dir.rglob("*.py"))
    assert len(py_files) >= 8
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"Physical isolation violated in {py_file.name}: import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"Physical isolation violated in {py_file.name}: from {node.module} import ..."
                )


def test_legacy_build_analysis_graph_remains_backward_compatible():
    graph = build_analysis_graph()

    async def run() -> None:
        ev = await _load_changhai_sample_evidence(include_details=True)
        res = await graph.ainvoke(
            {"question": "共同网格对比", "goal": "common", "attempt": 1, "evidence": ev},
            config={"configurable": {"llm_client": None}},
        )
        assert res["finding"]["status"] == "ok"
        assert res["finding"]["facts"]["common_count"] == 34
        assert res["finding"]["facts"]["change_pct"] == 1.56

    asyncio.run(run())
