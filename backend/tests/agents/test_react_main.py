from app.agents.evidence.verify import grounded_answer
import pytest


def test_no_fact_swaps():
    draft = "当前负荷为 10 kW，比同期均值 20 kW 下降 50%。"
    args = (draft, [], {"current_value": 10, "baseline_value": 20, "direction": "下降", "change_pct": -50}, {}, "kW")
    assert grounded_answer(draft, *args)
    assert not grounded_answer("当前负荷为 20 kW，比同期均值 10 kW 下降 50%。", *args)
    assert not grounded_answer("当前负荷为 10 kWh，比同期均值 20 kW 下降 50%。", *args)


def test_only_empirical_claims_need_evidence_and_ordinals_are_positional():
    from app.agents.evidence.verify import checked_reply
    card = {"result_id": "rank", "answer": "依次为杨浦区、黄浦区。",
            "table": {"rows": [{"district": "杨浦区"}, {"district": "黄浦区"}]}}
    assert checked_reply("第2名是黄浦区。", [card], ["rank"]) == ("第2名是黄浦区。", False)
    assert checked_reply("第二名是杨浦区。", [card], []) == ("", True)
    assert checked_reply("第二名是黄浦区。", [{**card, "table": None}], []) == ("", True)
    assert checked_reply("本项目实测负荷是99999。建议先检查缺测。", [], []) == ("建议先检查缺测。", True)
    example = "假设一台桩以10 kW持续工作一小时，电量是10 kWh。"
    assert checked_reply(example, [], []) == (example, False)


def test_rewrite_user_hypothesis_does_not_create_an_observation():
    from app.agents.evidence.verify import checked_reply
    history = ["假设 8 月 31 日充电量下降了 10%，可能的原因？", "查当天实际值", "缩写"]
    text = "8月31日充电量下降10%可能源于天气或节假日。"
    assert checked_reply(text, [], [], user_messages=history) == ("按你提出的假设，" + text, False)
    for unsupported in [text.replace("10%", "30%"), "实测下降10%可能源于天气。", "下降10%可能是因为少了300 kW。"]:
        assert checked_reply(unsupported, [], [], user_messages=history) == ("", True)


def test_queue_thresholds_do_not_default_when_inconsistent():
    from app.agents.analysis.operators.forecast_risk import _resolve_thresholds
    cells = [dict(overload_threshold=.90, queue_threshold=q, predicted_veh_count=3, pile_count=2)
             for q in (.6, .8)]
    with pytest.raises(ValueError):
        _resolve_thresholds(cells, {"queue_enabled": True})


def test_relative_extrema_are_scoped_to_the_returned_list():
    from app.agents.evidence.verify import checked_reply
    result = {"result_id": "rank", "query_spec": {"intent": "ranking", "direction": "DESC"},
              "answer": "依次为杨浦区（20 kWh）、黄浦区（10 kWh）。",
              "table": {"rows": [{"district": "杨浦区", "energy_kwh": 20}, {"district": "黄浦区", "energy_kwh": 10}]}}
    good = "依次为杨浦区、黄浦区。其中杨浦区充电量最高，为20 kWh，黄浦区最低，为10 kWh。"
    assert checked_reply(good, [result], ["rank"]) == (good, False)
    for bad in ["黄浦区全市最低，为10 kWh。", "其中杨浦区最低，为20 kWh。", "依次为黄浦区、杨浦区。"]:
        assert checked_reply(bad, [result], ["rank"]) == ("", True)


