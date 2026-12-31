"""Domain synonym maps for metrics, intents, group-bys, time expressions, TopN, and operators (Owned by Role C)."""

from __future__ import annotations

import re

# Ordered longest-first so compound terms match before base terms
METRIC_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("日均充电负荷", "avg_charge_load_kw"),
    ("平均充电负荷", "avg_charge_load_kw"),
    ("日均充电功率", "avg_charge_load_kw"),
    ("日均功率", "avg_charge_load_kw"),
    ("平均功率", "avg_charge_load_kw"),
    ("日均负荷", "avg_charge_load_kw"),
    ("平均负荷", "avg_charge_load_kw"),
    ("日均负载率", "load_ratio"),
    ("平均负载率", "load_ratio"),
    ("日均充电车数", "avg_charging_veh_count"),
    ("日均充电车辆数", "avg_charging_veh_count"),
    ("日均车辆数", "avg_veh_count"),
    ("日均车流", "avg_veh_count"),
    ("峰值负荷", "peak_load_kw"),
    ("最高负荷", "peak_load_kw"),
    ("最大负荷", "peak_load_kw"),
    ("尖峰负荷", "peak_load_kw"),
    ("有桩网格数", "piled_grid_count"),
    ("有桩格数", "piled_grid_count"),
    ("供需缺口", "gap_score"),
    ("缺口得分", "gap_score"),
    ("缺口", "gap_score"),
    ("闲置得分", "idle_score"),
    ("闲置", "idle_score"),
    ("缺测率", "missing_rate"),
    ("缺失率", "missing_rate"),
    ("负载率", "load_ratio"),
    ("利用率", "load_ratio"),
    ("日充电量", "energy_kwh"),
    ("总充电量", "energy_kwh"),
    ("充电量", "energy_kwh"),
    ("用电量", "energy_kwh"),
    ("电量", "energy_kwh"),
    ("额定总容量", "capacity_kw"),
    ("总装机容量", "capacity_kw"),
    ("装机容量", "capacity_kw"),
    ("额定功率", "capacity_kw"),
    ("额定总功率", "capacity_kw"),
    ("额定容量", "capacity_kw"),
    ("总容量", "capacity_kw"),
    ("容量", "capacity_kw"),
    ("充电的车辆", "charging_veh_count"),
    ("充电车辆数", "charging_veh_count"),
    ("充电车数", "charging_veh_count"),
    ("充电车", "charging_veh_count"),
    ("车辆数", "veh_count"),
    ("车流量", "veh_count"),
    ("车流", "veh_count"),
    ("车辆", "veh_count"),
    ("充电桩数", "pile_count"),
    ("充电桩", "pile_count"),
    ("总桩数", "pile_count"),
    ("桩数", "pile_count"),
    ("根充电桩", "pile_count"),
    ("充电负荷", "charge_load_kw"),
    ("网侧负荷", "charge_load_kw"),
    ("负荷", "charge_load_kw"),
    ("功率", "charge_load_kw"),
    ("网格数", "grid_count"),
    ("多少个网格", "grid_count"),
    ("几个网格", "grid_count"),
    ("网格数量", "grid_count"),
    ("格数", "grid_count"),
)

AMBIGUOUS_LOAD_CUES: tuple[str, ...] = (
    "充电负荷",
    "负荷",
    "功率",
)

LOAD_DISAMBIGUATING_QUALIFIERS: tuple[str, ...] = (
    "日均",
    "平均",
    "日负荷",
    "每日",
    "全天",
    "峰值",
    "谷值",
    "低谷",
    "波谷",
    "最高负荷",
    "最大负荷",
    "曲线",
    "趋势",
    "分时",
    "分时段",
    "96",
    "各时段",
    "每个时段",
    "哪些时段",
    "哪一时段",
    "哪个时段",
    "什么时段",
    "时段",
    "时刻",
)

TIME_EXPLICIT_QUALIFIERS: tuple[str, ...] = (
    "几点",
    "何时",
    "什么时候",
    "哪一时段",
    "哪个时段",
    "哪些时段",
    "哪几个时段",
    "什么时段",
    "各时段",
    "每个时段",
    "分时段",
    "哪个时刻",
    "哪些时刻",
    "分时",
    "趋势",
    "曲线",
)

TIME_WINDOW_KEYWORDS: tuple[tuple[str, tuple[int, int]], ...] = (
    ("傍晚", (69, 80)),
    ("晚高峰", (69, 80)),
    ("故障窗口", (69, 80)),
    ("早高峰", (29, 36)),
    ("午间", (49, 56)),
)

RANKING_CUES: tuple[str, ...] = (
    "前五",
    "前十",
    "前三",
    "前二十",
    "最多",
    "最高",
    "最大",
    "最低",
    "最少",
    "排名",
    "排行",
    "榜单",
    "top",
    "TOP",
    "Top",
    "哪一天",
    "哪天",
    "哪个区",
    "哪些区",
    "哪个街道",
    "哪些街道",
    "哪几个",
)

