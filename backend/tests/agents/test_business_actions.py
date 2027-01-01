"""Offline end-to-end tests of the five bounded actions, independent of either model."""
import asyncio
from copy import deepcopy

import pytest

from app.agents.business import BUSINESS_SCHEMAS, run_business
from app.agents.evidence.report import verify_and_build_output
from app.agents.local_ports import DAY, SamplePorts
from app.agents.runtime.execution import BUSINESS_TOOLS, SourceConstraint
from app.agents.settings import AgentSettings
from app.agents.tools import build_default_tool_registry

SCOPE = {"district": "杨浦区", "street": "长海路街道"}
LOAD = "compare_realtime_load"
RISK = "analyze_forecast_risk"
FAULT = "diagnose_fault_window"
SUPPLY = "analyze_supply_gap"
CURVE = "analyze_curve"


@pytest.fixture
def cfg():
    ports = SamplePorts()
    try:
        yield dict(turn_id="t1", ports=ports, tools=build_default_tool_registry(ports),
                   settings=AgentSettings(_env_file=None, llm_enabled=False), window_cache={})
    finally:
        ports.db.close()


def call(cfg, name, *, scope=None, **args):
    return asyncio.run(run_business(name, {"objective": "公开业务工具验收", "scope": scope or {}, **args}, cfg))


def ports(cfg):
    return [c["port"] for c in cfg["ports"].calls]


def card(part):
    return verify_and_build_output(part["task"], finding=part["finding"], relevant_evidence=part["evidence"])


def test_business_reads_honor_the_individual_host_binding_or_the_direct_request(cfg):
    args = dict(original_question="只用 Hive 查供需缺口", scope={"district": "杨浦区", "date": DAY})
    assert call(cfg, SUPPLY, **args)[0]["finding"]["status"] == "ok"
    assert set(ports(cfg)) == {"hive"}
    cfg["ports"].calls.clear()
    cfg["bound_source"] = SourceConstraint(preferred="mysql")
    assert call(cfg, SUPPLY, **args)[0]["finding"]["status"] == "ok"
    assert set(ports(cfg)) == {"mysql"}


def test_closed_actions_reject_unregistered_fields_and_bounds_before_read(cfg):
    assert set(BUSINESS_SCHEMAS) == BUSINESS_TOOLS
    for name, schema in BUSINESS_SCHEMAS.items():
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["objective"]
        assert call(cfg, name, sql="unsupported")[0]["finding"]["status"] == "insufficient"
    for tool, invalid in (
        (RISK, {"queue_threshold": .5}), (RISK, {"horizon": True}), (RISK, {"horizon": 5}),
        (RISK, {"scope": {"date": "2026-09-08"}}), (RISK, {"scope": {"slot": 95}, "horizon": 4}),
        (RISK, {"method": "overview", "scope": SCOPE}), (RISK, {"method": "rules", "scope": {"slot": 73}}),
        (RISK, {"method": "risk", "experiment": "blind"}),
        (LOAD, {"baseline_days": 7}), (LOAD, {"scope": {"street": "长海路街道", "district": "浦东新区"}}),
        (LOAD, {"scope": {"slot_window": [1, 2]}}), (LOAD, {"sample_policy": "dynamic"}),
        (FAULT, {"scope": {"date": "2026-09-04"}, "baseline_days": 4}),
        (FAULT, {"scope": {"slot": 69}}), (FAULT, {"scope": {"slot_window": [80, 69]}}),
        (FAULT, {"scope": {"slot_window": [1, 97]}}), (FAULT, {"source": {"required": "hbase"}}),
        (FAULT, {"baseline_start": "2026-09-02", "baseline_end": "2026-09-06", "baseline_days": 4}),
        (SUPPLY, {"top_n": 21}), (SUPPLY, {"scope": {"grid_id": "100_121"}}),
        (SUPPLY, {"source": {"required": "mysql", "exclude": ["mysql"]}}),
        (CURVE, {"method": "calculate"}), (CURVE, {"references": [{"result_id": "expired", "use": "curve"}]}),
    ):
        part, = call(cfg, tool, **invalid)
        assert card(part)["status"] != "ok"
        assert not part["evidence"]
    assert not ports(cfg)


