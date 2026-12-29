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
