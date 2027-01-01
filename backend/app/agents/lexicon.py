"""Domain lexicon and deterministic slot extraction (Owned by Role C, aligned with v1.2 §11.1).

Time slot formula (v1.2 §11.1):
  slot = 1 + floor((hour * 60 + minute) / 15)
  - 00:00 -> 1
  - 17:00 -> 69
  - 17:45 -> 72
  - 18:00 -> 73  (unified start-time rule replacing original taskbook 18点=72 conflict)
  - 23:45 -> 96
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date as dt_date

from app.agents.semantic.dimensions import (
    SHANGHAI_DISTRICTS,
    StreetCache,
    extract_districts_in_order,
    get_default_street_cache,
)
from app.agents.semantic.synonyms import (
    AMBIGUOUS_LOAD_CUES,
    FILTER_OP_SYNONYMS,
    LOAD_DISAMBIGUATING_QUALIFIERS,
    METRIC_SYNONYMS,
    TIME_EXPLICIT_QUALIFIERS,
    TIME_WINDOW_KEYWORDS,
    mentioned_metrics,
    parse_chinese_or_arabic_int,
)

MAX_TOP_N = 20
VALID_DATE_MIN = "2026-09-01"
VALID_DATE_MAX = "2026-09-07"

_GRID_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(\d+_\d+)(?![A-Za-z0-9_])")
_FULL_DATE_RE = re.compile(r"(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*[日号]?")
_MONTH_DAY_ZH_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_MONTH_DAY_DASH_RE = re.compile(r"(?<!\d)(0?\d|1[0-2])-(0?[1-9]|[12]\d|3[01])(?!\d)")
_DATE_RANGE_RE = re.compile(
    r"(?<!\d)(?:(20\d{2})\s*[-/年]\s*)?(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*[日号]?"
    r"\s*(?:至|到|~|～|—|-)\s*(?:(20\d{2})\s*[-/年]\s*)?(?:(\d{1,2})\s*[-/月]\s*)?(\d{1,2})(?!\d|\s*[点:：])\s*[日号]?"
)

_SLOT_RANGE_RE = re.compile(
    r"(?:slot\s*|第\s*(?=\d{1,2}\s*[-~～–—至到]\s*\d{1,2}\s*(?:个?时)?段))"
    r"(\d{1,2})\s*[-~～–—至到]\s*(\d{1,2})(?!\d)",
    re.IGNORECASE,
)
_HHMM_RANGE_RE = re.compile(
    r"(\d{1,2})\s*[:：]\s*(\d{2})\s*[-~～–—至到]\s*(\d{1,2})\s*[:：]\s*(\d{2})"
)
_HOUR_RANGE_RE = re.compile(
    r"(\d{1,2})\s*点\s*(?:半|(\d{1,2})\s*分?)?\s*[-~～–—至到]\s*(\d{1,2})\s*点\s*(?:半|(\d{1,2})\s*分?)?"
)
_SLOT_SINGLE_RE = re.compile(r"(?:slot\s*|第\s*(?=\d{1,2}\s*(?:段|时段|个时段)))(\d{1,2})(?!\d)", re.IGNORECASE)
_HHMM_SINGLE_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?!\d)")
_HOUR_SINGLE_RE = re.compile(r"(\d{1,2})\s*点\s*(?:(半)|(\d{1,2})\s*分?)?")

_TOP_N_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"top\s*([0-9]+)", re.IGNORECASE),
    re.compile(r"前\s*([一二两三四五六七八九十0-9]+)"),
    re.compile(r"(?:最多|最高|最大|最低|最少)的\s*([一二两三四五六七八九十0-9]+)\s*(?:个|条|名|家|位)?"),
)

_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[%％]")
_SPOKEN_PERCENT_RE = re.compile(r"百分之\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十零百]+(?:点[零一二三四五六七八九]+)?)")
_SINGLE_ENTITY = ("哪一天", "哪天", "哪个区", "哪个街道", "哪一网格", "哪个网格")
_EXTREME = ("最高", "最多", "最大", "最低", "最少")
_COUNT_QUESTION_RE = re.compile(r"(?:有多少|多少个|多少根|几个|几根|数量|总数|共有多少)")


@dataclass
class ExtractedSlots:
    """Normalized slots extracted before invoking template matching or LLM fallback."""

    district: str | None = None
    street: str | None = None
    metric: str | None = None
    slot: int | None = None
    data_date: str | None = None
    threshold: float | None = None
    top_n: int | None = None

    # Extended BE-M2 slots (all defaulted for full backward compatibility)
    grid_id: str | None = None
    compare_districts: list[str] = field(default_factory=list)
    date_out_of_range: str | None = None
    slot_window: tuple[int, int] | None = None
    time_explicit: bool = False
    metric_ambiguous: bool = False
    street_candidates: list[str] = field(default_factory=list)
    count_of: str | None = None
    op: str | None = None
    date_range: tuple[str, str] | None = None


def hour_to_slot(hour: int, minute: int = 0) -> int:
    """Convert Asia/Shanghai HH:MM to 1-based slot (1..96) using v1.2 §11.1 start-time rule."""
    if not (0 <= hour <= 23):
        raise ValueError(f"Hour out of range (expected 0..23): {hour}")
    if not (0 <= minute < 60):
        raise ValueError(f"Minute out of range (expected 0..59): {minute}")
    return 1 + (hour * 60 + minute) // 15


def percent_to_ratio(pct: float) -> float:
    """Convert user percentage value (e.g. 1.0 for '1%') to stored decimal ratio (0.01)."""
    return round(pct / 100.0, 6)


_DAY_OF_MONTH = re.compile(
    r"(?<![0-9年月第])([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*号"
    r"(?=\s*(?:全天|当日|凌晨|早上|上午|下午|中午|晚上|晚间|傍晚|每|分时|全日|\d{1,2}[:点]))"
)


def normalize_calendar_day(question: str) -> str:
    """Disambiguate a day number before a temporal expression in a single-month snapshot."""
    if (VALID_DATE_MIN[:7] != VALID_DATE_MAX[:7] or _FULL_DATE_RE.search(question)
            or _MONTH_DAY_ZH_RE.search(question) or _MONTH_DAY_DASH_RE.search(question)):
        return question

    def expand(match):
        day = parse_chinese_or_arabic_int(match.group(1))
        return f" {VALID_DATE_MAX[:7]}-{day:02} " if day and 1 <= day <= 31 else match.group()

    return _DAY_OF_MONTH.sub(expand, question)


def _extract_date(question: str) -> tuple[str | None, str | None]:
    """Return `(valid_data_date, out_of_range_date)`."""
    year, month, day = None, None, None
    question = normalize_calendar_day(question)
    m_full = _FULL_DATE_RE.search(question)
    if m_full:
        year, month, day = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
    else:
        m_zh = _MONTH_DAY_ZH_RE.search(question)
        if m_zh:
            year, month, day = 2026, int(m_zh.group(1)), int(m_zh.group(2))
        else:
            m_dash = _MONTH_DAY_DASH_RE.search(question)
            if m_dash:
                year, month, day = 2026, int(m_dash.group(1)), int(m_dash.group(2))

    if year is None or month is None or day is None:
        return None, None
    try:
        parsed = dt_date(year, month, day).isoformat()
    except ValueError:
        return None, f"{year:04d}-{month:02d}-{day:02d}"
    if VALID_DATE_MIN <= parsed <= VALID_DATE_MAX:
        return parsed, None
    return None, parsed


def negation_context(text: str) -> str:
    """Disambiguate 分别查 from 别查 for guards only. Never rewrite the user message."""
    return re.sub(r"(?<!部)分别", "各自", text)


def _normalize_hours(question: str) -> str:
    return re.sub(r"(?<=\d)时(?!段|间|钟|区|序)", "点", question)


def point_slots(question: str) -> tuple[int, ...] | None:
    """Use the same clock parser for each explicit point, without expanding ranges."""
    question = _normalize_hours(question)
    matches = sorted((m for pattern in (_SLOT_SINGLE_RE, _HHMM_SINGLE_RE, _HOUR_SINGLE_RE)
                      for m in pattern.finditer(question)), key=lambda m: m.start())
    if any(not re.fullmatch(r"\s*(?:以及|[和与及、，,])\s*", question[a.end():b.start()])
           for a, b in zip(matches, matches[1:])):
        return None  # Corrections, alternatives and independent clauses are not a list.
    points = [_extract_time_slots(m[0])[0] for m in matches]
    return tuple(dict.fromkeys(points)) if all(points) else None


def _extract_time_slots(question: str) -> tuple[int | None, tuple[int, int] | None, bool]:
    """Return `(slot, slot_window, time_explicit)`."""
    question = _normalize_hours(question)
    # 1. Explicit slot range: slot 69-80
    m_sr = _SLOT_RANGE_RE.search(question)
    if m_sr:
        s1, s2 = int(m_sr.group(1)), int(m_sr.group(2))
        if 1 <= s1 <= 96 and 1 <= s2 <= 96:
            return None, (min(s1, s2), max(s1, s2)), True

    # 2. Explicit HH:MM-HH:MM range: 17:00-20:00
    m_hr = _HHMM_RANGE_RE.search(question)
    if m_hr:
        h1, m1 = int(m_hr.group(1)), int(m_hr.group(2))
        h2, m2 = int(m_hr.group(3)), int(m_hr.group(4))
        if 0 <= h1 <= 23 and 0 <= m1 < 60 and 0 <= h2 <= 23 and 0 <= m2 < 60:
            s1 = hour_to_slot(h1, m1)
            # End boundary like 20:00 is exclusive end of slot 80
            if m2 == 0 and h2 > h1:
                s2 = hour_to_slot(h2 - 1, 45)
            else:
                s2 = hour_to_slot(h2, m2)
            return None, (min(s1, s2), max(s1, s2)), True

    # 3. Explicit X点到Y点 range
    m_zh_r = _HOUR_RANGE_RE.search(question)
    if m_zh_r:
        h1 = int(m_zh_r.group(1))
        m1 = int(m_zh_r.group(2)) if m_zh_r.group(2) else (30 if "半" in m_zh_r.group(0).split("点")[1] else 0)
        h2 = int(m_zh_r.group(3))
        m2 = int(m_zh_r.group(4)) if m_zh_r.group(4) else 0
        if 0 <= h1 <= 23 and 0 <= m1 < 60 and 0 <= h2 <= 24 and 0 <= m2 < 60:
            s1 = hour_to_slot(h1, m1)
            if h2 == 24 and m2 == 0:
                s2 = 96
            elif m2 == 0 and h2 > h1:
                s2 = hour_to_slot(h2 - 1, 45)
            else:
                s2 = hour_to_slot(min(h2, 23), m2)
            return None, (min(s1, s2), max(s1, s2)), True

    # 4. Single slot N
    m_s = _SLOT_SINGLE_RE.search(question)
    if m_s:
        s = int(m_s.group(1))
        if 1 <= s <= 96:
            return s, None, True

    # 5. Single HH:MM
    m_hm = _HHMM_SINGLE_RE.search(question)
    if m_hm:
        h, m = int(m_hm.group(1)), int(m_hm.group(2))
        if 0 <= h <= 23 and 0 <= m < 60:
            return hour_to_slot(h, m), None, True

    # 6. Single N点 / N点半 / N点M分
    m_h = _HOUR_SINGLE_RE.search(question)
    if m_h:
        h = int(m_h.group(1))
        if 0 <= h <= 23:
            if m_h.group(2):
                m = 30
            elif m_h.group(3):
                m = int(m_h.group(3))
            else:
                m = 0
            if 0 <= m < 60:
                return hour_to_slot(h, m), None, True

    # 7. Named period window ("傍晚", "晚高峰", etc.)
    for kw, window in TIME_WINDOW_KEYWORDS:
        if kw in question:
            return None, window, True

    # 8. Time-series / explicit time inquiry ("几点", "曲线", "分时")
    if any(q in question for q in TIME_EXPLICIT_QUALIFIERS):
        return None, None, True

    return None, None, False


def extract_top_n(question: str, *, limit: int | None = MAX_TOP_N) -> int | None:
    # For “把前五改成前三”, only the replacement is a requested limit.
    question = re.split(r"(?:改成|换成|改为|换为|调整为)\s*(?=前|top)", question, flags=re.I)[-1]
    for pat in _TOP_N_PATTERNS:
        m = pat.search(question)
        if m:
            parsed = parse_chinese_or_arabic_int(m.group(1))
            if parsed is not None and (parsed > 0 or limit is None):
                return min(limit, parsed) if limit is not None else parsed
    if any(noun in question for noun in _SINGLE_ENTITY) and any(op in question for op in _EXTREME):
        return 1
    return None


_OPS = dict(FILTER_OP_SYNONYMS)
_OPERATOR = re.compile("|".join(map(re.escape, sorted(_OPS, key=len, reverse=True))))
_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)(?![\d.]|\s*(?:月|日|号|点|:|：|-))")
Predicate = tuple[str, float]


def _percentage(match: re.Match) -> float | None:
    token = match[1]
    if token[0].isdigit():
        return percent_to_ratio(float(token))
    whole, _, decimal = token.partition("点")
    number = {"零": 0, "一百": 100}.get(whole, parse_chinese_or_arabic_int(whole))
    if number is not None:
        digits = decimal.translate(str.maketrans("零一二三四五六七八九", "0123456789"))
        return percent_to_ratio(float(f"{number}.{digits}"))
    return None


def percentage_values(text: str) -> set[float]:
    return {value for pattern in (_PERCENT_RE, _SPOKEN_PERCENT_RE) for match in pattern.finditer(text)
            if (value := _percentage(match)) is not None}


def comparisons(text: str) -> tuple[Predicate, ...]:
    """Match the longest operator *at each position*, with its adjacent amount only."""
    pairs = []
    operators = list(_OPERATOR.finditer(text))
    for match in operators:
        tail = text[match.end():].lstrip()
        percent = _PERCENT_RE.match(tail) or _SPOKEN_PERCENT_RE.match(tail)
        number = _AMOUNT.match(tail)
        value = _percentage(percent) if percent else float(number[1]) if number else None
        if value is not None:
            pairs.append((_OPS[match[0]], value))
    if not pairs and len(operators) <= 1:
        # Standalone percentages and follow-ups such as “门槛设为…，超过的有几格”.
        percents = [*_PERCENT_RE.finditer(text), *_SPOKEN_PERCENT_RE.finditer(text)]
        op = _OPS[operators[0][0]] if operators else ">"
        if len(percents) == 1 and (value := _percentage(percents[0])) is not None:
            pairs.append((op, value))
        elif operators:
            cutoffs = re.findall(r"(?:阈值|门槛)\s*(?:改为|改成|调整为|设为|为|是)\s*(\d+(?:\.\d+)?)", text)
            if len(cutoffs) == 1:
                pairs.append((op, float(cutoffs[0])))
    return tuple(dict.fromkeys(pairs))


def comparison_groups(text: str) -> tuple[tuple[Predicate, ...], ...]:
    """One group per requested count. A bounded interval has two conjunctive predicates."""
    pairs = comparisons(text)
    if len(pairs) == 2 and {op[0] for op, _ in pairs} == {"<", ">"}:
        # Two independent count questions can share a metric. Words like
        # “数量有多少” in a single question still describe one count.
        markers = list(_OPERATOR.finditer(text))
        separate = (_COUNT_QUESTION_RE.search(text[markers[0].end():markers[-1].start()])
                    or re.search(r"分别|各(?:有|是|多少|几)|[？?；;]|或", text.rstrip("？?；;。 ")))
        if not separate:
            return (tuple(sorted(pairs, reverse=True)),)
    return tuple((pair,) for pair in pairs)


def coordinated_grid_ids(text: str) -> tuple[str, ...]:
    """Only adjacent grid names share a predicate. Never combine separate clauses."""
    matches = list(_GRID_ID_RE.finditer(text))
    if len(matches) < 2 or not all(
        re.fullmatch(r"\s*(?:以及|[和与及、，,])\s*(?:网格\s*)?", text[a.end():b.start()])
        for a, b in zip(matches, matches[1:])
    ):
        return ()
    return tuple(dict.fromkeys(m.group(1) for m in matches))


def extract_slots(
    question: str,
    *,
    street_cache: StreetCache | None = None,
) -> ExtractedSlots:
    """Deterministic lexicon extraction for districts, 226 streets, dates, slots, metrics, TopN, and thresholds."""
    slots = ExtractedSlots()
    if not question:
        return slots

    # Only a negated scope before an explicit replacement can be discarded.
    question = re.sub(r"(?:别看|不看|不要看|不用看)[^，,。；;]{1,20}[，,；;]\s*(?=只|换|改|看|查)", "", question)

    # 1. Grid ID
    m_grid = _GRID_ID_RE.search(question)
    if m_grid:
        slots.grid_id = m_grid.group(1)

    # 2. Districts (full + aliases, preserving order)
    districts = extract_districts_in_order(question)
    if districts:
        slots.district = districts[0]
        if len(districts) >= 2:
            slots.compare_districts = districts

    # 3. 226 Shanghai streets (with duplicate-street disambiguation)
    cache = street_cache or get_default_street_cache()
    matched_street, candidate_districts = cache.match_in_text(
        question, district_hint=slots.district
    )
    if matched_street:
        slots.street = matched_street
        if len(candidate_districts) == 1:
            if slots.district is None:
                slots.district = candidate_districts[0]
        elif len(candidate_districts) > 1:
            if slots.district and slots.district in candidate_districts:
                slots.street_candidates = [slots.district]
            else:
                slots.street_candidates = candidate_districts
    elif candidate_districts:
        slots.street_candidates = candidate_districts

    # 4. Date + out-of-range detection
    valid_date, oor_date = _extract_date(question)
    slots.data_date = valid_date
    slots.date_out_of_range = oor_date
    range_match = _DATE_RANGE_RE.search(question)
    if range_match:
        y1, m1, d1, y2, m2, d2 = range_match.groups()
        start = f"{y1 or '2026'}-{int(m1):02}-{int(d1):02}"
        end = f"{y2 or y1 or '2026'}-{int(m2 or m1):02}-{int(d2):02}"
        slots.date_range = (start, end)
        slots.data_date = None
        if not VALID_DATE_MIN <= start <= end <= VALID_DATE_MAX:
            slots.date_out_of_range = f"{start} 至 {end}"

    # 5. Time slot / slot window
    slot, slot_window, time_explicit = _extract_time_slots(question)
    slots.slot = slot
    slots.slot_window = slot_window
    slots.time_explicit = time_explicit

    # 6. TopN
    slots.top_n = extract_top_n(re.sub(r"前\s*[一二两三四五六七八九十0-9]+\s*天", "", question))

    # 7. Threshold & operator
    pairs = comparisons(question)
    if len(pairs) == 1:
        slots.op, slots.threshold = pairs[0]
    elif not pairs and (match := _OPERATOR.search(question)):
        slots.op = _OPS[match[0]]

    # 8. Metric & count_of resolution
    named = mentioned_metrics(question)
    slots.metric = next((key for _, key in METRIC_SYNONYMS if key in named), None)
    is_count_q = bool(_COUNT_QUESTION_RE.search(question))
    if slots.metric == "piled_grid_count":
        slots.count_of = "grid_id"
    elif is_count_q and (pairs or slots.metric in (None, "grid_count")) and (
        "网格" in question or "格数" in question
    ):
        slots.count_of = "grid_id"
        if slots.metric is None:
            slots.metric = "grid_count"
    elif is_count_q and slots.metric in (None, "pile_count") and "桩" in question:
        slots.count_of = "pile_id"
        if slots.metric is None:
            slots.metric = "pile_count"

    # 9. Ambiguous load detection (e.g. "杨浦区的负荷是多少？" without daily/peak/slot context)
    has_load_cue = any(cue in question for cue in AMBIGUOUS_LOAD_CUES)
    has_qualifier = any(q in question for q in LOAD_DISAMBIGUATING_QUALIFIERS)
    if (
        has_load_cue
        and slots.metric in ("charge_load_kw", None)
        and not slots.time_explicit
        and slots.slot is None
        and slots.slot_window is None
        and not has_qualifier
        and "实时" not in question
        and "最新" not in question
        and "预测" not in question
    ):
        slots.metric_ambiguous = True

    return slots


_CITY_SCOPE_RE = re.compile(r"上海全市|全上海市|全上海|上海市|全市|上海")


def is_city_scope(text: str, slots: ExtractedSlots | None = None) -> bool:
    """Explicit whole-city wording with no local district/street/grid anchor."""
    value = str(text or "")
    if not value or not _CITY_SCOPE_RE.search(value):
        return False
    slots = slots or extract_slots(value)
    return not (slots.district or slots.street or slots.grid_id or slots.street_candidates)


def mask_time_expressions(text: str) -> str:
    """Blank recognized date/time spans after their values are captured in slots."""
    value = _normalize_hours(str(text or ""))
    for pattern in (
        _DATE_RANGE_RE, _HHMM_RANGE_RE, _HOUR_RANGE_RE, _SLOT_RANGE_RE,
        _FULL_DATE_RE, _MONTH_DAY_ZH_RE, _MONTH_DAY_DASH_RE,
        _HHMM_SINGLE_RE, _HOUR_SINGLE_RE, _SLOT_SINGLE_RE,
    ):
        value = pattern.sub(" ", value)
    return value


__all__ = [
    "ExtractedSlots",
    "MAX_TOP_N",
    "SHANGHAI_DISTRICTS",
    "VALID_DATE_MAX",
    "VALID_DATE_MIN",
    "extract_slots",
    "hour_to_slot",
    "is_city_scope",
    "mask_time_expressions",
    "percent_to_ratio",
]