def test_joint_window_and_follow_up_use_exactly_the_required_reads(cfg):
    async def joint():
        args = dict(objective="长海路比较和预测", scope=SCOPE)
        return await asyncio.gather(run_business(LOAD, dict(args, sample_policy="daily"), cfg), run_business(RISK, args, cfg))
    (daily,), (risk,) = asyncio.run(joint())
    assert sorted(ports(cfg)) == ["forecast", "mysql", "realtime"]
    assert daily["evidence"]["latest"] == risk["evidence"]["latest"]
    assert card(daily)["facts"]["change_pct"] == -4.04
    assert card(risk)["window"]["slot"] == 80
    assert card(risk)["facts"]["queue_count"] is None
    assert "无法判断排队风险" in card(risk)["answer"]
    assert not any("actual_kw" in r for r in risk["evidence"]["forecast"]["rows"])
    old = deepcopy(daily)
    cfg.update(turn_id="t2", window_cache={})
    refs = list(daily["evidence"].values())
    common, = call(cfg, LOAD, sample_policy="common", resolved_refs=refs)
    assert ports(cfg)[3:] == ["mysql"] and daily == old
    assert card(common)["facts"]["common_count"] == 34
    assert card(common)["facts"]["change_pct"] == 1.56
    assert "方向不同" in card(common)["answer"]
    cfg.update(turn_id="t3", window_cache={}, allow_reads=False)
    again, = call(cfg, LOAD, sample_policy="common", resolved_refs=list(common["evidence"].values()))
    assert card(again)["facts"] == card(common)["facts"]
    assert again["task"]["result_id"] != common["task"]["result_id"]
    assert card(call(cfg, LOAD, resolved_refs=refs, scope={"district": "嘉定区"})[0])["status"] != "ok"
    assert card(call(cfg, LOAD, resolved_refs=refs, scope={**SCOPE, "slot": 78})[0])["status"] != "ok"
    assert card(call(cfg, LOAD, sample_policy="common", resolved_refs=refs)[1])["status"] != "ok"
    assert len(ports(cfg)) == 4


def test_conditional_comparison_uses_only_permitted_evidence(cfg):
    daily, common = call(cfg, LOAD, scope=SCOPE, sample_policy="common_if_different")
    assert card(daily)["facts"]["same_keys"] is False
    assert card(common)["facts"]["common_count"] == 34
    assert ports(cfg) == ["realtime", "mysql", "mysql"]
    assert "details" not in daily["evidence"]
    cfg["ports"].calls.clear()
    scope = {"district": "浦东新区"}
    daily, unknown = call(cfg, LOAD, scope=scope, sample_policy="common_if_different")
    assert ports(cfg) == ["realtime", "mysql"]
    assert card(daily)["facts"]["same_keys"] is None and "授权" in card(unknown)["answer"]
    verified, = call(cfg, LOAD, resolved_refs=list(daily["evidence"].values()),
                     sample_policy="common_if_different", check_coverage=True)
    assert ports(cfg) == ["realtime", "mysql", "mysql"]
    assert len(verified["evidence"]["coverage"]["rows"]) == 1
    assert card(verified)["facts"]["same_keys"] is True
    assert "无需另取明细" in card(verified)["answer"]
    verified["finding"]["facts"]["same_keys"] = False
    assert card(verified)["status"] != "ok"