def test_checked_reply_supports_partial_cards_multi_district_and_date_range_extrema():
    from app.agents.evidence.verify import checked_reply

    # 1. Verified partial card (e.g. missing non-core requirement) is still usable for grounding
    partial_card = {
        "result_id": "daily",
        "status": "partial",
        "window": {"date_range": ["2026-09-01", "2026-09-07"]},
        "answer": "全市充电量分别为 2026-09-01 2,566,769.08 kWh、2026-09-02 2,569,595.98 kWh，2026-09-02 最高。",
        "table": {"rows": [
            {"date": "2026-09-01", "energy_kwh": 2566769.075},
            {"date": "2026-09-02", "energy_kwh": 2569595.975},
        ]},
        "facts": {"extreme_date": "2026-09-02", "extreme_value": 2569595.975},
    }
    reply = "2026-09-01 至 2026-09-07 中，2026-09-02 充电量最高，为 2,569,595.98 kWh。"
    assert checked_reply(reply, [partial_card], ["daily"]) == (reply, False)

    # 2. Multi-district single sentence across two verified district cards on the same date
    pd_card = {
        "result_id": "pd",
        "status": "ok",
        "scope": {"district": "浦东新区"},
        "window": {"date": "2026-09-07"},
        "sources": [{"name": "cpw_app.ads_district_supply", "source_type": "mysql", "mode": "real"}],
        "answer": "浦东新区 2026-09-07的充电桩数为 17,754 根。",
        "table": {"rows": [{"pile_count": 17754}]},
        "facts": {"primary_metric": "pile_count", "single_value": 17754},
    }
    yp_card = {
        "result_id": "yp",
        "status": "ok",
        "scope": {"district": "杨浦区"},
        "window": {"date": "2026-09-07"},
        "sources": [{"name": "cpw_app.ads_district_supply", "source_type": "mysql", "mode": "real"}],
        "answer": "杨浦区 2026-09-07的充电桩数为 4,939 根。",
        "table": {"rows": [{"pile_count": 4939}]},
        "facts": {"primary_metric": "pile_count", "single_value": 4939},
    }
    cmp_text = "截至 2026-09-07，浦东新区充电桩数为 17,754 根，杨浦区充电桩数为 4,939 根。"
    assert checked_reply(cmp_text, [pd_card, yp_card], ["pd", "yp"]) == (cmp_text, False)
    # Swapped numbers across districts must still be rejected
    swapped = "截至 2026-09-07，浦东新区充电桩数为 4,939 根，杨浦区充电桩数为 17,754 根。"
    assert checked_reply(swapped, [pd_card, yp_card], ["pd", "yp"]) == ("", True)

    # 3. Date-range summary with parenthetical max/min date attribution
    veh_card = {
        "result_id": "veh",
        "status": "ok",
        "window": {"date_range": ["2026-09-01", "2026-09-07"]},
        "answer": "全市车流量分别为 2026-09-01 20,832,904 辆、2026-09-06 17,606,096 辆、2026-09-07 20,761,632 辆，2026-09-01 最高（20,832,904 辆），2026-09-06 最低（17,606,096 辆）。",
        "table": {"rows": [
            {"date": "2026-09-01", "veh_count": 20832904},
            {"date": "2026-09-06", "veh_count": 17606096},
            {"date": "2026-09-07", "veh_count": 20761632},
        ]},
        "facts": {"max_date": "2026-09-01", "max_value": 20832904, "min_date": "2026-09-06", "min_value": 17606096},
    }
    veh_text = "2026-09-01 至 2026-09-07 全市车流量最高为 20,832,904 辆（2026-09-01），最低为 17,606,096 辆（2026-09-06）。"
    assert checked_reply(veh_text, [veh_card], ["veh"]) == (veh_text, False)

    # 4. Threshold-filtered grid count preserves the threshold condition (1%) in both draft & reply
    flt_card = {
        "result_id": "flt",
        "status": "ok",
        "window": {"date": "2026-09-07"},
        "answer": "全市 2026-09-07 负载率超过 1% 的网格数为 2,345 个。",
        "table": {"rows": [{"grid_count": 2345}]},
        "facts": {"primary_metric": "grid_count", "single_value": 2345},
    }
    flt_text = "2026-09-07 全市负载率超过 1% 的网格共有 2,345 个。"
    assert checked_reply(flt_text, [flt_card], ["flt"]) == (flt_text, False)


