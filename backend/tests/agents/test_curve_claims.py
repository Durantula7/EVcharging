"""Verify coexisting, differently signed measurements from compact synthetic curve evidence."""
import pytest

from app.agents.analysis.operators.curve_diagnostics import curve_summary
from app.agents.evidence.verify import checked_reply

SCOPE = {"district": "杨浦区", "street": "长海路街道"}
DAY = "2026-09-07"
CHANGES = dict(date=DAY, observed_slots=96, expected_slots=96, slot_from=1, slot_to=96, mean_kw=1615.136458,
               peak_kw=4728.1, peak_slot=79, trough_slot=1, trough_kw=1083, missing_slots=[],
               partial_slots=[79], missing_grid_records=3,
               rise_from_kw=2043, rise_slot=79, rise_to_kw=4728.10, rise_kw=2685.10, rise_pct=131.43,
               drop_from_kw=4728.1, drop_slot=80, drop_to_kw=1963, drop_kw=-2765.10, drop_pct=-58.48)
COMPARISON = dict(CHANGES, slot_from=69, slot_to=80, expected_slots=12, observed_slots=12,
                  mean_kw=2370.091667, baseline_dates=["2026-09-06"], baseline_mean_kw=2398.868333,
                  change_pct=-1.2, paired_slots=12, largest_gap_slot=79, largest_gap_kw=-268.32,
                  largest_gap_pct=-5.37, gap_current_kw=4728.1, gap_baseline_kw=4996.42,
                  baseline_rise_delta_kw=2946.42, baseline_drop_delta_kw=-3026.42, partial_slots=[])
for key in ("missing_grid_records", "peak_kw", "peak_slot", "trough_kw", "trough_slot"):
    COMPARISON.pop(key)


def card(name, facts):
    return dict(output_id=name, scope=SCOPE, unit="kW", evidence_ids=["ev." + name], facts=facts,
                answer="杨浦区长海路街道 " + curve_summary(facts),
                window=dict(date=DAY, slot_window=[facts["slot_from"], facts["slot_to"]]))


DAILY = card("daily", CHANGES)
ALIGNED = card("aligned", COMPARISON)
VEHICLES = dict(output_id="vehicles", scope=SCOPE, unit="辆", window=dict(date=DAY, slot_window=[69, 80]),
                facts={"primary_metric": "charging_veh_count", "row_count": 12},
                answer="杨浦区长海路街道 2026-09-07 充电车辆数共 12 条有效观测，各时段均为 80 辆。")
DROP = "按之前那条 2026-09-07 全天负荷曲线，相邻时段最大回落在 19:30–19:45，负荷从 4,728.10 kW 降到 1,963.00 kW，回落 2,765.10 kW，降幅 58.48%。"
AVG = "杨浦区长海路街道 2026-09-07 17:00–19:45 平均充电负荷为 2,370.09 kW，较 2026-09-06 同期均值 2,398.87 kW 下降 1.20%。"
GAP = "已对齐的 12 个时段中，绝对差最大在 19:30，目标日 4,728.10 kW，基准日 4,996.42 kW，相差 -268.32 kW（-5.37%）。"
BRIEF = "杨浦区长海路街道 2026-09-07 17:00–19:45 充电负荷均值较前一天同期下降 1.20%，19:30 出现 4,728.10 kW 尖峰后 15 分钟回落 58.48%，更像短时脉冲而非持续需求上升。"
HANDOFF = "该时段 19:30 有 3 条网格记录缺测，充电车辆数各时段均为 80 辆，样本不完整，不能据此推断用车需求变化。"
REVERSAL = "这条曲线最值得注意的是 19:15–19:30 的陡升和 19:30–19:45 的陡落：负荷从 2,043.00 kW 在 15 分钟内冲到 4,728.10 kW（+131.43%），随后又回落到 1,963.00 kW（-58.48%）。"
CAUTION = "充电车辆数各时段均为 80 辆，未显示需求上升，结论受缺测影响，不能据此推断真实用车需求变化。"
SUMMARY = "2026-09-07 17:00–19:45 长海路街道充电负荷较前一日同期下降 1.20%，但 19:30 出现 4,728.10 kW 尖峰后迅速回落，且该时段有 3 条网格缺测。"
INCOMPLETE = card("partial", dict(COMPARISON, partial_slots=[79], missing_grid_records=3))


