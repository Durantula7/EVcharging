"""Curve checks use the same sanitized receipts as fresh and historical analysis tasks."""
import asyncio
from copy import deepcopy

import pytest

from app.agents.analysis import get_operator
from app.agents.analysis.compute import compute_finding
from app.agents.local_ports import SamplePorts

DAY, PREVIOUS = "2026-09-07", "2026-09-06"
SCOPE = {"district": "杨浦区", "street": "长海路街道"}


def receipt(day, values, first=69):
    return dict(evidence_id="ev-" + day, scope=SCOPE.copy(), window={"date": day},
                unit="kW", metric="charge_load_kw", status="ok", mode="mock",
                rows=[dict(slot=n, charge_load_kw=v) for n, v in enumerate(values, first)])


def analyze(evidence, **params):
    return compute_finding("curve_diagnostics", evidence, params)


def test_changhai_history_two_days_in_reversed_order_and_reverification():
    ports = SamplePorts()
    evidence = {}
    try:
        for day in [PREVIOUS, DAY]:
            rows = asyncio.run(ports.street_scan(**SCOPE, date=day))["rows"]
            evidence[f"curve.{day}"] = {**receipt(day, []), "rows": rows[::-1]}
    finally:
        ports.db.close()
    # Receipts are now static. No access to the ports remains possible.
    original = deepcopy(evidence)
    finding = analyze(evidence, slot_window=[69, 80], target_date=DAY, baseline_dates=[PREVIOUS])
    assert finding["status"] == "ok", finding["error"]
    from app.agents.analysis.operators.curve_diagnostics import curve_summary

    facts = finding["facts"]
    assert facts["date"] == DAY and facts["baseline_dates"] == [PREVIOUS]
    assert [r["slot"] for r in finding["rows"]] == list(range(69, 81))
    assert facts["paired_slots"] == 12 and facts["partial_slots"] == [79]
    assert (facts["rise_slot"], facts["rise_kw"], facts["drop_slot"], facts["drop_kw"]) == (79, 2685.1, 80, -2765.1)
    assert facts["rise_pct"] == round(2685.1 / 2043 * 100, 2)
    assert facts["drop_pct"] == round(-2765.1 / 4728.1 * 100, 2)
    assert (facts["largest_gap_slot"], facts["largest_gap_kw"]) == (79, -268.32)
    assert facts["baseline_rise_delta_kw"] == 2946.42
    assert facts["baseline_drop_delta_kw"] == -3026.42
    summary = curve_summary(facts)
    for fragment in ("17:00", "19:15", "19:30", "19:45", "4,728.10", "4,996.42", "268.32", "缺测"):
        assert fragment in summary
    assert "导致" not in summary
    assert evidence == original
    op = get_operator("curve_diagnostics")
    assert op.verify(finding, evidence)
    for path, key in [("facts", "rise_pct"), ("facts", "baseline_mean_kw"), ("rows", "delta_kw")]:
        forged = deepcopy(finding)
        (forged["rows"][1] if path == "rows" else forged[path])[key] = 9999
        assert not op.verify(forged, evidence)


def test_null_and_flagged_gaps_are_not_bridged_and_zero_is_valid():
    current = receipt(DAY, [0, 10, 0, 30, None, 90])
    current["rows"][2]["missing_power"] = 1
    previous = receipt(PREVIOUS, [1, 2, 3, 4, 5, 6])
    finding = analyze({"sql": current, "ref": previous}, slot_window=[69, 74])
    assert finding["status"] == "ok"
    facts = finding["facts"]
    assert facts["missing_slots"] == [71, 73] and facts["observed_slots"] == 4
    assert facts["paired_slots"] == 4 and facts.get("change_pct") is None
    assert facts["trough_kw"] == 0 and facts["rise_kw"] == 10 and facts["rise_pct"] is None
    assert facts.get("drop_slot") is None
    assert [r["delta_kw"] for r in finding["rows"]] == [None, 10, None, None, None, None]
    assert "缺测" in "".join(finding["limitations"])