def test_wave2_verify_list_numbering_scaled_units_newlines_parens_and_superlatives():
    from app.agents.evidence.verify import checked_reply, checked_reply_detail, has_empirical_claim

    # 1. Ranked list numbering (B3/T04): valid 1./2./3） survive; swapped rank rejected
    rank_card = {
        "result_id": "r1",
        "status": "ok",
        "query_spec": {"intent": "ranking", "direction": "DESC"},
        "answer": "依次为桃浦镇（300,000.00 kWh）、长海路街道（200,000.00 kWh）、陆家嘴街道（100,000.00 kWh）。",
        "table": {"rows": [
            {"district": "普陀区", "street": "桃浦镇", "energy_kwh": 300000.0},
            {"district": "杨浦区", "street": "长海路街道", "energy_kwh": 200000.0},
            {"district": "浦东新区", "street": "陆家嘴街道", "energy_kwh": 100000.0},
        ]},
    }
    good_list = "1. 桃浦镇：300,000.00 kWh\n2）长海路街道：200,000.00 kWh\n③ 陆家嘴街道：100,000.00 kWh"
    kept, rej, matched = checked_reply_detail(good_list, [rank_card], ["r1"])
    assert not rej and kept == good_list and "r1" in matched
    swapped_list = "1. 长海路街道：200,000.00 kWh\n2. 桃浦镇：300,000.00 kWh"
    assert checked_reply(swapped_list, [rank_card], ["r1"]) == ("", True)

    # 2. Fail-closed scaled physical units (A4/A5/T07/T08)
    load_card = {
        "result_id": "ld",
        "status": "ok",
        "unit": "kW",
        "answer": "2026-09-07 18:00 全市充电负荷为 170,900.00 kW。",
        "table": {"rows": [{"charge_load_kw": 170900.0}]},
        "facts": {"primary_metric": "charge_load_kw", "single_value": 170900.0},
    }
    for ok_txt in (
        "2026-09-07 18:00 全市充电负荷为 170,900.00 kW（约 170.9 MW / 17.09 万千瓦）。",
        "全市充电负荷约 170.9 兆瓦。",
    ):
        assert checked_reply(ok_txt, [load_card], ["ld"]) == (ok_txt, False)
    for bad_txt in (
        "全市充电负荷约 175.0 MW。",          # out of tolerance
        "全市充电负荷约 17.09 万度。",         # kWh unit on kW metric
        "全市充电负荷约 0 MW。",               # anti-zeroing
    ):
        assert checked_reply(bad_txt, [load_card], ["ld"]) == ("", True)

    # 3. Parenthesis-nested semicolon (T06) and paragraph blank line preservation (T10)
    flt_card = {
        "result_id": "t06",
        "status": "ok",
        "query_spec": {"intent": "filter", "threshold": 0.01},
        "answer": "全市 2026-09-07 负载率超过 1% 的网格数为 2,345 个。",
        "table": {"rows": [{"grid_count": 2345}]},
        "facts": {"primary_metric": "grid_count", "single_value": 2345},
    }
    nested_txt = "全市共 2,345 个网格满足条件（筛选口径：负载率超过 1%；按日统计）。\n\n以上结果已核验。"
    assert checked_reply(nested_txt, [flt_card], ["t06"]) == (nested_txt, False)

    # 4. Two-district comparison with derived diff/multiple and direction check (B2/T09)
    cmp_card = {
        "result_id": "cmp",
        "status": "ok",
        "unit": "kWh",
        "answer": "2026-09-07 充电量：浦东新区 600,000.00 kWh，杨浦区 200,000.00 kWh。",
        "table": {"rows": [
            {"district": "浦东新区", "energy_kwh": 600000.0},
            {"district": "杨浦区", "energy_kwh": 200000.0},
        ]},
    }
    ok_cmp = "浦东新区为 600,000.00 kWh，杨浦区为 200,000.00 kWh，浦东比杨浦多 400,000.00 kWh（3 倍）。"
    assert checked_reply(ok_cmp, [cmp_card], ["cmp"]) == (ok_cmp, False)
    bad_cmp = "杨浦比浦东多 400,000.00 kWh。"
    assert checked_reply(bad_cmp, [cmp_card], ["cmp"]) == ("", True)

    # 5. A1 honest refusal with pure time span ("前5天") is NOT a fabricated claim
    assert not has_empirical_claim("当前数据源不可达，实测负荷与前5天同期对比暂无法完成。")

    # 6. Multi-day (date, slot) superlative verification
    slot_rank = {
        "result_id": "sr",
        "status": "ok",
        "unit": "kW",
        "query_spec": {"intent": "ranking", "direction": "DESC", "group_by": ["date", "slot"]},
        "answer": "按充电负荷排序，2026-09-02 19:30（第 79 段）最高，为 210,000.00 kW。",
        "table": {"rows": [
            {"date": "2026-09-02", "slot": 79, "charge_load_kw": 210000.0},
            {"date": "2026-09-07", "slot": 73, "charge_load_kw": 180000.0},
        ]},
    }
    ok_slot = "2026-09-02 19:30（第 79 段）充电负荷最高，为 210,000.00 kW。"
    assert checked_reply(ok_slot, [slot_rank], ["sr"]) == (ok_slot, False)
    bad_slot = "2026-09-07 18:00（第 73 段）充电负荷最高，为 180,000.00 kW。"
    assert checked_reply(bad_slot, [slot_rank], ["sr"]) == ("", True)

    # 7. Nested facts["district_ranking"] + signed positive delta (A6)
    fault_card = {
        "result_id": "flt_d",
        "status": "ok",
        "unit": "kW",
        "answer": "故障窗口内总体负荷下降，部分行政区呈正偏差。",
        "table": {"rows": [{"district": "嘉定区", "delta_kw": 1234.56}]},
        "facts": {"district_ranking": [{"district": "嘉定区", "delta_kw": 1234.56, "missing_rate": 0.125}]},
    }
    ok_fault = "嘉定区偏差为 +1,234.56 kW，缺测率为 12.5%。"
    assert checked_reply(ok_fault, [fault_card], ["flt_d"]) == (ok_fault, False)