@pytest.mark.parametrize("text,outputs", [
    (DAILY["answer"], [DAILY]), (ALIGNED["answer"], [ALIGNED]),
    (DROP, [DAILY]),
    ("按上次的样例结果，最大回落发生在 19:30–19:45，负荷从 4,728.10 kW 降到 1,963.00 kW，回落 2,765.10 kW。", [DAILY]),
    (AVG + GAP, [ALIGNED]),
    (BRIEF + HANDOFF, [VEHICLES, ALIGNED, DAILY]),
    (REVERSAL + "不过 19:30 这个时段有 3 条网格记录缺测，汇总只含有效观测，所以这个尖峰可能受缺测影响，不能直接断定是真实需求变化或故障。", [DAILY]),
    (SUMMARY + CAUTION, [INCOMPLETE, VEHICLES]),
    ("19:15–19:30 负荷从 2,043.00 kW 升至 4,728.10 kW，增幅 131.43%。", [DAILY]),
    ("19:30 的尖峰虽然比前一天同期低 268.32 kW，但相邻 15 分钟先 +131.43% 再 -58.48%。", [ALIGNED]),
    ("19:30 的尖峰：负荷从 19:15 的 2,043 kW 骤升至 4,728.10 kW（+131.43%），随后在 19:45 又快速回落到 1,963 kW（-58.48%）。", [DAILY]),
    ("9月7日17:00–19:45平均负荷2,370.09 kW，比9月6日同期2,398.87 kW还低1.20%；19:30峰值4,728.10 kW也低于前一日同点4,996.42 kW。", [ALIGNED]),
])
def test_supported_curve_claims(text, outputs):
    assert checked_reply(text, outputs, []) == (text, False)


@pytest.mark.parametrize("bad", [
    DROP.replace("19:30–19:45", "19:15–19:30"), DROP.replace("降到", "升到"),
    DROP.replace("58.48%", "131.43%"), DROP.replace("回落 2,765.10", "回落 2,685.10"),
    DROP.replace("降幅", "增幅"), DROP.replace("4,728.10 kW 降到 1,963.00", "1,963.00 kW 降到 4,728.10"),
    DROP.replace("kW 降到", "kWh 降到"), DROP.replace("回落 2", "回落 +2"),
    AVG.replace("下降", "上升"), AVG.replace("1.20%", "58.48%"), AVG.replace("2026-09-07", "2026-09-06"),
    AVG.replace("2,398.87", "2,370.09"), AVG.replace("2,370.09", "2,398.87"),
    GAP.replace("19:30", "19:45"), GAP.replace("-5.37%", "+5.37%"), GAP.replace("-5.37%", "-1.20%"),
    GAP.replace("基准日 4,996.42", "基准日 4,728.10"), BRIEF.replace("回落", "上升"),
    "最大回落发生在 19:15–19:30。", "19:30 有 12 条网格记录缺测。",
    "19:30峰值4,728.10 kW高于前一日同点4,996.42 kW。",
    "峰值发生在 19:45，为 1,963.00 kW。", "最大回落时负荷从 2,043 kW 降至 1,963 kW。",
    "19:30 比上一时段下降 5.37%。", "19:30 比前一天同期上升 131.43%。",
    "9月6日17:00–19:45平均负荷2,370.09 kW，比9月7日同期2,398.87 kW还低1.20%。",
    HANDOFF.replace("19:30", "19:45"), HANDOFF.replace("3 条", "80 条"),
    REVERSAL.replace("19:15–19:30", "19:30–19:45"), REVERSAL.replace("陡落", "陡升"),
    REVERSAL.replace("-58.48%", "+131.43%"), REVERSAL.replace("陡升", "陡落"),
    REVERSAL.replace("冲到", "跌到"), REVERSAL.replace("陡落", "上升"),
    CAUTION.replace("80 辆", "81 辆"), CAUTION.replace("未显示", "显示"),
    CAUTION.replace("未显示需求上升", "未显示需求上升 80%"),
])
def test_permuting_true_values_does_not_create_new_evidence(bad):
    assert checked_reply(bad, [DAILY, ALIGNED, VEHICLES], []) == ("", True)


@pytest.mark.parametrize("bad", [
    SUMMARY.replace("回落", "上升"), SUMMARY.replace("3 条", "12 条"),
    "19:30 有 12 条网格缺测。",
])
def test_summary_direction_and_missing_grid_count_are_verified(bad):
    assert checked_reply(bad, [INCOMPLETE, VEHICLES], []) == ("", True)