def test_different_sets_with_equal_counts_require_a_union_proof(cfg):
    db = cfg["ports"].db
    db.execute("PRAGMA query_only=OFF")
    # Rotate a missing grid without changing observed_count.
    db.execute("""UPDATE dws_panel SET missing_power=0, charge_load_kw=COALESCE(charge_load_kw, 1)
                  WHERE slot=79 AND date BETWEEN '2026-09-02' AND '2026-09-07'""")
    db.execute("""UPDATE dws_panel SET missing_power=1, charge_load_kw=NULL
                  WHERE slot=79 AND date BETWEEN '2026-09-02' AND '2026-09-07'
                    AND grid_id=(SELECT CASE WHEN dws_panel.date=? THEN min(grid_id) ELSE max(grid_id) END
                                 FROM dim_grid WHERE district='杨浦区')""", (DAY,))
    db.execute("PRAGMA query_only=ON")
    daily, common = call(cfg, LOAD, scope={"district": "杨浦区"}, sample_policy="common_if_different",
                         check_coverage=True)
    assert ports(cfg) == ["realtime", "mysql", "mysql", "mysql"]
    facts = card(daily)["facts"]
    assert len(set(facts["observed_counts"])) == 1 and facts["same_keys"] is False
    assert "集合不同" in card(daily)["answer"]
    assert card(common)["facts"]["common_count"] == facts["union_count"] - 2


def test_daily_only_and_requested_fixed_slot_respect_source_exclusions(cfg):
    daily, = call(cfg, LOAD, scope={**SCOPE, "date": DAY, "slot": 79}, source={"exclude": ["hive"]}, sample_policy="daily")
    assert card(daily)["facts"]["change_pct"] == -4.04
    assert ports(cfg) == ["mysql"]
    assert card(call(cfg, LOAD, scope=SCOPE, source={"required": "hive"})[0])["status"] != "ok"
    assert len(ports(cfg)) == 1
    current, = call(cfg, LOAD, scope=SCOPE, sample_policy="current")
    assert card(current)["facts"]["current_value"] == 4728.10
    assert ports(cfg) == ["mysql", "realtime"]


def test_latest_window_and_requested_time_must_both_hold(cfg):
    part, = call(cfg, LOAD, scope={**SCOPE, "date": DAY, "slot": 73}, window_mode="latest")
    assert "指定时段不符" in card(part)["answer"]
    assert ports(cfg) == ["realtime"]


def test_explicit_latest_cannot_reuse_reference_history_or_old_window(cfg):
    old, = call(cfg, LOAD, sample_policy="daily", scope={**SCOPE, "date": DAY, "slot": 73})
    assert ports(cfg) == ["mysql"]
    cfg.update(turn_id="fresh", window_cache={})
    latest, = call(cfg, LOAD, window_mode="latest", original_question="最新负荷比前五天同期怎样？",
                   resolved_refs=list(old["evidence"].values()))
    assert ports(cfg) == ["mysql", "realtime", "mysql"]
    assert latest["finding"]["status"] == "ok"
    assert {ev["window"]["slot"] for ev in latest["evidence"].values()} == {79}
    assert latest["finding"]["facts"]["change_pct"] == -4.04


def test_latest_only_has_no_hidden_baseline_and_fixed_vehicle_reads_realtime(cfg):
    latest, = call(cfg, LOAD, scope=SCOPE, window_mode="latest")
    assert latest["finding"]["facts"]["current_value"] == 4728.1
    assert latest["evidence"]["latest"]["window"]["stream_state"] == "running"
    fixed, = call(cfg, LOAD, scope={"date": DAY, "slot": 73}, window_mode="fixed", metric="veh_count")
    assert ports(cfg) == ["realtime", "realtime"]
    evidence = fixed["evidence"]["latest"]
    assert evidence["window"]["stream_state"] == "review"
    assert evidence["window"]["slot"] == 73 and evidence["unit"] == "辆"
    assert evidence["window"]["window_kind"] == "fixed_window"
    row, = fixed["finding"]["rows"]
    assert row["veh_count"] == sum(range(10, 61))
    assert row["charge_load_kw"] > 0 and row["missing_vehicle_count"] == 0