def test_wave4_map_spec_matrix_engine_and_contract_v2():
    from app.agents.evidence.report import verify_and_build_output
    from app.schemas.chat import ChatTurnData, Progress

    assert "map_spec" not in ChatTurnData.model_fields
    assert "engine" not in Progress.model_fields

    # 1. Multi-day spatial energy_kwh ranking -> emits map_spec with date_range & engine on Evidence/Trace
    ev_range_energy = {
        "evidence_id": "ev1", "task_id": "t1", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.ads_street_daily", "engine": "mysql",
        "metric": "energy_kwh", "unit": "kWh", "scope": {"district": "浦东新区"},
        "window": {"date_range": ["2026-09-01", "2026-09-07"]},
        "semantic": {"query_spec": {"intent": "ranking", "metric": "energy_kwh", "group_by": ["district", "street"],
                                    "date_range": ["2026-09-01", "2026-09-07"], "top_n": 3}},
        "rows": [
            {"district": "浦东新区", "street": "张江镇", "energy_kwh": 12000.0},
            {"district": "浦东新区", "street": "陆家嘴街道", "energy_kwh": 11000.0},
        ],
        "trace": {"step": 1, "tool": "hive_query", "strategy": "semantic", "status": "ok", "elapsed_ms": 5.0, "summary": "ok"},
    }
    out = verify_and_build_output({"role": "query", "task_id": "t1"}, finding=None, relevant_evidence={"ev1": ev_range_energy})
    assert out["map_spec"] == {
        "scope": "district", "experiment": None,
        "page": "history", "date": "2026-09-07", "date_range": ["2026-09-01", "2026-09-07"],
        "slot": 0, "metric": "energy_kwh", "mode": "grid", "focus": "浦东新区", "street": None, "grid_id": None,
    }
    assert out["evidence"][0]["engine"] == "mysql"
    assert out["trace"][0]["engine"] == "mysql"

    # 2. Multi-day pile_count spatial ranking -> NO date_range map_spec (restricted to energy_kwh & load_ratio)
    ev_range_pile = {**ev_range_energy, "metric": "pile_count", "unit": "根",
                     "semantic": {"query_spec": {"intent": "ranking", "metric": "pile_count", "group_by": ["district"],
                                                 "date_range": ["2026-09-01", "2026-09-07"], "top_n": 3}},
                     "rows": [{"district": "浦东新区", "pile_count": 100}, {"district": "杨浦区", "pile_count": 80}]}
    assert verify_and_build_output({"role": "query", "task_id": "t2"}, finding=None, relevant_evidence={"ev2": ev_range_pile})["map_spec"] is None

    # 3. Compare -> exact pile_count map_spec; T09 compare defaults mark="table" with bar alternatives
    ev_cmp = {
        "evidence_id": "ev3", "task_id": "t3", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.ads_district_supply", "engine": "mysql",
        "metric": "pile_count", "unit": "根", "scope": {}, "window": {"date": "2026-09-07"},
        "semantic": {"query_spec": {"intent": "compare", "metric": "pile_count", "group_by": ["district"],
                                    "compare_districts": ["浦东新区", "杨浦区"]}},
        "rows": [{"district": "浦东新区", "pile_count": 17754}, {"district": "杨浦区", "pile_count": 4939}],
    }
    out_cmp = verify_and_build_output({"role": "query", "task_id": "t3"}, finding=None, relevant_evidence={"ev3": ev_cmp})
    assert out_cmp["map_spec"]["metric"] == "pile_count" and out_cmp["map_spec"]["focus"] is None
    assert out_cmp["chart_spec"]["mark"] == "table"
    assert "bar_horizontal" in out_cmp["chart_spec"]["alternatives"]

    # 3b. Threshold filter count & unsupported metric (missing_rate) & daily veh_count -> map_spec strictly None
    ev_filter = {
        "evidence_id": "ev3f", "task_id": "t3f", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.ads_grid_heatmap", "engine": "mysql",
        "metric": "grid_count", "unit": "个", "scope": {}, "window": {"date": "2026-09-07"},
        "semantic": {"query_spec": {"intent": "filter", "metric": "load_ratio", "op": ">", "threshold": 0.01, "count_of": "grid_id"}},
        "rows": [{"grid_count": 50}],
    }
    assert verify_and_build_output({"role": "query", "task_id": "t3f"}, finding=None, relevant_evidence={"ev3f": ev_filter})["map_spec"] is None
    ev_veh_day = {
        "evidence_id": "ev3v", "task_id": "t3v", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.dws_panel", "engine": "mysql",
        "metric": "veh_count", "unit": "辆", "scope": {}, "window": {"date": "2026-09-07"},
        "semantic": {"query_spec": {"intent": "aggregate", "metric": "veh_count", "group_by": []}},
        "rows": [{"veh_count": 171360}],
    }
    assert verify_and_build_output({"role": "query", "task_id": "t3v"}, finding=None, relevant_evidence={"ev3v": ev_veh_day})["map_spec"] is None

    # 3c. Single-region single-slot scalar (杨浦区 2026-09-07 18:00 历史负荷) -> exact slot=73 map_spec focused on 杨浦区
    ev_yp_slot = {
        "evidence_id": "ev3y", "task_id": "t3y", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.dws_panel", "engine": "mysql",
        "metric": "charge_load_kw", "unit": "kW", "scope": {"district": "杨浦区"}, "window": {"date": "2026-09-07", "slot": 73},
        "semantic": {"query_spec": {"intent": "aggregate", "metric": "charge_load_kw", "district": "杨浦区", "date": "2026-09-07", "slot": 73, "group_by": []}},
        "rows": [{"charge_load_kw": 8254.3}],
    }
    out_yp_slot = verify_and_build_output({"role": "query", "task_id": "t3y"}, finding=None, relevant_evidence={"ev3y": ev_yp_slot})
    assert out_yp_slot["map_spec"] == {
        "scope": "district", "experiment": None,
        "page": "history", "date": "2026-09-07", "date_range": None, "slot": 73,
        "metric": "charge_load_kw", "mode": "grid", "focus": "杨浦区", "street": None, "grid_id": None,
    }

    # 4. T08 multi-day extreme date link & map_spec point to extreme_date (2026-09-02), not rows[0] (2026-09-01)
    ev_days = {
        "evidence_id": "ev4", "task_id": "t4", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.ads_kpi", "engine": "mysql",
        "metric": "energy_kwh", "unit": "kWh", "scope": {}, "window": {"date_range": ["2026-09-01", "2026-09-03"]},
        "semantic": {"query_spec": {"intent": "time", "metric": "energy_kwh", "group_by": ["date"],
                                    "date_range": ["2026-09-01", "2026-09-03"], "direction": "DESC"}},
        "rows": [
            {"date": "2026-09-01", "energy_kwh": 100.0},
            {"date": "2026-09-02", "energy_kwh": 350.0},
            {"date": "2026-09-03", "energy_kwh": 200.0},
        ],
    }
    out_days = verify_and_build_output({"role": "query", "task_id": "t4", "question": "哪天充电量最高"}, finding=None, relevant_evidence={"ev4": ev_days})
    assert out_days["facts"]["extreme_date"] == "2026-09-02"
    assert out_days["link"]["date"] == "2026-09-02"
    assert out_days["map_spec"] is None  # H3: temporal result alone is not a map
    ev_days["scope"] = {"street": "长海路街道"}
    geo = verify_and_build_output({"task_id":"t4","question":"哪天充电量最高"}, finding=None, relevant_evidence={"ev4": ev_days})
    assert geo["map_spec"]["date"] == "2026-09-02" and geo["map_spec"]["date_range"] is None

    # 5. Multi-day (date, slot) single-row & multi-row ranking -> maps exact extreme (date, slot)
    ev_ds1 = {
        "evidence_id": "ev5", "task_id": "t5", "status": "ok", "strategy": "semantic",
        "expected_source": "mysql", "actual_source": "cpw_app.dws_panel", "engine": "mysql",
        "metric": "charge_load_kw", "unit": "kW", "scope": {}, "window": {"date_range": ["2026-09-01", "2026-09-07"]},
        "semantic": {"query_spec": {"intent": "ranking", "metric": "charge_load_kw", "group_by": ["date", "slot"],
                                    "date_range": ["2026-09-01", "2026-09-07"], "direction": "DESC", "top_n": 1}},
        "rows": [{"date": "2026-09-07", "slot": 73, "charge_load_kw": 204550.6}],
    }
    out_ds1 = verify_and_build_output({"role": "query", "task_id": "t5"}, finding=None, relevant_evidence={"ev5": ev_ds1})
    assert out_ds1["chart_spec"]["mark"] == "kpi"
    assert out_ds1["chart"]["rows"][0]["label"] == "2026-09-07 18:00"
    assert out_ds1["facts"]["complete_day"] is False and out_ds1["facts"]["slot_count"] == 1
    assert out_ds1["link"]["date"] == "2026-09-07" and out_ds1["link"]["slot"] == 73
    assert out_ds1["map_spec"] is None
    geo = verify_and_build_output({"task_id":"t5"}, finding=None, relevant_evidence={"ev5": {**ev_ds1,"scope":{"grid_id":"125_120"}}})
    assert geo["map_spec"]["date"] == "2026-09-07" and geo["map_spec"]["slot"] == 73

    ev_ds3 = {**ev_ds1, "semantic": {"query_spec": {**ev_ds1["semantic"]["query_spec"], "top_n": 2}},
              "rows": [{"date": "2026-09-07", "slot": 73, "charge_load_kw": 204550.6},
                       {"date": "2026-09-06", "slot": 72, "charge_load_kw": 199000.0}]}
    out_ds3 = verify_and_build_output({"role": "query", "task_id": "t5b"}, finding=None, relevant_evidence={"ev5b": ev_ds3})
    assert out_ds3["chart_spec"]["mark"] == "bar_horizontal"
    assert "color" not in out_ds3["chart_spec"]["encoding"]
    assert out_ds3["chart"]["rows"][0]["label"] == "2026-09-07 18:00"

    # 6. A2/A3 Forecast multi-measure single row prefers predicted_kw & emits /forecast/heatmap map_spec
    ev_fc = {
        "evidence_id": "ev6", "task_id": "t6", "status": "ok", "strategy": "tool_lookup",
        "expected_source": "forecast", "actual_source": "cpw_app.ads_forecast", "engine": "forecast",
        "metric": "predicted_kw", "unit": "kW", "scope": {}, "window": {"date": "2026-09-07", "slot": 73},
        "rows": [{"date": "2026-09-07", "slot": 73, "actual_kw": 170906.0, "predicted_kw": 175000.0, "error_kw": 4094.0, "forecast_total_kw": 205000.0}],
    }
    out_fc = verify_and_build_output({"role": "query", "task_id": "t6"}, finding=None, relevant_evidence={"ev6": ev_fc})
    assert out_fc["facts"]["primary_metric"] == "predicted_kw"
    assert "single_value" not in out_fc["facts"]
    assert out_fc["facts"]["predicted_kw"] == 175000.0 and out_fc["facts"]["actual_kw"] == 170906.0
    assert out_fc["link"]["metric"] == "predicted_charge_load_kw"
    assert out_fc["map_spec"]["page"] == "forecast" and out_fc["map_spec"]["slot"] == 73