COMPARE_CUES: tuple[str, ...] = (
    "对比",
    "比较",
    "相比",
    "vs",
    "VS",
    "差多少",
    "差异",
    "和",
    "与",
)

NAVIGATE_CUES: tuple[str, ...] = (
    "定位",
    "跳转",
    "打开大屏",
    "到大屏",
    "地图上",
)

GROUP_BY_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("按区", "district"),
    ("各区", "district"),
    ("各个区", "district"),
    ("区", "district"),
    ("行政区", "district"),
    ("按街道", "street"),
    ("各街道", "street"),
    ("各个街道", "street"),
    ("街道", "street"),
    ("按网格", "grid_id"),
    ("各网格", "grid_id"),
    ("每个网格", "grid_id"),
    ("网格", "grid_id"),
    ("按天", "date"),
    ("每天", "date"),
    ("哪一天", "date"),
    ("哪天", "date"),
    ("分日", "date"),
    ("按时段", "slot"),
    ("各时段", "slot"),
    ("分时", "slot"),
    ("桩型", "group_key"),
)

CHINESE_NUMERALS: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
    "十三": 13,
    "十四": 14,
    "十五": 15,
    "十六": 16,
    "十七": 17,
    "十八": 18,
    "十九": 19,
    "二十": 20,
    "三十": 30,
    "五十": 50,
}

# Ordered longest-first so ">=" matches before ">"
FILTER_OP_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("大于等于", ">="),
    ("不少于", ">="),
    ("不低于", ">="),
    ("至少", ">="),
    ("小于等于", "<="),
    ("不超过", "<="),
    ("不高于", "<="),
    ("至多", "<="),
    (">=", ">="),
    ("<=", "<="),
    ("!=", "!="),
    ("≥", ">="),
    ("≤", "<="),
    ("≠", "!="),
    ("＞＝", ">="),
    ("＜＝", "<="),
    ("＞", ">"),
    ("＜", "<"),
    ("＝", "="),
    ("不等于", "!="),
    ("超过", ">"),
    ("高于", ">"),
    ("大于", ">"),
    ("多于", ">"),
    ("低于", "<"),
    ("小于", "<"),
    ("少于", "<"),
    ("等于", "="),
    (">", ">"),
    ("<", "<"),
    ("=", "="),
)


def parse_chinese_or_arabic_int(token: str) -> int | None:
    """Parse Chinese ('五', '十二', '二十') or Arabic ('10') positive integers."""
    cleaned = (token or "").strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return int(cleaned)
    if cleaned in CHINESE_NUMERALS:
        return CHINESE_NUMERALS[cleaned]
    m = re.fullmatch(r"([二三四五六七八九])?十([一二三四五六七八九])?", cleaned)
    if m:
        tens = CHINESE_NUMERALS.get(m.group(1), 1) if m.group(1) else 1
        ones = CHINESE_NUMERALS.get(m.group(2), 0) if m.group(2) else 0
        return tens * 10 + ones
    return None


__all__ = [
    "AMBIGUOUS_LOAD_CUES",
    "CHINESE_NUMERALS",
    "COMPARE_CUES",
    "FILTER_OP_SYNONYMS",
    "GROUP_BY_SYNONYMS",
    "LOAD_DISAMBIGUATING_QUALIFIERS",
    "METRIC_SYNONYMS",
    "NAVIGATE_CUES",
    "RANKING_CUES",
    "TIME_EXPLICIT_QUALIFIERS",
    "TIME_WINDOW_KEYWORDS",
    "parse_chinese_or_arabic_int",
]


_LABELS = sorted(METRIC_SYNONYMS, key=lambda pair: -len(pair[0]))
_PILED_GRID = r"有桩(?:的)?网?格"
_PILED_COUNT = re.compile(
    rf"(?:多少|几)个?{_PILED_GRID}|{_PILED_GRID}(?:的)?(?:总?数|个数|(?:共有|有|共)?(?:多少|几)(?:个|(?=\W|$)))"
)


def mentioned_metrics(text: str) -> tuple[str, ...]:
    """A population or data-quality qualifier alone does not request another measure."""
    found = {}
    count = _PILED_COUNT.search(text)
    if count:
        found["piled_grid_count"] = count.start()
        text = _PILED_COUNT.sub(lambda m: " " * len(m[0]), text)
    # Longest non-overlapping labels, so 充电车辆数 is not also 车辆数.
    for label, key in _LABELS:
        if label in text:
            found.setdefault(key, text.index(label))
            text = text.replace(label, " " * len(label))
    if not found:
        if "缺测" in text:
            return ("missing_rate",)
        if re.search(_PILED_GRID, text):
            return ("piled_grid_count",)
    return tuple(sorted(found, key=found.get))