@pytest.mark.parametrize("experiment", ["rolling", "blind"])
def test_fixed_forecast_targets_are_not_realtime_origins(cfg, experiment):
    scope = {**SCOPE, "date": DAY, "slot": 79}
    series, = call(cfg, RISK, scope=scope, method="series", experiment=experiment)
    ev = series["evidence"]["forecast_series"]
    row, = ev["rows"]
    assert ev["window"]["experiment"] == experiment and ev["window"]["target_slots"] == [79]
    assert ev["coverage"]["paired_grids"] == 37 and ev["coverage"]["expected_grids"] == 40
    assert ev["coverage"]["full_total_kw"] > ev["coverage"]["paired_kw"] == row["predicted_kw"]
    assert row["error_kw"] == pytest.approx(row["predicted_kw"] - 4728.1)
    risk, = call(cfg, RISK, scope=scope, method="risk", experiment=experiment)
    assert ports(cfg) == ["forecast", "forecast"]
    assert risk["finding"]["status"] == "ok"
    assert len(risk["finding"]["rows"]) == 40
    assert risk["finding"]["facts"]["model_experiment"] == experiment
    assert risk["finding"]["facts"]["target_slots"] == [79]
    assert cfg["ports"].calls[-1]["filters"]["from_slot"] == 79
    assert cfg["ports"].calls[-1]["filters"]["experiment"] == experiment


def test_explicit_final_forecast_slot_is_valid_without_a_realtime_read(cfg):
    result, = call(cfg, RISK, scope={**SCOPE, "slot": 96}, method="risk", experiment="blind")
    assert result["finding"]["facts"]["target_slots"] == [96]
    bad, = call(cfg, RISK, scope={**SCOPE, "slot": 96}, method="risk", experiment="blind", horizon=2)
    assert bad["finding"]["status"] == "out_of_range" and ports(cfg) == ["forecast"]


def test_origin_means_next_slot_and_whole_day_coverage_sums_every_slot(cfg):
    result, = call(cfg, RISK, scope={**SCOPE, "slot": 73}, slot_role="origin")
    assert result["finding"]["facts"]["target_slots"] == [74]
    assert ports(cfg) == ["realtime", "forecast"]
    curve, = call(cfg, RISK, scope=SCOPE, method="series", experiment="blind")
    ev = curve["evidence"]["forecast_series"]
    assert len(ev["rows"]) == 96
    assert ev["coverage"]["valid_count"] == 40 * 96 - 3
    assert ev["coverage"]["expected_count"] == 40 * 96
    assert ev["coverage"]["aggregation"] == "paired_grid_slots"


@pytest.mark.parametrize("scenario", ["pending", "stale", "midnight"])
def test_unconfirmed_or_uncovered_origin_never_produces_risk(cfg, scenario):
    cfg["ports"].scenario = scenario
    part, = call(cfg, RISK, scope=SCOPE)
    assert card(part)["status"] != "ok"
    assert "overload_count" not in part["finding"]["facts"]
    assert ports(cfg) == ["realtime"]


def test_risk_actual_batch_and_horizon_missing_queue_is_unknown(cfg):
    part, = call(cfg, RISK, scope=SCOPE, horizon=4)
    result = card(part)
    assert result["status"] == "ok" and result["facts"]["target_slots"] == [80, 81, 82, 83]
    assert result["facts"]["overload_count"] == 40 and result["facts"]["queue_trigger_count"] is None
    assert "网格 × 时段" in result["answer"]
    queue, = call(cfg, RISK, resolved_refs=list(part["evidence"].values()), risk_type="queue", horizon=4)
    assert "无法判断排队风险" in card(queue)["answer"]
    assert ports(cfg) == ["realtime", "forecast"]