def test_wave4_branch_a_map_spec_and_concise_title():
    from app.agents.evidence.report import _build_analysis_map_spec
    from app.agents.conversation.turn import _concise_query_title

    assert _build_analysis_map_spec("supply_gap", {"method": "gap", "top_grid": "1_1"}, {"date": "2026-09-07"}, {}) is None
    assert _build_analysis_map_spec("supply_gap", {"method": "energy", "top_grid": "1_1", "top_district": "浦东新区"}, {"date": "2026-09-07"}, {})["metric"] == "energy_kwh"
    assert _build_analysis_map_spec("forecast_risk", {"horizon": 4}, {"date": "2026-09-07", "slot": 73, "horizon": 4}, {}) is None
    assert _build_analysis_map_spec("forecast_risk", {"horizon": 1}, {"date": "2026-09-07", "slot": 73, "horizon": 1}, {})["page"] == "forecast"
    pc_map = _build_analysis_map_spec("period_compare", {}, {"date": "2026-09-07", "slot": 31}, {"district": "杨浦区", "street": "长海路街道"}, metric="charge_load_kw")
    assert pc_map == {
        "page": "history", "date": "2026-09-07", "slot": 31, "metric": "charge_load_kw",
        "mode": "grid", "focus": "杨浦区", "street": "长海路街道", "grid_id": None,
    }
    mc_map = _build_analysis_map_spec("multi_compare", {"mode": "current"}, {"date": "2026-09-07", "slot": 31}, {"district": "杨浦区", "street": "长海路街道"}, metric="charge_load_kw")
    assert mc_map == pc_map

    title = _concise_query_title(
        "请帮我查询 2026-09-01 到 2026-09-07 期间浦东新区各个街道的累计充电量排名前五名并按降序输出",
        {"metric": "energy_kwh", "scope": {"district": "浦东新区"}, "window": {"date_range": ["2026-09-01", "2026-09-07"]},
         "semantic": {"query_spec": {"intent": "ranking", "metric": "energy_kwh", "top_n": 5}}},
    )
    assert len(title) <= 24 and "浦东新区" in title and "Top5" in title