def test_cross_metric_clauses_require_same_scope_date_time_and_authorization():
    for bad in [
        dict(VEHICLES, scope={"district": "浦东新区"}),
        dict(VEHICLES, window={"date": "2026-09-06"}),
        dict(VEHICLES, window={"date": DAY, "slot_window": [1, 10]}),
        dict(VEHICLES, status="unavailable"),
    ]:
        assert checked_reply(HANDOFF, [DAILY, bad], []) == ("", True)
    assert checked_reply(HANDOFF, [DAILY, VEHICLES], ["daily"]) == ("", True)
    assert checked_reply(DROP, [DAILY, VEHICLES], ["ev.daily"]) == (DROP, False)
    assert checked_reply(DROP, [DAILY, ALIGNED], ["ev.aligned"]) == ("", True)


def test_both_coverage_methods_are_supported_without_interchanging_their_values():
    facts = dict(common_only=True, common_count=34, unit="kW", current_value=4388.4, baseline_value=4321.02,
                 change_pct=1.56, direction="上升", observed_change_pct=-4.04, observed_direction="下降", observed_counts=[39, 40],
                 observed_current_value=4728.10, observed_baseline_value=4926.98)
    common = dict(output_id="common", evidence_ids=["shared"], facts=facts,
                  answer="固定 34 个共同网格，负荷 4,388.40 kW，较同期均值 4,321.02 kW 上升 1.56%。")
    text = "按每日有效网格计算，当前负荷 4,728.10 kW，比同期均值 4,926.98 kW 下降 4.04%，固定 34 个共同网格后，当前负荷 4,388.40 kW，较同期均值 4,321.02 kW 上升 1.56%。"
    assert checked_reply(text, [common], []) == (text, False)
    for bad in [text.replace("下降", "上升"), text.replace("上升", "下降"), text.replace("4.04%", "1.56%"),
                text.replace("4,728.10", "4,388.40"), text.replace("4,388.40", "4,321.02"),
                text.replace("34 个共同网格", "39 个共同网格")]:
        assert checked_reply(bad, [common], []) == ("", True)


def test_curve_extrema_are_verifiable_from_compact_rows_and_derivatives_require_same_evidence():
    original = dict(output_id="turn:raw", unit="kW", scope=SCOPE, window={"date": DAY},
                    evidence_ids=["ev.daily"], facts=dict(curve=True, peak_slot=79, min_slot=1,
                    peak_value=4728.1, min_value=1083.0, avg_value=1615.1365, row_count=96),
                    answer="全天有效观测平均负荷 1,615.14 kW，峰值出现在 slot 79（19:30，4,728.10 kW）。")
    low = "最低值出现在 00:00（slot 1），约 1,083.00 kW。"
    assert checked_reply(low, [original], []) == (low, False)
    for wrong in [low.replace("00:00", "19:30"), low.replace("1,083.00", "4,728.10")]:
        assert checked_reply(wrong, [original], []) == ("", True)
    assert checked_reply(DROP, [original, DAILY], ["ev.daily"]) == (DROP, False)
    assert checked_reply(DROP, [original, dict(DAILY, evidence_ids=["ev.x"])], ["turn:raw"]) == ("", True)


def test_ranked_subset_survives_semicolon_without_turning_it_into_a_city_minimum():
    rows = [{"district": "杨浦区", "energy_kwh": 392410.68}, {"district": "宝山区", "energy_kwh": 285000},
            {"district": "静安区", "energy_kwh": 243160.23}]
    rank = dict(output_id="rank", query_spec={"intent": "ranking", "direction": "DESC"},
                answer="依次为杨浦区（392,410.68 kWh）、宝山区（285,000 kWh）、静安区（243,160.23 kWh）。",
                table={"rows": rows})
    good = "其中杨浦区最高，为392,410.68 kWh；静安区最低，为243,160.23 kWh。"
    assert checked_reply(good, [rank], []) == (good, False)
    for bad in [good.replace("静安区最低", "静安区全市最低"), good.replace("静安区", "宝山区"),
                good.replace("392,410.68", "243,160.23"), good.replace("静安区最低", "静安区最高")]:
        assert checked_reply(bad, [rank], []) == ("", True)