def test_local_fault_window_diagnostic_uses_the_requested_district_scope(cfg):
    part, = call(cfg, FAULT, scope={"date": DAY, "district": "杨浦区"})
    result = card(part)
    assert result["status"] == "ok"
    facts = result["facts"]
    assert facts["date"] == DAY and facts["fault_window"] == [69, 80]
    assert facts["full_grid_count"] == 41  # sample dim_grid rows in 杨浦区
    assert all(ev["scope"].get("district") == "杨浦区" for ev in part["evidence"].values())
    assert "杨浦区" in result["answer"] and "全市" not in result["answer"]
    assert "实际下降共同造成" in result["answer"]
    assert "可能拉低观测负荷" not in result["answer"]
    assert facts["actual_window_avg_kw"] is not None and facts["baseline_window_avg_kw"] is not None
    assert result["facts"]["actual_window_avg_kw"] != 3930.59  # not the citywide number
    # Same-grid attribution and street-level breakdown are available for local scopes.
    assert facts["comparable_baseline_avg_kw"] > 0 and facts["missing_fill_avg_kw"] > 0
    assert facts["adjusted_deviation_kw"] is not None and facts["missing_explained_gap_pct"] is not None
    assert facts["common_cell_count"] > 0 and facts["common_deviation_kw"] is not None
    assert facts["baseline_missing_power_avg"] is not None
    assert facts["contributor_level"] == "street"
    assert facts["top_contributors"][0]["district"] == "长海路街道"
    assert "缺测最集中的街道" in result["answer"]


def test_fault_window_attribution_identifies_missing_dominated_drop(cfg):
    db = cfg["ports"].db
    db.execute("PRAGMA query_only=OFF")
    try:
        with db:
            db.execute(
                "UPDATE dws_panel SET charge_load_kw = charge_load_kw * 1.1 "
                "WHERE date = ? AND slot BETWEEN 69 AND 80 AND missing_power = 0 "
                "AND grid_id IN (SELECT grid_id FROM dim_grid WHERE district = ?)",
                (DAY, "杨浦区"),
            )
            db.execute(
                "UPDATE dws_panel SET missing_power = 1, charge_load_kw = NULL "
                "WHERE date = ? AND slot BETWEEN 69 AND 80 AND grid_id IN ("
                "SELECT grid_id FROM dim_grid WHERE district = ? ORDER BY grid_id LIMIT 25)",
                (DAY, "杨浦区"),
            )
        part, = call(cfg, FAULT, scope={"date": DAY, "district": "杨浦区"})
        result = card(part)
        assert result["status"] == "ok", result["answer"]
        facts = result["facts"]
        assert facts["window_deviation_kw"] < 0 and facts["window_deviation_pct"] < -10
        assert facts["missing_fill_avg_kw"] > abs(facts["window_deviation_kw"])
        assert facts["adjusted_deviation_kw"] > 0
        assert facts["missing_explained_gap_pct"] > 100
        assert "偏低主要来自网侧缺测造成的观测缺口" in result["answer"]
        assert "有效网格未显示同步下降" in result["answer"]
        assert facts["common_deviation_kw"] is not None
    finally:
        db.execute("PRAGMA query_only=ON")


def test_large_results_do_not_turn_a_truncated_sample_into_a_total(cfg):
    daily, = call(cfg, LOAD, scope=SCOPE, sample_policy="daily")
    evidence = deepcopy(daily["evidence"])
    for row in [*evidence["history"]["rows"], evidence["latest"]["rows"][0]]:
        row.update(grid_count=100, record_count=100)
    kept, missing = call(cfg, LOAD, resolved_refs=list(evidence.values()), sample_policy="common")
    assert card(kept)["status"] == "ok" and "500" in card(missing)["answer"]
    evidence["latest"]["coverage"]["grid_count"] = 126
    risk, = call(cfg, RISK, resolved_refs=[evidence["latest"]], horizon=4)
    assert "500" in card(risk)["answer"] and not card(risk)["facts"]
    assert ports(cfg) == ["realtime", "mysql"]


def test_district_failure_keeps_verified_city_diagnosis(cfg, monkeypatch):
    from app.agents.business.reader import Reader
    original = Reader.read

    async def controlled(reader, goal, **kwargs):
        if goal == "fault_districts":
            return dict(evidence_id="failed", status="timeout", rows=[], error="分区查询超时")
        return await original(reader, goal, **kwargs)

    monkeypatch.setattr(Reader, "read", controlled)
    success, missing = call(cfg, FAULT, scope={"date": DAY, "slot_window": [69, 80]})
    assert ports(cfg) == ["mysql"] * 3
    assert set(success["evidence"]) == {"actual", "baseline", "slots"}
    assert card(success)["status"] == "ok" and card(success)["table"]["row_count"] == 24
    assert not card(success)["facts"].get("district_ranking")
    assert card(missing)["status"] == "timeout" and "分区缺测" in card(missing)["answer"]