def test_single_sql_receipt_with_many_days_aligns_by_date_and_slot_not_position():
    series = receipt(DAY, [])
    series["window"] = {"date_range": ["2026-09-05", DAY], "slot_window": [3, 4]}
    for day, values in [(PREVIOUS, [10, 20]), (DAY, [20, 40]), ("2026-09-05", [20, 30])]:
        series["rows"].extend(dict(date=day, slot=s, charge_load_kw=v) for s, v in enumerate(values, 3))
    finding = analyze({"history": series})
    assert finding["operator_id"] == "curve_diagnostics" and finding["status"] == "ok"
    assert [row["baseline_load_kw"] for row in finding["rows"]] == [15, 25]
    assert finding["facts"]["change_pct"] == 50.0
    series["rows"].pop()
    missing = analyze({"history": series})
    assert missing["rows"][1]["baseline_load_kw"] is None
    assert missing["facts"]["paired_slots"] == 1 and missing["facts"].get("change_pct") is None


@pytest.mark.parametrize("invalid", ["duplicate", "fraction", "date", "scope", "metric", "unit", "mode",
                                    "status", "window", "zero_observations", "unknown", "missing_day",
                                    "stale", "completed", "malformed", "row_unit", "day_mismatch"])
def test_incompatible_or_missing_receipts_never_produce_a_comparison(invalid):
    target = receipt(DAY, [10, 20, 30])
    other = receipt(PREVIOUS, [9, 18, 27])
    params = dict(slot_window=[69, 71], target_date=DAY, baseline_dates=[PREVIOUS])
    if invalid == "duplicate":
        other["rows"].append(other["rows"][0])
    elif invalid == "fraction":
        other["rows"][0]["slot"] = 69.4
    elif invalid == "date":
        other["rows"][0]["date"] = DAY
    elif invalid == "scope":
        other["scope"]["street"] = "五角场街道"
    elif invalid == "window":
        params["slot_window"] = [70, 69]
    elif invalid == "zero_observations":
        for row in target["rows"]:
            row["observed_count"] = 0
    elif invalid == "missing_day":
        params["baseline_dates"] = ["2026-09-05", PREVIOUS]
    elif invalid == "unknown":
        params["common_only"] = True
    elif invalid in ("stale", "completed"):
        other["window"][invalid] = invalid == "stale"
    elif invalid == "malformed":
        other["rows"][0] = None
    elif invalid == "row_unit":
        other["rows"][0]["unit"] = "MWh"
    elif invalid == "day_mismatch":
        params["days"] = 2
    else:
        other[invalid] = {"unit": "kWh", "metric": "load_ratio", "mode": "real", "status": "unavailable"}[invalid]
    result = analyze({"a": target, "b": other}, **params)
    assert result["status"] == "insufficient" and result["error"] and not result["rows"]
    if invalid == "missing_day":
        assert result["need_data"]["goal"] == "curve"


def test_explicit_method_selection_never_asks_another_model():
    evidence = {"initial": receipt(DAY, [8, 12, 4])}
    simple = analyze(evidence, method="changes", slot_window=[69, 71])
    assert simple["status"] == "ok" and "peak_kw" not in simple["facts"]
    assert simple["facts"]["rise_kw"] == 4
    combined = analyze(evidence, method="auto", slot_window=[69, 71])
    assert combined["facts"]["peak_kw"] == 12
    invalid = analyze(evidence, method="custom", slot_window=[69, 71])
    assert invalid["status"] == "insufficient"


def test_repeated_historical_id_is_idempotent_but_conflicting_values_are_refused():
    item = receipt(DAY, [0, 40, 5])
    copy = deepcopy(item)
    ev = {"latest": item, "earlier": copy}
    finding = analyze(ev, slot_window=[69, 71])
    assert finding["status"] == "ok" and finding["facts"]["observed_slots"] == 3
    copy["rows"][0]["charge_load_kw"] = 20
    assert analyze(ev, slot_window=[69, 71])["status"] == "insufficient"


