"""Domain lexicon and deterministic slot extraction (Owned by Role C).

Covers: 16 Shanghai districts, 226 streets, metric synonyms, hour/HH:MM -> slot (1..96),
percentage -> ratio (1% -> 0.01), and TopN clamping (<= 20).
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_TOP_N = 20

SHANGHAI_DISTRICTS: tuple[str, ...] = (
    "浦东新区",
    "黄浦区",
    "徐汇区",
    "长宁区",
    "静安区",
    "普陀区",
    "虹口区",
    "杨浦区",
    "闵行区",
    "宝山区",
    "嘉定区",
    "金山区",
    "松江区",
    "青浦区",
    "奉贤区",
    "崇明区",
)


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


def hour_to_slot(hour: int, minute: int | None = None) -> int:
    """Convert natural-language hour ('18点' -> 72) or slot start HH:MM ('17:45' -> 72) to 1..96."""
    if not (0 <= hour <= 24):
        raise ValueError(f"Hour out of range: {hour}")
    if minute is None:
        raw = hour * 4
    else:
        if not (0 <= minute < 60):
            raise ValueError(f"Minute out of range: {minute}")
        raw = (hour * 60 + minute) // 15 + 1
    return max(1, min(96, raw))


def percent_to_ratio(pct: float) -> float:
    """Convert user percentage value (e.g. 1.0 for '1%') to stored decimal ratio (0.01)."""
    return round(pct / 100.0, 6)


def extract_slots(question: str) -> ExtractedSlots:
    """Deterministic lexicon extraction skeleton (Role C expands with 226 streets & synonyms)."""
    slots = ExtractedSlots()
    for d in SHANGHAI_DISTRICTS:
        if d in question:
            slots.district = d
            break
    return slots