@pytest.mark.parametrize("method,metric", [("gap", "gap_score"), ("idle", "idle_score"), ("energy", "energy_kwh")])
def test_supply_shortlist_methods_are_distinct_scope_limited_and_verified(cfg, method, metric):
    part, = call(cfg, SUPPLY, scope={**SCOPE, "date": DAY}, method=method, top_n=3)
    result = card(part)
    assert result["status"] == "ok"
    assert result["link"]["metric"] == metric
    rows = result["table"]["rows"]
    assert len(rows) == 3 and all(row["street"] == SCOPE["street"] for row in rows)
    assert [row[metric] for row in rows] == sorted((r[metric] for r in rows), reverse=True)
    if method == "idle":
        assert all(r["pile_count"] > 0 and r["load_ratio"] is not None for r in rows)
    if method == "energy":
        assert "仅按电量" in result["answer"]
    part["finding"]["rows"][0][metric] = -1
    assert card(part)["status"] != "ok"


def test_curve_requires_authorized_curves_and_never_reads(cfg):
    missing, = call(cfg, CURVE, method="same_slot")
    assert card(missing)["status"] != "ok"
    refs = []
    for day in ("2026-09-06", DAY):
        rows = asyncio.run(cfg["ports"].street_scan(**SCOPE, date=day))["rows"]
        refs.append(dict(evidence_id=day, kind="curve", scope=SCOPE, metric="charge_load_kw", status="ok",
                         rows=rows, unit="kW", window={"date": day}, expected_source="hbase", mode="mock"))
    cfg["ports"].calls.clear()
    cfg["allow_reads"] = False
    comparison, = call(cfg, CURVE, method="same_slot", resolved_refs=refs,
                       scope={"date": DAY, "slot_window": [69, 80]}, baseline_dates=["2026-09-06"])
    result = card(comparison)
    assert result["status"] == "ok" and result["facts"]["largest_gap_kw"] == -268.32
    assert "19:15" in result["answer"]
    denied, = call(cfg, CURVE, method="same_slot", resolved_refs=refs, source={"exclude": ["hbase"]})
    assert card(denied)["status"] != "ok"
    assert not ports(cfg)


def test_forecast_series_blind_experiment_passthrough_and_paired_count_disclosure(cfg):
    orig = cfg["ports"].forecast_read
    seen = []

    async def spy_forecast(kind, filters=None):
        seen.append((kind, dict(filters or {})))
        res = await orig(kind, filters)
        rows = [
            dict(r, model_name="lightgbm_day_ahead", valid_count=4108, expected_count=5000, forecast_total_kw=205000.0)
            for r in (res.get("rows") or [])
        ]
        return {**res, "rows": rows}

    cfg["ports"].forecast_read = spy_forecast
    part, = call(cfg, RISK, method="series", experiment="blind", scope={"date": DAY, "slot": 73})
    result = card(part)
    assert result["status"] == "ok"
    assert seen and seen[0][1].get("experiment") == "blind"
    assert any("4,108/5,000" in lim and "lightgbm_day_ahead" in lim for lim in result.get("limitations") or [])


def test_fault_clamps_default_baseline_days_on_early_date(cfg):
    # On 2026-09-02 only 1 prior day (2026-09-01) exists; omitted baseline_days clamps cleanly to 1
    parts = call(cfg, FAULT, scope={"date": "2026-09-02", "slot_window": [69, 80]})
    assert card(parts[0])["status"] == "ok"
    assert parts[0]["evidence"]["baseline"]["window"]["date"] == "2026-09-02"
    assert parts[0]["evidence"]["baseline"]["window"]["baseline_start"] == "2026-09-01"