def test_extra_checks_extend_the_primary_method_and_keep_comparison_separate():
    from app.agents.analysis.operators.curve_diagnostics import curve_summary
    ev = {"current": receipt(DAY, [20, 60, 40]), "reference": receipt(PREVIOUS, [30, 110, 100])}
    op = get_operator("curve_diagnostics")
    for method, requested, expected in (
        ("changes", ["extrema"], {"changes", "extrema"}),
        ("same_slot", ["changes"], {"changes", "same_slot"}),
        ("overview", [], {"extrema"}),
    ):
        finding = analyze(ev, method=method, checks=requested, slot_window=[69, 71])
        assert set(finding["facts"]["checks"]) == expected
        assert op.verify(finding, ev)
    compared = analyze(ev, method="same_slot", slot_window=[69, 71])["facts"]
    text = curve_summary(compared)
    assert compared["baseline_mean_kw"] == 80 and compared["change_pct"] == -50
    assert "80.00 kW" in text and "下降 50.00%" in text and "17:15" in text
    assert compared["baseline_rise_delta_kw"] == 80
    ev["reference"] = receipt(PREVIOUS, [0, 0, 0])
    zero = analyze(ev, method="same_slot", slot_window=[69, 71])["facts"]
    assert zero["change_pct"] is None and "基准均值为零" in curve_summary(zero)


@pytest.mark.parametrize("spec,expected", [
    (dict(date=DAY, group_by=["slot"]), 96),
    (dict(date=DAY, group_by=["slot"], slot_window=[69, 80]), 12),
    (dict(date_range=[PREVIOUS, DAY], group_by=["date", "slot"], slot_window=[69, 80]), 24),
])
def test_receipts_from_regular_query_dsl_can_be_recomputed_after_the_port_closes(spec, expected):
    from app.agents.evidence.report import verify_and_build_output
    from app.agents.llm import LLMClient
    from app.agents.query.executor import QueryExecutor
    from app.agents.settings import AgentSettings

    ports = SamplePorts()
    task = dict(task_id="A", question="长海路街道分时充电负荷",
                query_spec=dict(metric="charge_load_kw", **SCOPE, **spec))
    config = {"configurable": dict(ports=ports, llm_client=LLMClient(enabled=False),
                                   settings=AgentSettings(_env_file=None, llm_enabled=False))}
    try:
        result = asyncio.run(QueryExecutor().ainvoke({"task": task, "turn_id": "test"}, config))
        receipt = result["evidence"]
        assert receipt["status"] == "ok" and len(receipt["rows"]) == expected
    finally:
        ports.db.close()
    evidence = {"test.A": receipt}
    original = deepcopy(evidence)
    finding = analyze(evidence, slot_window=[69, 80])
    assert finding["status"] == "ok" and get_operator("curve_diagnostics").verify(finding, evidence)
    assert (finding["facts"]["rise_slot"], finding["facts"]["drop_slot"]) == (79, 80)
    card = verify_and_build_output({"role": "analysis", "operator_id": "curve_diagnostics"},
                                   finding=finding, relevant_evidence=evidence)
    assert card["status"] == "ok" and card["table"]["row_count"] == 12
    assert card["link"]["date"] == DAY and card["link"]["street"] == SCOPE["street"]
    assert "19:15" in card["answer"] and "+131.43%" in card["answer"]
    assert evidence == original
    if expected == 24:
        assert finding["facts"]["paired_slots"] == 12
        assert finding["facts"]["largest_gap_kw"] == -268.32
        assert "2,398.87 kW" in card["answer"] and "下降 1.20%" in card["answer"]
    else:
        assert "paired_slots" not in finding["facts"]
