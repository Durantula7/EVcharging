"""Unified verification helpers: NaN/slot sanitization, operator cross-check, and grounded answer gate."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
import math
import re
from typing import Any

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.operators._common import slot_to_time_label
from app.agents.analysis.registry import get_operator
from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.semantic.synonyms import mentioned_metrics
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, STATIC_STREET_TO_DISTRICT

register_builtin_operators()

_UNIT_RE_PATTERN = r"kWh|kW|MWh|MW|%|根|辆|台|万千瓦时|万千瓦|万kWh|万kW|万度|兆瓦时|兆瓦|千瓦时|千瓦|度电|度"
_SCALED_UNIT_SPEC: dict[str, tuple[str, float]] = {
    "MW": ("kW", 1000.0),
    "兆瓦": ("kW", 1000.0),
    "万千瓦": ("kW", 10000.0),
    "万kW": ("kW", 10000.0),
    "千瓦": ("kW", 1.0),
    "MWh": ("kWh", 1000.0),
    "兆瓦时": ("kWh", 1000.0),
    "万千瓦时": ("kWh", 10000.0),
    "万kWh": ("kWh", 10000.0),
    "万度": ("kWh", 10000.0),
    "千瓦时": ("kWh", 1.0),
    "度电": ("kWh", 1.0),
    "度": ("kWh", 1.0),
}
_SCALED_QTY_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(万千瓦时|万千瓦|万kWh|万kW|万度|MWh|MW|兆瓦时|兆瓦|千瓦时|千瓦|度电|度)(?![A-Za-z])"
)
_DISTRICT_SHORT_TO_FULL: dict[str, str] = {
    d.removesuffix("新区").removesuffix("区"): d for d in SHANGHAI_DISTRICTS
}
_CIRCLED_DIGITS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_LIST_PREFIX_RE = re.compile(
    r"^(\s*(?:(?:[-*•]\s*)?(\d{1,2})\s*[.、．)）]|([" + _CIRCLED_DIGITS + r"]))\s*)"
)
_DATE_RANGE_HDR_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}\s*(?:至|到|~|[-–—])\s*\d{4}-\d{2}-\d{2}"
)


def _round_half_up(value: float, ndigits: int) -> float:
    if not math.isfinite(value):
        return value
    q = Decimal("1") if ndigits == 0 else Decimal("1." + "0" * ndigits)
    return float(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))


def has_non_finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(has_non_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_non_finite(v) for v in obj)
    return False


def validate_slot_range(rows: list[dict[str, Any]]) -> tuple[bool, list[Any]]:
    """Verify every `slot` / `target_slot` value in rows lies in `1..96`."""
    invalid: list[Any] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for skey in ("slot", "target_slot"):
            if skey in row and row[skey] is not None:
                try:
                    sval = int(row[skey])
                    if not (1 <= sval <= 96):
                        invalid.append(sval)
                except (TypeError, ValueError):
                    invalid.append(row[skey])
    return len(invalid) == 0, invalid


def sanitize_and_check_rows(
    raw_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Sanitize NaN/Inf to None and check slot 1..96 bounds."""
    clean_rows = sanitize_rows(list(raw_rows or []))
    no_nan = not has_non_finite(clean_rows)
    slot_ok, invalid_slots = validate_slot_range(clean_rows)
    checks = [
        {
            "name": "no_nan_or_inf",
            "passed": no_nan,
            "detail": "已清除所有 NaN/Inf 为 null" if no_nan else "存在非法浮点值",
        },
        {
            "name": "slot_range_valid",
            "passed": slot_ok,
            "detail": "所有时段位于 1..96" if slot_ok else f"检测到越界时段：{invalid_slots[:5]}",
        },
    ]
    return clean_rows, checks, (no_nan and slot_ok)


def verify_analysis_finding(
    operator_id: str,
    finding: dict[str, Any],
    relevant_evidence: dict[str, Any],
) -> tuple[bool, str]:
    """Independently verify an analysis operator finding against raw/sanitized evidence."""
    op = get_operator(operator_id)
    if op is None:
        return False, f"未注册的分析算子：{operator_id}"
    try:
        ok = bool(op.verify(finding, relevant_evidence))
    except Exception:
        ok = False
    if not ok:
        return False, "发现与源记录无法相互验证，暂不展示结论。"
    return True, "已根据原始证据独立复算并核验通过"


_UP = r"上升|上涨|增加|增长|升高|提高|增幅|升幅|[陡骤急]升|[升涨冲][至到]|高于"
_DOWN = r"下降|下跌|减少|降低|下滑|回落|降幅|跌幅|[陡骤急][落降]|[降跌][至到]|低于"
_CLOCK = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_READING = re.compile(r"([+−-]?)(\d+(?:\.\d+)?)(kW(?!h)|%)")


def _same_value(number, expected):
    return isinstance(expected, (int, float)) and math.isclose(number, expected, abs_tol=.00501)


def _curve_claim(text, facts):
    """Bind each value to one measured transition, interval mean or same-slot gap."""
    # Preserve the boundary in "19:30 4,728 kW".
    compact = re.sub(r"(" + _CLOCK + r")\s+(?=\d)", r"\1·", text)
    compact = re.sub(r"[,\s]", "", compact)
    if "全天" in compact and (facts.get("slot_from"), facts.get("slot_to")) != (1, 96):
        return False
    if any(int(m) != 15 for m in re.findall(r"(\d+)分钟", compact)):
        return False
    for match in re.finditer(r"\d{4}-\d\d-\d\d|(\d{1,2})月(\d{1,2})日", compact):
        compare = re.search(r"较|比|基准日?", compact[max(0, match.start() - 3):match.start()])
        expected = facts.get("baseline_dates", []) if compare or compact[match.end():].startswith("同期") else [facts.get("date")]
        value = "%02d-%02d" % (int(match[1]), int(match[2])) if match[1] else match[0]
        if not any(day and day.endswith(value) for day in expected):
            return False

    clock = slot_to_time_label
    events = {}
    for kind in ("rise", "drop"):
        if end := facts.get(kind + "_slot"):
            events[kind] = dict(start=clock(end - 1), end=clock(end), before=facts.get(kind + "_from_kw"),
                                after=facts.get(kind + "_to_kw"), delta=facts.get(kind + "_kw"),
                                pct=facts.get(kind + "_pct"), prior=facts.get("baseline_" + kind + "_delta_kw"))
    events["mean"] = dict(start=clock(facts["slot_from"]), end=clock(facts["slot_to"]),
                          before=facts.get("baseline_mean_kw"), after=facts.get("mean_kw"),
                          delta=facts.get("mean_gap_kw"), pct=facts.get("change_pct"))
    if slot := facts.get("largest_gap_slot"):
        events["gap"] = dict(end=clock(slot), before=facts.get("gap_baseline_kw"),
                             after=facts.get("gap_current_kw"), delta=facts.get("largest_gap_kw"),
                             pct=facts.get("largest_gap_pct"))
    for key in ("peak", "trough"):
        if slot := facts.get(key + "_slot"):
            events[key] = dict(end=clock(slot), after=facts.get(key + "_kw"))

    heading, sep, detail = compact.partition("：")
    windows = list(re.finditer(rf"{_CLOCK}[-–—至到]{_CLOCK}", heading)) if sep else []
    if len(windows) > 1:
        offsets = [0, *(m.start() for m in windows[1:]), len(heading)]
        parts = detail.split("，", len(windows) - 1)
        if len(parts) != len(windows):
            return False
        compact = "，".join(heading[a:b] + sep + part for a, b, part in zip(offsets, offsets[1:], parts))

    interval, point = None, None
    for clause in re.split(r"[，。；]", compact):
        times = re.findall(_CLOCK, clause)
        if times:
            if len(times) == 2 and re.search(_CLOCK + r"[^，。]*峰[^，。]*从" + _CLOCK, clause):
                times.reverse()
            interval = tuple(times) if len(times) == 2 else None
            point = times[0] if len(times) == 1 else None
            if len(times) > 2:
                return False
        relevant = {name: e for name, e in events.items() if not interval or (e.get("start"), e["end"]) == interval}
        if not relevant:
            return False
        if "峰值" in clause and point:
            peak = facts.get("peak_slot") or facts.get("rise_slot")
            if not peak or point != clock(peak):
                return False
        for kind, pattern in (("rise", _UP), ("drop", _DOWN)):
            if len(windows) > 1 and "：" in clause and re.search(pattern, clause.partition("：")[0]) and kind not in relevant:
                return False
            if point and re.search(rf"后(?:迅速|快速|立即|15分钟)?(?:{pattern})", clause):
                if events.get(kind, {}).get("start") != point:
                    return False
        for term, kind in (("最大回落|最大降幅", "drop"), ("最大上升|最大增幅", "rise"),
                           ("绝对差最大|最大绝对差|差异最大", "gap"), ("最低值|谷值", "trough")):
            if re.search(term, clause) and (kind not in relevant or point and events[kind]["end"] != point):
                return False
        if "缺测" in clause:
            if point and point not in {clock(s) for s in [*facts.get("missing_slots", []), *facts.get("partial_slots", [])]}:
                return False
            count = re.search(r"(\d+)条", clause)
            if count and (int(count[1]) != facts.get("missing_grid_records")
                          or point and len(facts.get("partial_slots", [])) != 1):
                return False

        start, origin = 0, None
        for q in _READING.finditer(clause):
            label = clause[start:q.start()]
            start = q.end()
            number = float(q[2])
            direction = -1 if re.search(_DOWN + "|低$", label) else 1 if re.search(_UP + "|高$", label) else 0
            sign = -1 if q[1] in ("-", "−") else 1 if q[1] == "+" else 0
            if q[3] == "%":
                role = "pct"
            elif re.search(r"基准.*变化", label):
                role = "prior"
            elif re.search(r"从|由|基准|同期均值|历史均值|同期$|前一日同点", label) and not re.search(r"同期[高低]$", label):
                role = "before"
            elif re.search(r"(?:[升降跌涨冲]|回落)[至到]|→", label):
                role = "after"
            elif direction or sign or re.search(r"相差|差值|偏差|少了|多了|同期[高低]", label):
                role = "delta"
            else:
                role = "after"
            if sign and direction and sign != direction:
                return False

            def supports(kind, event):
                expected = event.get(role)
                if expected is None or not _same_value(number, abs(expected)):
                    return False
                if re.search(r"均值|平均", label) and kind != "mean":
                    return False
                if re.search(r"相邻|上一时段|前一时段|15分钟", label) and kind not in ("rise", "drop"):
                    return False
                if (role != "prior" and re.search(r"基准日|目标日|同期|历史均值|前一[天日]|同点", label)
                        and kind not in ("mean", "gap")):
                    return False
                if point and kind == "mean" and not re.search(r"均值|平均", clause):
                    return False
                if point and point != event["end"] and not (
                    point == event.get("start") and (role == "before" or "15分钟" in clause)
                ):
                    return False
                if direction and kind in ("rise", "drop") and direction != (1 if kind == "rise" else -1):
                    return False
                if role in ("before", "after"):
                    if role == "before" and direction and (event.get("delta") or 0) * direction <= 0:
                        return False
                    return sign != -1
                return not (direction or sign) or (direction or sign) * expected > 0

            valid = {k for k, e in relevant.items() if supports(k, e)}
            if role == "after" and origin:
                valid &= origin
            if not valid:
                return False
            origin = valid if role == "before" and re.search(r"从|由", label) else None
    return True


def _collect_fact_quantities(obj: Any, out_q: set[tuple[float, str]], out_nums: set[float], out_signed: set[str]) -> None:
    """Recursively harvest numeric facts (including nested lists such as district_ranking)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) and math.isfinite(float(v)):
                fv = float(v)
                out_nums.add(fv)
                out_nums.add(_round_half_up(fv, 2))
                for suffix, label in (
                    ("_kw", "kW"),
                    ("_kwh", "kWh"),
                    ("pile_count", "根"),
                    ("veh_count", "辆"),
                    ("_pct", "%"),
                    ("_rate", "%"),
                ):
                    if k.endswith(suffix):
                        val = fv * 100.0 if (suffix == "_rate" and abs(fv) <= 1.0) else fv
                        out_q.add((val, label))
                        out_nums.add(val)
                        out_nums.add(_round_half_up(val, 2))
                        if suffix in ("_kw", "_kwh", "_pct") and fv > 0:
                            out_signed.add(f"+{val:g}")
                            out_signed.add(f"+{_round_half_up(val, 2):.2f}")
                            out_signed.add(f"+{_round_half_up(val, 2):g}")
                            if abs(val) >= 1000 and suffix in ("_kw", "_kwh"):
                                out_signed.add(f"+{int(_round_half_up(val, 0))}")
                if k in ("delta_value", "delta_kw", "delta_kwh", "error_kw", "change_pct", "diff", "gap_kw") and fv > 0:
                    out_signed.add(f"+{fv:g}")
                    out_signed.add(f"+{_round_half_up(fv, 2):.2f}")
                    out_signed.add(f"+{_round_half_up(fv, 2):g}")
                    if abs(fv) >= 1000:
                        out_signed.add(f"+{int(_round_half_up(fv, 0))}")
            else:
                _collect_fact_quantities(v, out_q, out_nums, out_signed)
    elif isinstance(obj, list):
        for item in obj[:100]:
            _collect_fact_quantities(item, out_q, out_nums, out_signed)


def _verify_scaled_quantities(
    clean: str,
    allowed_units: set[str],
    allowed_q: set[tuple[float, str]],
) -> tuple[bool, set[float], set[tuple[float, str]], set[str]]:
    """Fail-closed validation of legal physical unit conversions (MW/万千瓦↔kW, MWh/万度↔kWh)."""
    valid_nums: set[float] = set()
    valid_q: set[tuple[float, str]] = set()
    valid_units: set[str] = set()
    for match in _SCALED_QTY_RE.finditer(clean):
        raw_num, scaled_unit = match.group(1), match.group(2)
        base_unit, factor = _SCALED_UNIT_SPEC[scaled_unit]
        if base_unit not in allowed_units:
            return False, set(), set(), set()
        val = float(raw_num)
        converted = val * factor
        # Anti-zeroing: a rounded 0 cannot represent a non-zero reading
        base_candidates = [v for v, u in allowed_q if u == base_unit]
        if not base_candidates:
            return False, set(), set(), set()
        if val == 0 and not any(abs(v) < 1e-9 for v in base_candidates):
            return False, set(), set(), set()
        decimals = len(raw_num.partition(".")[2]) if "." in raw_num else 0
        # Allow half-ULP rounding in the displayed scaled unit plus small float epsilon
        tol = (0.505 * (10.0 ** (-decimals)) * factor) + 0.0051
        if not any(abs(converted - cand) <= tol for cand in base_candidates):
            return False, set(), set(), set()
        valid_nums.add(val)
        valid_q.add((val, scaled_unit))
        valid_units.add(scaled_unit)
    return True, valid_nums, valid_q, valid_units


def _add_large_power_energy_variants(
    base_q: set[tuple[float, str]],
    target_q: set[tuple[float, str]],
    target_nums: set[float],
) -> None:
    """Allow conservative rounded display variants ONLY for large float kW/kWh values (never counts/%/single_value/curves)."""
    for val, u in list(base_q):
        if u not in ("kW", "kWh"):
            continue
        r2 = _round_half_up(val, 2)
        target_q.add((r2, u))
        target_nums.add(r2)
        if abs(val) >= 100.0:
            r1 = _round_half_up(val, 1)
            target_q.add((r1, u))
            target_nums.add(r1)
        if abs(val) >= 1000.0:
            r0 = _round_half_up(val, 0)
            target_q.add((r0, u))
            target_nums.add(r0)


def _extract_signed_tokens(text: str) -> set[str]:
    """Extract signed deltas while ignoring date hyphens and clock ranges like 17:00-19:45."""
    stripped = _DATE_RANGE_HDR_RE.sub(" ", text)
    stripped = re.sub(r"\d{4}-\d{1,2}-\d{1,2}", " ", stripped)
    stripped = re.sub(rf"{_CLOCK}\s*[-–—]\s*{_CLOCK}", " ", stripped)
    stripped = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", " ", stripped)
    return set(re.findall(r"(?<![\dA-Za-z])[+−-]\d+(?:\.\d+)?", stripped))


def _check_two_district_comparison(
    clean: str,
    rows: list[dict[str, Any]],
    unit: str,
    allowed_q: set[tuple[float, str]],
    supported: set[float],
) -> bool:
    """Validate explicit two-district comparison statements (difference, multiple, and direction)."""
    if len(rows) != 2 or not all(isinstance(r, dict) and r.get("district") for r in rows):
        return True
    measure_keys = [
        k for k, v in rows[0].items()
        if k != "district" and isinstance(v, (int, float)) and not isinstance(v, bool)
        and isinstance(rows[1].get(k), (int, float)) and not isinstance(rows[1].get(k), bool)
    ]
    if not measure_keys:
        return True
    d0, d1 = str(rows[0]["district"]), str(rows[1]["district"])
    if d0 == d1:
        return True
    aliases = {
        d0: [d0, d0.removesuffix("新区").removesuffix("区")],
        d1: [d1, d1.removesuffix("新区").removesuffix("区")],
    }
    has_d0 = any(a in clean for a in aliases[d0])
    has_d1 = any(a in clean for a in aliases[d1])
    if not (has_d0 and has_d1):
        return True
    # Add derived difference / multiple / percentage gap to supported sets
    for mk in measure_keys:
        v0, v1 = float(rows[0][mk]), float(rows[1][mk])
        diff = abs(v0 - v1)
        supported.add(diff)
        supported.add(_round_half_up(diff, 2))
        supported.add(_round_half_up(diff, 1))
        if abs(diff) >= 1000:
            supported.add(_round_half_up(diff, 0))
        if unit:
            allowed_q.add((diff, unit))
            allowed_q.add((_round_half_up(diff, 2), unit))
        for denom, num in ((v1, v0), (v0, v1)):
            if abs(denom) > 1e-9:
                ratio = num / denom
                pct = abs(num - denom) / abs(denom) * 100.0
                for derived in (ratio, pct):
                    supported.add(derived)
                    supported.add(_round_half_up(derived, 2))
                    supported.add(_round_half_up(derived, 1))
                allowed_q.add((pct, "%"))
                allowed_q.add((_round_half_up(pct, 2), "%"))
                allowed_q.add((_round_half_up(pct, 1), "%"))
        # Direction check: "A 比 B 多/高" vs "A 比 B 少/低"
        cmp_re = re.compile(
            r"(" + "|".join(re.escape(a) for a in (*aliases[d0], *aliases[d1])) + r")"
            r"[^，。；]{0,12}(?:比|较|相比)\s*"
            r"(" + "|".join(re.escape(a) for a in (*aliases[d0], *aliases[d1])) + r")"
            r"[^，。；]{0,10}(多|高|大|少|低|小)"
        )
        for m in cmp_re.finditer(clean):
            lhs, rhs, word = m.group(1), m.group(2), m.group(3)
            lhs_val = v0 if lhs in aliases[d0] else v1
            rhs_val = v0 if rhs in aliases[d0] else v1
            if lhs_val == rhs_val:
                continue
            if word in ("多", "高", "大") and not (lhs_val > rhs_val):
                return False
            if word in ("少", "低", "小") and not (lhs_val < rhs_val):
                return False
    return True


def _normalize_md_dates(text: str, rows: list[dict[str, Any]]) -> str:
    """Map 'M月D日' mentions to 'YYYY-MM-DD' when a unique matching date exists in rows."""
    row_dates = sorted({str(r.get("date"))[:10] for r in rows if isinstance(r, dict) and r.get("date")})
    if not row_dates:
        return text

    def _repl(m: re.Match[str]) -> str:
        suffix = f"-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        hits = [d for d in row_dates if d.endswith(suffix)]
        return hits[0] if len(hits) == 1 else m.group(0)

    return re.sub(r"(?<!\d)(\d{1,2})月(\d{1,2})日", _repl, text)


def grounded_answer(
    text: str,
    draft: str,
    rows: list[dict[str, Any]],
    facts: dict[str, Any],
    slots: dict[str, Any],
    unit: str,
) -> bool:
    """Check a factual statement against a single verified output."""
    if not text or "<think>" in text:
        return False

    clean_rows = sanitize_value(rows[:100]) if isinstance(rows, list) else []
    clean_facts = sanitize_value(facts) if isinstance(facts, dict) else {}
    clean_slots = sanitize_value(slots) if isinstance(slots, dict) else {}
    curve = all(k in clean_facts for k in ("slot_from", "slot_to", "mean_kw"))
    if curve:
        if not _curve_claim(text, clean_facts):
            return False
        draft += " 15 分钟 " + " ".join(
            f"{v:+.2f}{'%' if k.endswith('_pct') else ' kW'}" for k, v in clean_facts.items()
            if k.endswith(("_kw", "_pct")) and isinstance(v, (float, int))
        )
    delta = clean_facts.get("delta_value")
    if isinstance(delta, (float, int)) and unit in {"kW", "kWh"}:
        draft += f" {delta:+.2f} {unit}"
    support = draft + json.dumps([clean_rows, clean_facts, clean_slots], ensure_ascii=False, default=str)

    # 1. No ungrounded Shanghai district or street names
    for name in (*SHANGHAI_DISTRICTS, *STATIC_STREET_TO_DISTRICT):
        if name in text and name not in support:
            return False

    if "全市" in text and "全市" not in draft and (clean_slots.get("street") or clean_slots.get("district")):
        return False

    if clean_facts.get("same_keys") is not True and not clean_facts.get("common_only") and re.search(
        r"(?:覆盖|集合|有效网格名单)(?:完全|已确认)?(?:一致|相同)", text
    ):
        return False

    # A caution against inferring demand is not another measured direction.
    directional_text = re.sub(
        r"(?:不能|无法|未)(?:据此)?(?:显示|表明|认定|断言|说明|证明|推断|判断)"
        r"(?:真实|用车|充电)?需求(?:是否)?(?:上升|下降|增长|下滑)(?![了约\s]*\d)",
        "", text,
    )
    if not curve:
        for pattern in ("上升|上涨|增加|增长|升高|提高|增幅", "下降|下跌|减少|降低|下滑|回落|降幅", "持平|不变"):
            if re.search(pattern, directional_text) and not re.search(pattern, draft):
                return False

    if re.search("最低|最少|最小", text) and not re.search("最低|最少|最小", draft):
        return False
    if (
        not curve
        and re.search(r"最高|最多|(?<!绝对差)最大(?!回落|上升|降幅|增幅|绝对差|偏差|差值)|第一|首位|榜首", text)
        and not re.search(r"最高|最多|最大|第一|首位|榜首", draft)
    ):
        return False

    # 4. Unit consistency & build allowed quantities/numbers
    clean = re.sub(r"6\s*关\s*AST", "AST", text).replace(",", "").replace("，", " ")
    allowed_units = set(re.findall(_UNIT_RE_PATTERN, draft + " " + (unit or "")))
    if any(isinstance(row, dict) and any(k.endswith("_kw") for k in row) for row in clean_rows):
        allowed_units.add("kW")
    if any(isinstance(row, dict) and any(k.endswith("_kwh") for k in row) for row in clean_rows):
        allowed_units.add("kWh")

    def _numbers(value: str) -> set[float]:
        return {float(n) for n in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", value.replace(",", ""))}

    def _quantities(value: str) -> set[tuple[float, str]]:
        return {
            (float(n), u)
            for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(" + _UNIT_RE_PATTERN + ")", value.replace(",", ""))
        }

    supported = _numbers(support)
    supported.update(round(n, 2) for n in list(supported))
    supported.update(_round_half_up(n, 2) for n in list(supported))

    allowed_q = _quantities(draft)
    extra_signed: set[str] = set()
    _collect_fact_quantities(clean_facts, allowed_q, supported, extra_signed)
    allowed_units.update(u for _, u in allowed_q)
    for row in clean_rows:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            fv = float(value)
            for suffix, label in (
                ("_kw", "kW"),
                ("_kwh", "kWh"),
                ("pile_count", "根"),
                ("veh_count", "辆"),
                ("_pct", "%"),
            ):
                if key.endswith(suffix):
                    allowed_q.add((fv, label))
                    if key in ("error_kw", "delta_kw", "delta_kwh") and fv > 0:
                        extra_signed.add(f"+{fv:g}")
                        extra_signed.add(f"+{_round_half_up(fv, 2):.2f}")
                        extra_signed.add(f"+{_round_half_up(fv, 2):g}")
            if key in ("load_ratio", "missing_rate", "missing_power_rate"):
                pct_val = fv * 100.0 if abs(fv) <= 1.0 else fv
                allowed_q.add((pct_val, "%"))
                supported.add(pct_val)
                supported.add(_round_half_up(pct_val, 2))
                allowed_units.add("%")

    # Add threshold value (both decimal and percentage form) if present in slots
    if clean_slots.get("threshold") is not None:
        try:
            th = float(clean_slots["threshold"])
            supported.add(th)
            supported.add(_round_half_up(th, 2))
            if 0 < abs(th) <= 1.0:
                th_pct = _round_half_up(th * 100.0, 2)
                supported.add(th_pct)
                allowed_q.add((th_pct, "%"))
                allowed_units.add("%")
        except (TypeError, ValueError):
            pass

    # Two-district comparison derived differences/multiples and direction check
    if not _check_two_district_comparison(clean, clean_rows, unit, allowed_q, supported):
        return False

    # Large power/energy rounding variants (strictly excluded for counts, %, single_value, and curves)
    has_single_value = len(clean_rows) == 1 and clean_facts.get("single_value") is not None
    if not curve and not has_single_value:
        _add_large_power_energy_variants(set(allowed_q), allowed_q, supported)

    # Fail-closed scaled unit verification (MW/兆瓦/万千瓦↔kW, MWh/万度↔kWh), excluded for curves
    if not curve and _SCALED_QTY_RE.search(clean):
        scaled_ok, s_nums, s_q, s_units = _verify_scaled_quantities(clean, allowed_units, allowed_q)
        if not scaled_ok:
            return False
        supported.update(s_nums)
        allowed_q.update(s_q)
        allowed_units.update(s_units)

    if not set(re.findall(_UNIT_RE_PATTERN, clean)) <= allowed_units:
        return False

    # 5. Every numeric token in polished answer must exist in supported numbers
    claimed = _numbers(clean)
    if not claimed <= supported:
        return False

    # 6. Exact date, clock time, grid_id, and signed delta preservation
    support_flat = support.replace(",", "")
    for pattern in (r"\d{4}-\d{2}-\d{2}", r"\d{1,2}:\d{2}", r"\d+_\d+"):
        if not set(re.findall(pattern, clean)) <= set(re.findall(pattern, support_flat)):
            return False
    signed_claimed = _extract_signed_tokens(clean)
    if signed_claimed:
        signed_supported = _extract_signed_tokens(support_flat) | extra_signed
        if not signed_claimed <= signed_supported:
            return False

    # 7. Exact (number, unit) pairing preservation
    allowed_q_expanded = allowed_q | {(round(n, 2), u) for n, u in allowed_q} | {(_round_half_up(n, 2), u) for n, u in allowed_q}
    if not _quantities(clean) <= allowed_q_expanded:
        return False

    # 8. Single-value preservation & forecast actual_kw/predicted_kw role binding
    if has_single_value:
        try:
            expected_val = float(clean_facts["single_value"]) * (100 if unit in ("%", "ratio") else 1)
        except (TypeError, ValueError):
            return False
        if claimed:
            direct_hit = any(math.isclose(n, expected_val, abs_tol=0.0051) for n in claimed)
            scaled_hit = False
            if not direct_hit and not curve and unit in ("kW", "kWh"):
                for m in _SCALED_QTY_RE.finditer(clean):
                    bu, fac = _SCALED_UNIT_SPEC[m.group(2)]
                    if bu == unit:
                        decimals = len(m.group(1).partition(".")[2]) if "." in m.group(1) else 0
                        tol = (0.505 * (10.0 ** (-decimals)) * fac) + 0.0051
                        if abs(float(m.group(1)) * fac - expected_val) <= tol:
                            scaled_hit = True
                            break
            if not (direct_hit or scaled_hit):
                return False

    # Forecast single-row role binding: prevent swapping predicted_kw and actual_kw
    if len(clean_rows) == 1 and isinstance(clean_rows[0], dict):
        r0 = clean_rows[0]
        roles = clean
        # Validate derived quantities against their own column before matching
        # simple prediction/observation roles, including the sign of the error.
        for key, label in (("error_kw", r"预测(?:值|负荷)?(?:减去?|[−-])实测(?:值|负荷)?"),
                           ("forecast_total_kw", r"全量预测(?:负荷|总量)?")):
            if isinstance(r0.get(key), (int, float)):
                pattern = label + r"[为是约\s：:]*([+−-]?\d+(?:\.\d+)?)\s*kW(?!h)"
                for match in re.finditer(pattern, roles):
                    if abs(float(match[1].replace("−","-")) - float(r0[key])) > 0.0051:
                        return False
                roles = re.sub(pattern, "", roles)
        for fkey, flabel in (
            ("predicted_kw", r"预测(?:负荷|功率|值)?"),
            ("actual_kw", r"实测(?:负荷|功率|值)?|实际(?:负荷|功率|值)?"),
        ):
            if isinstance(r0.get(fkey), (int, float)) and not isinstance(r0.get(fkey), bool):
                exp_v = float(r0[fkey])
                for m in re.finditer(r"(?:" + flabel + r")[^\d。，；]{0,8}(\d+(?:\.\d+)?)\s*(kW(?!h)|MW|兆瓦|万千瓦)", roles):
                    fac = _SCALED_UNIT_SPEC.get(m.group(2), ("kW", 1.0))[1]
                    decimals = len(m.group(1).partition(".")[2]) if "." in m.group(1) else 0
                    tol = (0.505 * (10.0 ** (-decimals)) * fac) + 0.0051 if fac > 1.0 else 0.0051
                    if abs(float(m.group(1)) * fac - exp_v) > tol:
                        return False

    # A number appearing elsewhere in the same output is not evidence for a different role.
    for field, label in (("current_value", r"当前|本期|本次|这次|目标日|最新(?:窗口)?"),
                         ("baseline_value", r"基准|基线|同期均值|历史均值|平均值|均值")):
        if clean_facts.get(field) is None:
            continue
        for match in re.finditer(r"(?:" + label + r")[^\d。，；]{0,10}(\d+(?:\.\d+)?)\s*(kWh|kW|%)", clean):
            if match[2] == "%" and unit not in ("%", "ratio"):
                continue
            expected = float(clean_facts[field]) * (100 if unit == "ratio" else 1)
            if not math.isclose(float(match[1]), expected, abs_tol=0.0051):
                return False
    if not curve and clean_facts.get("change_pct") is not None:
        expected = clean_facts["change_pct"]
        for word, pct in re.findall(r"(" + _UP + "|" + _DOWN + r")(?:了|约)?\s*(\d+(?:\.\d+)?)%", clean):
            if not _same_value(float(pct), abs(expected)) or (expected < 0) != bool(re.fullmatch(_DOWN, word)):
                return False

    # 9. Prevent swapping group identifiers with another row's numbers
    clean_no_range = _DATE_RANGE_HDR_RE.sub(" ", clean)
    clean_norm_dates = _normalize_md_dates(clean_no_range, clean_rows)
    has_slot_dimension = any(
        isinstance(r, dict) and (r.get("slot") is not None or r.get("target_slot") is not None)
        for r in clean_rows
    )
    for key in ("build_year", "district", "street", "grid_id", "date"):
        if key == "date" and has_slot_dimension:
            continue
        if len({r.get(key) for r in clean_rows if isinstance(r, dict)}) < 2:
            continue
        subject_text = clean_norm_dates if key == "date" else clean
        # Expand short district aliases (e.g. 浦东 -> 浦东新区) for clean subject splitting
        if key == "district":
            for short, full in _DISTRICT_SHORT_TO_FULL.items():
                if any(isinstance(r, dict) and r.get("district") == full for r in clean_rows):
                    subject_text = re.sub(re.escape(short) + r"(?!新区|区)", full, subject_text)
        for row in clean_rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get(key, ""))
            if not name or name not in subject_text:
                continue
            before_name, fragment = subject_text.split(name, 1)
            if before_name.rstrip().endswith(("（", "(")) and fragment.lstrip().startswith(("）", ")")):
                continue
            for other in clean_rows:
                if isinstance(other, dict) and other.get(key) != row.get(key) and other.get(key):
                    fragment = fragment.split(str(other[key]), 1)[0]
            values = [float(v) for k, v in row.items() if k != key and isinstance(v, (int, float)) and not isinstance(v, bool)]
            # Include scaled/percentage equivalents for this row's own values
            row_values = set(values)
            for v in values:
                row_values.add(_round_half_up(v, 2))
                if abs(v) <= 1.0:
                    row_values.add(_round_half_up(v * 100.0, 2))
                if abs(v) >= 100.0:
                    row_values.add(_round_half_up(v, 1))
                if abs(v) >= 1000.0:
                    row_values.add(_round_half_up(v, 0))
            if key == "date" and "current_value" in clean_facts:
                continue
            if key == "district" and row.get("street"):
                continue
            frag_q = _quantities(fragment)
            if not frag_q:
                continue
            for n, u in frag_q:
                if u in _SCALED_UNIT_SPEC:
                    _, fac = _SCALED_UNIT_SPEC[u]
                    if not any(abs(n * fac - v) <= 0.505 * fac + 0.0051 for v in values):
                        return False
                elif values and not any(math.isclose(n, v, abs_tol=.0051) for v in row_values):
                    return False

    return True


# ---------------------------------------------------------------------------
# Superlative & multi-rank entity/value verifier (from develop-b@6fd453f,
# with 4 anti-false-rejection patches for date-range headers, curve claims,
# subset extrema, and ratio percentages).
# ---------------------------------------------------------------------------
_SUPERLATIVE_RE = re.compile(
    r"排名第\s*[一二三四五六七八九十\d]+|第\s*[一二三四五六七八九十\d]+\s*名"
    r"|最高|最多|(?<!绝对差)最大(?!回落|上升|降幅|增幅|绝对差|偏差|差值)"
    r"|最低|最少|最小|第一名|第一|首位|榜首"
)
_CLAUSE_BREAKS = "，,。；;！？!?\n"
_ENTITY_KEYS = (
    "street", "district", "grid_id", "date", "slot", "target_slot",
    "build_year", "operator", "model_name",
)
_NON_MEASURE_KEYS = {
    "slot", "target_slot", "build_year", "rank", "row_num", "step", "days",
    "horizon", "year", "month", "day", "attempt", "batch_id",
}
_MAX_TERMS = {"最高", "最多", "最大", "第一", "第一名", "首位", "榜首"}
_MIN_TERMS = {"最低", "最少", "最小"}


def _row_numbers(row: dict[str, Any], *, include_pct_scale: bool = False) -> list[float]:
    values: list[float] = []
    for key, value in row.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            fv = float(value)
            values.append(fv)
            if include_pct_scale or key in ("load_ratio", "missing_rate", "missing_power_rate"):
                if abs(fv) <= 1.0:
                    values.append(fv * 100.0)
    return values


def _entity_key(rows: list[dict[str, Any]]) -> str | None:
    for key in ("street", "district", "grid_id"):
        if all(isinstance(r, dict) and r.get(key) not in (None, "") for r in rows):
            return key
    if rows and all(
        isinstance(r, dict) and r.get("date") not in (None, "")
        and (r.get("slot") is not None or r.get("target_slot") is not None)
        for r in rows
    ):
        return "date_slot"
    for key in _ENTITY_KEYS:
        if all(isinstance(r, dict) and r.get(key) not in (None, "") for r in rows):
            return key
    return None


def _row_aliases(row: dict[str, Any], key: str | None) -> list[str]:
    if key is None:
        return []
    if key == "date_slot":
        date_val = row.get("date")
        slot_raw = row.get("slot") if row.get("slot") is not None else row.get("target_slot")
        if date_val in (None, "") or slot_raw is None:
            return []
        try:
            slot = int(slot_raw)
        except (TypeError, ValueError):
            return [f"{date_val} {slot_raw}"]
        time_txt = slot_to_time_label(slot)
        return [
            f"{date_val} {time_txt}",
            f"{date_val} {time_txt}（第{slot}段）",
            f"{date_val} {time_txt}（第 {slot} 段）",
            f"{date_val} {time_txt}（第{slot}时段）",
            f"{date_val} {time_txt}（第 {slot} 时段）",
            f"{date_val} 第{slot}段", f"{date_val} 第 {slot} 段",
            f"{date_val} slot {slot}", f"{date_val} slot{slot}",
        ]
    if row.get(key) in (None, ""):
        return []
    raw = row[key]
    if key in ("slot", "target_slot"):
        try:
            slot = int(raw)
        except (TypeError, ValueError):
            return [str(raw)]
        return [
            slot_to_time_label(slot), f"第{slot}段", f"第 {slot} 段",
            f"第{slot}个时段", f"第 {slot} 个时段", f"slot {slot}", f"slot{slot}",
        ]
    if key == "street" and row.get("district"):
        return [str(raw), f"{row['district']}{raw}"]
    if key == "date":
        d = str(raw)[:10]
        parts = d.split("-")
        aliases = [d]
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            aliases.append(f"{int(parts[1])}月{int(parts[2])}日")
        return aliases
    return [str(raw)]


def _piece_names(piece: str, rows: list[dict[str, Any]], key: str | None) -> list[int]:
    # Patch 1: strip date-range headers before matching date row names so "2026-09-01 至 2026-09-07"
    # never introduces the non-extreme end date into a max/min clause.
    haystack = _DATE_RANGE_HDR_RE.sub(" ", piece) if key == "date" else piece
    found: list[int] = []
    for idx, row in enumerate(rows):
        if any(alias and alias in haystack for alias in _row_aliases(row, key)):
            found.append(idx)
    return found


def _is_clause_break(text: str, pos: int) -> bool:
    ch = text[pos]
    if ch not in _CLAUSE_BREAKS:
        return False
    # Never split inside thousand-separated numbers like 20,832,904
    if ch == "," and 0 < pos < len(text) - 1 and text[pos - 1].isdigit() and text[pos + 1].isdigit():
        return False
    return True


def _claim_clause(
    piece: str, start: int, end: int, rows: list[dict[str, Any]], key: str | None
) -> str:
    left = 0
    for pos in range(start - 1, -1, -1):
        if _is_clause_break(piece, pos):
            left = pos + 1
            break
    right = len(piece)
    for pos in range(end, len(piece)):
        if _is_clause_break(piece, pos):
            right = pos
            break
    while right < len(piece) and piece[right] in ",，":
        seg_start = right + 1
        seg_end = seg_start
        while seg_end < len(piece) and not _is_clause_break(piece, seg_end):
            seg_end += 1
        seg = piece[seg_start:seg_end]
        if (
            seg.strip()
            and re.search(r"\d", seg)
            and not _piece_names(seg, rows, key)
            and not _SUPERLATIVE_RE.search(seg)
        ):
            right = seg_end
        else:
            break
    return piece[left:right]


def _claim_numbers(text: str) -> list[tuple[float, float]]:
    """Return list of `(number_value, scale_factor)` extracted from a superlative clause."""
    t = _DATE_RANGE_HDR_RE.sub(" ", text)
    t = re.sub(r"\d{4}-\d{1,2}-\d{1,2}", " ", t)
    t = re.sub(r"(?<!\d)\d{1,2}月\d{1,2}日", " ", t)
    t = re.sub(r"\d{1,2}:\d{2}", " ", t)
    t = re.sub(r"第\s*(?:\d+|[一二三四五六七八九十]+)\s*(?:段|个时段|名|位)", " ", t)
    t = re.sub(r"\d{4}\s*年", " ", t)
    t = re.sub(
        r"(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?\s*(?:个(?!时段)|项|条|区|家|座|天|日|小时|分钟)",
        " ", t,
    )
    results: list[tuple[float, float]] = []
    # Capture scaled quantities with their scale factor first, then strip them
    def _capture_scaled(m: re.Match[str]) -> str:
        _, fac = _SCALED_UNIT_SPEC[m.group(2)]
        results.append((float(m.group(1).replace(",", "")), fac))
        return " "
    t_clean = re.sub(
        r"(?<![\d.])(\d+(?:,\d{3})*(?:\.\d+)?)\s*(万千瓦时|万千瓦|万kWh|万kW|万度|MWh|MW|兆瓦时|兆瓦|千瓦时|千瓦|度电|度)(?![A-Za-z])",
        _capture_scaled, t,
    )
    for raw in re.findall(r"(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?", t_clean):
        results.append((float(raw.replace(",", "")), 1.0))
    return results


def _measure_key(
    rows: list[dict[str, Any]], out: dict[str, Any], facts: dict[str, Any]
) -> str | None:
    present = set(rows[0].keys())
    fact_metric = facts.get("primary_metric")
    if isinstance(fact_metric, str) and fact_metric in present:
        return fact_metric
    y_key = ((out.get("chart_spec") or {}).get("encoding") or {}).get("y")
    if isinstance(y_key, str) and y_key in present:
        return y_key
    for col in (out.get("table") or {}).get("columns") or []:
        key = col.get("key")
        if col.get("role") == "measure" and key in present:
            return key
    for key, value in rows[0].items():
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and key not in _NON_MEASURE_KEYS):
            return key
    return None


def _fact_item_aliases(item: Any) -> list[str]:
    if isinstance(item, dict):
        return [
            str(item.get(k)) for k in ("name", "label", "item", "district", "street", "grid_id", "slot", "date")
            if item.get(k) not in (None, "")
        ]
    if item in (None, ""):
        return []
    return [str(item)]


def _fact_value(item: Any) -> float | None:
    if isinstance(item, dict):
        for key in ("value", "metric_value", "count", "amount"):
            val = item.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                return float(val)
    if isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item)):
        return float(item)
    return None


def _parse_rank(term: str) -> int | None:
    compact = re.sub(r"\s+", "", term)
    if compact.startswith("排名第"):
        raw = compact.removeprefix("排名第")
    elif compact.startswith("第") and compact.endswith("名"):
        raw = compact.removeprefix("第").removesuffix("名")
    else:
        return None
    if raw.isdigit():
        return int(raw)
    digits = "零一二三四五六七八九十"
    if raw in digits:
        return digits.index(raw)
    if len(raw) == 2 and raw[0] == "十" and raw[1] in digits:
        return 10 + digits.index(raw[1])
    return None


def _expected_extreme(
    term: str,
    rows: list[dict[str, Any]],
    facts: dict[str, Any],
    spec: dict[str, Any],
    measure_key: str | None,
    entity_key: str | None,
    *,
    pct_scale: bool = False,
) -> tuple[list[int], set[str], set[float], bool]:
    """Return expected row indices, extra expected names, values, and whether term is max-like."""
    rank = _parse_rank(term)
    if rank is not None:
        if not 1 <= rank <= len(rows):
            return [], set(), set(), True
        row = rows[rank - 1]
        return [rank - 1], set(_row_aliases(row, entity_key)), set(_row_numbers(row, include_pct_scale=pct_scale)), True
    is_max = term in _MAX_TERMS
    if not is_max and term not in _MIN_TERMS:
        return [], set(), set(), True
    if spec.get("intent") == "ranking" and rows:
        descending = spec.get("direction") != "ASC"
        idx = (0 if descending else len(rows) - 1) if is_max else (len(rows) - 1 if descending else 0)
        row = rows[idx]
        return [idx], set(_row_aliases(row, entity_key)), set(_row_numbers(row, include_pct_scale=pct_scale)), is_max

    item_key = "max_item" if is_max else "min_item"
    value_key = "max_value" if is_max else "min_value"
    date_key = "max_date" if is_max else "min_date"
    slot_key = "peak_slot" if is_max else "min_slot"
    fact_aliases = set(_fact_item_aliases(facts.get(item_key)))
    if facts.get(date_key):
        fact_aliases.update(_row_aliases({"date": facts[date_key]}, "date"))
    if facts.get("extreme_date"):
        ext_dir = str(facts.get("direction") or "")
        if (is_max and "最低" not in ext_dir) or (not is_max and "最低" in ext_dir):
            fact_aliases.update(_row_aliases({"date": facts["extreme_date"]}, "date"))
    fact_values: set[float] = set()
    fv = _fact_value(facts.get(value_key)) if facts.get(value_key) is not None else None
    if fv is None:
        fv = _fact_value(facts.get(item_key))
    if fv is None and facts.get("extreme_value") is not None:
        ext_dir = str(facts.get("direction") or "")
        if (is_max and "最低" not in ext_dir) or (not is_max and "最低" in ext_dir):
            fv = _fact_value(facts.get("extreme_value"))
    if fv is not None:
        fact_values.add(fv)
        if pct_scale and abs(fv) <= 1.0:
            fact_values.add(fv * 100.0)
    for sk in (slot_key, "trough_slot" if not is_max else "extreme_slot"):
        if facts.get(sk) is not None:
            try:
                s_int = int(facts[sk])
                fact_aliases.update(_row_aliases({"slot": s_int}, "slot"))
            except (TypeError, ValueError):
                pass
    if is_max and facts.get("peak_value") is not None:
        pv = _fact_value(facts.get("peak_value"))
        if pv is not None:
            fact_values.add(pv)
    if facts.get("single_value") is not None:
        sv = _fact_value(facts.get("single_value"))
        if sv is not None:
            fact_values.add(sv)
            if pct_scale and abs(sv) <= 1.0:
                fact_values.add(sv * 100.0)

    indices: list[int] = []
    if fact_aliases and entity_key:
        for idx, row in enumerate(rows):
            if set(_row_aliases(row, entity_key)) & fact_aliases:
                indices.append(idx)
    if not indices and measure_key and rows:
        vals: list[tuple[int, float]] = []
        for idx, row in enumerate(rows):
            val = row.get(measure_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                vals.append((idx, float(val)))
        if vals:
            extreme = max(v for _, v in vals) if is_max else min(v for _, v in vals)
            indices = [idx for idx, val in vals if math.isclose(val, extreme, rel_tol=1e-9, abs_tol=0.0051)]
    if not indices:
        return [], fact_aliases, fact_values, is_max
    values = {v for idx in indices for v in _row_numbers(rows[idx], include_pct_scale=pct_scale)}
    names: set[str] = set(fact_aliases)
    for idx in indices:
        names.update(_row_aliases(rows[idx], entity_key))
    values.update(fact_values)
    return indices, names, values, is_max


def _superlative_ok(
    piece: str,
    rows: list[dict[str, Any]],
    facts: dict[str, Any],
    spec: dict[str, Any],
    out: dict[str, Any],
    draft: str = "",
) -> tuple[bool, list[str]]:
    """Validate every 最高/最低/第一/排名第N claim against the verified table/facts."""
    if not _SUPERLATIVE_RE.search(piece):
        return True, []
    # Patch 2: curve cards are governed exclusively by _curve_claim
    if all(k in facts for k in ("slot_from", "slot_to", "mean_kw")):
        return True, []
    if not rows:
        return False, []
    entity_key = _entity_key(rows)
    measure_key = _measure_key(rows, out, facts)
    unit = (out.get("chart_spec") or {}).get("unit") or facts.get("unit") or out.get("unit") or ""
    pct_scale = unit in ("ratio", "%") or measure_key in ("load_ratio", "missing_rate", "missing_power_rate")
    matched: list[str] = []
    for match in _SUPERLATIVE_RE.finditer(piece):
        term = match.group(0)
        expected_indices, expected_names, expected_values, is_max = _expected_extreme(
            term, rows, facts, spec, measure_key, entity_key, pct_scale=pct_scale,
        )
        rank = _parse_rank(term)
        if rank is not None and not 1 <= rank <= len(rows):
            return False, matched
        if not expected_indices and not expected_values and not expected_names:
            if term in _MAX_TERMS or term in _MIN_TERMS:
                return False, matched
        clause = _claim_clause(piece, match.start(), match.end(), rows, entity_key)
        if re.search(r"全市|全城|全国|全上海", clause) and not re.search(r"全市|全城|全国|全上海", draft):
            return False, matched
        # Patch 3: ranking opposite-end extrema must stay scoped to subset ("其中/榜内/这些")
        if spec.get("intent") == "ranking" and rank is None:
            descending = spec.get("direction") != "ASC"
            opposite_end = (descending and not is_max) or (not descending and is_max)
            if opposite_end and not re.search(r"最低|最少|最小" if not is_max else r"最高|最多|最大", draft):
                before = piece[:match.start()]
                if not re.search(r"其中|榜内|这些|这[一二三四五六七八九十0-9]+个", before):
                    return False, matched
                if re.search(r"全市|全上海", before.split("；")[-1].split("其中")[-1]):
                    return False, matched
        name_indices = _piece_names(clause, rows, entity_key)
        if name_indices:
            if expected_indices:
                if any(idx not in expected_indices for idx in name_indices):
                    return False, matched
            elif expected_names:
                if not any(
                    set(_row_aliases(rows[idx], entity_key)) & expected_names
                    for idx in name_indices
                ):
                    return False, matched
            else:
                return False, matched
        numbers = _claim_numbers(clause)
        if (spec.get("intent") == "ranking" and entity_key in ("district", "street", "grid_id")
                and not name_indices and not numbers and clause not in draft):
            return False, matched
        if numbers and expected_values:
            expanded_vals = set(expected_values)
            for v in list(expected_values):
                expanded_vals.add(_round_half_up(v, 2))
                if unit in ("kW", "kWh"):
                    if abs(v) >= 100.0:
                        expanded_vals.add(_round_half_up(v, 1))
                    if abs(v) >= 1000.0:
                        expanded_vals.add(_round_half_up(v, 0))
            for number, fac in numbers:
                if fac > 1.0:
                    tol = 0.505 * fac + 0.0051
                    if not any(abs(number * fac - value) <= tol for value in expected_values):
                        return False, matched
                elif not any(math.isclose(number, value, rel_tol=1e-6, abs_tol=0.0051) for value in expanded_vals):
                    return False, matched
        elif numbers and not expected_values and not name_indices:
            return False, matched
        if term in _MAX_TERMS or term in _MIN_TERMS:
            matched.append(term)
        elif rank == 1:
            matched.append("第一")
    return True, matched


_TIME_SPAN_RE = re.compile(r"(?:前|过去|近|未来|最近)\s*\d+\s*(?:天|日|个?时段|小时|分钟)")
_CLAIM_PRIMARY = re.compile(
    r"\d[\d,.]*\s*(?:" + _UNIT_RE_PATTERN + r"|个网格)|实测(?:为|值|显示)|查到|数据显示"
    r"|排名第\s*[一二三四五六七八九十\d]+|第\s*[一二三四五六七八九十\d]+\s*名|最高的是|最低的是"
    r"|(?:本期|本次|本项目|实测|数据显示|样例数据|较同期|相比同期)[^，。！？]{0,15}(?:上升|下降|持平)",
    re.I,
)
_CLAIM_SECONDARY = re.compile(r"(?:实测|实际|本项目|本次查询|样例中|当前负荷|充电量为)[^，。！？]{0,15}\d+", re.I)
# Public regex kept for callers (e.g. turn.py) checking whether text contains an empirical claim.
_CLAIM = _CLAIM_PRIMARY
_HYPOTHESIS = re.compile(r"假设|假如|如果|举例|例如|比如|示例|仅作说明|打个比方|假定|设想|比如说|若")
_CURVE_CLAIM = re.compile(r"\d+\s*条(?:网格(?:记录)?|记录)缺测|缺测\s*\d+\s*条|(?:最大回落|最大上升|绝对差最大)[^\n。]{0,12}\d{1,2}:\d{2}")


def has_empirical_claim(sentence: str) -> bool:
    if _CLAIM_PRIMARY.search(sentence) or _CURVE_CLAIM.search(sentence):
        return True
    # Strip pure time-span phrases like "前5天" so honest refusals ("实测负荷与前5天同期暂无法获取")
    # are not mistaken for fabricated numeric readings.
    stripped = _TIME_SPAN_RE.sub("", sentence)
    return bool(_CLAIM_SECONDARY.search(stripped))


def _split_reply_segments(text: str) -> list[tuple[str, str]]:
    """Depth-aware sentence splitting preserving parentheses, quotes, and newline/paragraph breaks."""
    openers = {"(": ")", "（": "）", "[": "]", "【": "】", "「": "」", "『": "』", "“": "”"}
    closers = set(openers.values())
    segments: list[tuple[str, str]] = []
    i, n = 0, len(text)
    buf: list[str] = []
    depth = 0

    def flush(sep: str = "") -> None:
        nonlocal buf
        sent = "".join(buf)
        buf = []
        if sent or sep:
            # Handle subset anchor exception: split on depth-0 '；' unless subset anchor spans both halves
            segments.append((sent, sep))

    while i < n:
        ch = text[i]
        if ch == "\n":
            j = i
            while j < n and text[j] == "\n":
                j += 1
            flush(text[i:j])
            depth = 0
            i = j
            continue
        if ch in openers:
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch in closers:
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        if depth == 0 and ch in "。！？":
            flush("")
        i += 1
    if buf:
        flush("")

    # Second pass: split depth-0 semicolons unless governed by subset anchor
    final_segments: list[tuple[str, str]] = []
    for sent, sep in segments:
        if not sent or "；" not in sent or re.search(r"(?:其中|榜内|这些)[^；]*；[^；]*(?:最高|最低)", sent):
            final_segments.append((sent, sep))
            continue
        sub_buf: list[str] = []
        sub_depth = 0
        parts: list[str] = []
        for ch in sent:
            if ch in openers:
                sub_depth += 1
            elif ch in closers:
                sub_depth = max(0, sub_depth - 1)
            sub_buf.append(ch)
            if sub_depth == 0 and ch == "；":
                parts.append("".join(sub_buf))
                sub_buf = []
        if sub_buf:
            parts.append("".join(sub_buf))
        for idx, p in enumerate(parts):
            final_segments.append((p, sep if idx == len(parts) - 1 else ""))
    return final_segments


def _extract_list_prefix(sentence: str) -> tuple[int | None, str]:
    m = _LIST_PREFIX_RE.match(sentence)
    if not m:
        return None, sentence
    body = sentence[m.end():]
    if m.group(2):
        return int(m.group(2)), body
    if m.group(3):
        return _CIRCLED_DIGITS.index(m.group(3)) + 1, body
    return None, sentence


def _scope_mentions(scope: dict[str, Any]) -> list[str]:
    return [str(scope[k]) for k in ("grid_id", "street", "district") if scope.get(k)]


def _compatible_claims(a, b, sentence, piece_a="", piece_b=""):
    if a is b:
        return True
    def context(o):
        ev = (o.get("evidence") or [{}])[0]
        scope = o.get("scope") or ev.get("scope") or {}
        window = o.get("window") or ev.get("window") or {}
        day = window.get("date") or (o.get("facts") or {}).get("date")
        modes = {s.get("mode") for s in o.get("sources") or []}
        return scope, day, window.get("slot_window"), modes
    scope, day, bounds, modes = context(a)
    other, date, other_bounds, other_modes = context(b)
    if not day or day != date or modes != other_modes:
        return False
    if scope != other:
        a_names, b_names = _scope_mentions(scope), _scope_mentions(other)
        if not (a_names and b_names and piece_a and piece_b):
            return False
        if not (any(n in piece_a for n in a_names) and any(n in piece_b for n in b_names)):
            return False
        return bounds == other_bounds
    if bounds == other_bounds:
        return True
    times = re.findall(_CLOCK, sentence)
    return bool(times and bounds and other_bounds and all(
        max(bounds[0], other_bounds[0]) <= 1 + int(t.split(":")[0])*4 + int(t[-2:]) // 15 <= min(bounds[1], other_bounds[1])
        for t in times
    ))


def _output_ids(out: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for key in ("result_id", "output_id"):
        if out.get(key):
            ids.add(str(out[key]))
    for eid in out.get("evidence_ids") or []:
        ids.add(str(eid))
    return ids


def checked_reply_detail(
    text: str, outputs: list[dict[str, Any]], refs: list[str], *, user_messages: list[str] | None = None,
) -> tuple[str, bool, set[str]]:
    """Verify empirical statements against outputs; return `(verified_text, rejected, matched_ref_ids)`."""
    usable = [o for o in outputs if o.get("status", "ok") in ("ok", "partial") and (
        not refs or o.get("result_id") in refs or o.get("output_id") in refs
        or set(refs).intersection(o.get("evidence_ids") or []))]
    scope_tokens = sorted(
        {
            name
            for o in usable
            for name in _scope_mentions(o.get("scope") or ((o.get("evidence") or [{}])[0].get("scope") or {}))
            if name
        },
        key=len,
        reverse=True,
    )
    split_terms = ["固定", "共同网格", "全样本", "各日", "每日", "充电车辆数", "网侧缺测率"]
    if len(scope_tokens) >= 2:
        split_terms.extend(re.escape(tok) for tok in scope_tokens)
    piece_split_re = re.compile(
        r"，(?=(?:但|而|换成|改用|再按|按|其中|相比之下|对比之下)?(?:" + "|".join(split_terms) + "))"
    )
    kept_parts: list[tuple[str, str]] = []
    rejected = False
    matched_refs: set[str] = set()
    expected_outline_idx = 1
    # A row for every time slot does not imply a reading from every grid.
    incomplete_curve = any((o.get("facts") or {}).get("complete_coverage") is False for o in usable)

    # A time-window statistic supports conclusions only about its measured
    # indicator. Keep explicit caveats and hypotheses, not cross-metric claims.
    summary_only = usable and all(
        any((e.get("coverage") or {}).get("observed_windows") for e in o.get("evidence") or [])
        for o in usable
    )
    measured_metrics = {(o.get("facts") or {}).get("primary_metric") for o in usable}
    for sentence, sep in _split_reply_segments(text):
        if not sentence.strip():
            if sep and kept_parts:
                prev_s, prev_sep = kept_parts[-1]
                kept_parts[-1] = (prev_s, prev_sep + sep)
            continue
        if incomplete_curve and re.search(r"(?:无|没有|不存在)缺测|(?:数据|覆盖)(?:齐全|完整)", sentence):
            rejected = True
            continue
        if "<think>" in sentence or "</think>" in sentence:
            rejected = True
            continue
        list_idx, stripped_body = _extract_list_prefix(sentence)
        claim = (
            has_empirical_claim(sentence)
            or (usable and bool(re.search(r"依次为|排名依次|名列第", sentence)))
        )
        if not claim and usable and _SUPERLATIVE_RE.search(sentence):
            has_entity = False
            for out in usable:
                rows = (out.get("table") or {}).get("rows") or out.get("rows") or []
                ek = _entity_key(rows) if rows else None
                if rows and ek and _piece_names(sentence, rows, ek):
                    has_entity = True
                    break
            # Validate names against the whole dictionary, including entities absent
            # from the returned ranking. An unknown top label cannot prove itself.
            claim = bool(has_entity or re.search(r"\d", stripped_body)
                         or any(name in sentence for name in (*_DISTRICT_SHORT_TO_FULL, *STATIC_STREET_TO_DISTRICT))
                         or any((o.get("facts") or {}).get("intent") == "ranking" for o in usable))
        measured = re.search(r"查到|实测|数据显示|本项目实际|实际(?:下降|增长|上升|为)", sentence)
        # A caveat in a later clause cannot qualify a claim already made.
        if summary_only and any(
            set(mentioned_metrics(clause)) - measured_metrics
            and (measured or not (_HYPOTHESIS.search(clause) or re.search(
                r"可能|推测|无法|不能|不足以|还需|需要|需补|未查|未涉及|建议|可以|是否", clause)))
            for clause in re.split(r"[，,；;]", sentence)
        ):
            rejected = True
            continue
        if not claim or (_HYPOTHESIS.search(sentence) and not measured):
            if list_idx is not None:
                expected_outline_idx = list_idx + 1 if list_idx == expected_outline_idx else 1
            kept_parts.append((sentence, sep))
            continue
        if user_messages and not measured and re.search("可能|或许|推测|原因", sentence):
            changes = re.findall(r"(?:下降|上升|增长|减少)\d+(?:\.\d+)?%", re.sub(r"\s|了", "", sentence))
            if changes and any(_HYPOTHESIS.search(q) and all(v in re.sub(r"\s|了", "", q) for v in changes)
                               for q in user_messages) and len(re.findall(_UNIT_RE_PATTERN, sentence)) == len(changes):
                kept_parts.append(("按你提出的假设，" + sentence, sep))
                continue

        pieces = piece_split_re.split(sentence)

        def matches(piece: str, out: dict[str, Any], is_first_piece: bool) -> bool:
            draft = out.get("answer") or ""
            rows = (out.get("table") or {}).get("rows") or out.get("rows") or []
            facts = out.get("facts") or {}
            scope = ((out.get("evidence") or [{}])[0].get("scope") or out.get("scope") or {})
            if facts.get("curve") and facts.get("row_count") == 96 and facts.get("min_slot"):
                facts = {**facts, "date": (out.get("window") or {}).get("date"),
                         "slot_from": 1, "slot_to": 96, "mean_kw": facts.get("avg_value"),
                         "peak_kw": facts.get("peak_value"), "trough_slot": facts["min_slot"],
                         "trough_kw": facts.get("min_value")}
                draft += f" 最低值 {slot_to_time_label(facts['min_slot'])}。"
            if facts.get("common_only") is False and "共同网格" in piece:
                return False
            count = re.search(r"(\d+)\s*个共同网格", piece)
            if count and int(count[1]) != facts.get("common_count"):
                return False
            if (facts.get("common_only") and facts.get("unit") == "kW" and facts.get("observed_change_pct") is not None
                    and re.search(r"各日|每日|每天|全样本|原口径", piece) and "共同" not in piece):
                facts = {k.removeprefix("observed_"): v for k, v in facts.items() if k.startswith("observed_")}
                rows = []
                draft = (f"{facts['current_value']} kW，比基线 {facts['baseline_value']} kW "
                         f"{facts['direction']} {abs(facts['change_pct'])}%。")
            unit = (out.get("chart_spec") or {}).get("unit") or facts.get("unit") or out.get("unit") or ""
            spec = out.get("query_spec") or (out.get("semantic") or {}).get("query_spec") or {}

            # Strip & verify leading list numbering (1./2./1）/①)
            work_piece = piece
            if is_first_piece and list_idx is not None:
                _, work_piece = _extract_list_prefix(piece)
                if spec.get("intent") == "ranking" and rows:
                    if not (1 <= list_idx <= len(rows)):
                        return False
                    ek = _entity_key(rows)
                    aliases = _row_aliases(rows[list_idx - 1], ek)
                    if aliases and not any(a in work_piece for a in aliases):
                        return False
                elif not (list_idx == expected_outline_idx or 1 <= list_idx <= max(len(rows), 1)):
                    return False

            if spec.get("intent") == "ranking" and rows:
                names = [str(r.get("street") or r.get("district") or r.get("grid_id") or "") for r in rows]
                if all(names):
                    positions = [work_piece.index(n) for n in names if n in work_piece]
                    if "依次" in work_piece and positions != sorted(positions):
                        return False
                    ascending = spec.get("direction") == "ASC"
                    for term, expected in (("最低", names[0 if ascending else -1]),
                                           ("最高", names[-1 if ascending else 0])):
                        for match in re.finditer(term, work_piece):
                            before = work_piece[:match.start()]
                            named = [n for n in names if n in before]
                            if named and max(named, key=before.rindex) != expected:
                                return False
                            if named and re.search(r"其中|榜内|这些|这[一二三四五六七八九十0-9]+个", before):
                                if re.search(r"全市|全上海", before.split("；")[-1].split("其中")[-1]):
                                    return False
                                draft += f" 其中{expected}{term}。"

            # Superlative & multi-rank entity/value gate (develop-b + 4 fusion patches)
            if rows:
                sup_ok, sup_terms = _superlative_ok(work_piece, rows, facts, spec, out, draft)
                if not sup_ok:
                    return False
                if sup_terms:
                    draft += " " + " ".join(dict.fromkeys(sup_terms))

            # Validate ALL rank mentions ("第 2 名", "排名第3") and strip them before Rule 5
            rank_matches = list(re.finditer(r"(?:排名)?第\s*([一二三四五六七八九十]+|\d+)\s*名", work_piece))
            claim_text = work_piece
            for rm in rank_matches:
                n = _parse_rank(rm.group(0))
                if n is None or not 1 <= n <= len(rows):
                    return False
                obj = rows[n - 1]
                ek = _entity_key(rows)
                aliases = _row_aliases(obj, ek)
                if aliases and not any(a in work_piece for a in aliases):
                    return False
                claim_text = claim_text.replace(rm.group(0), "", 1)

            win = out.get("window") or {}
            ctx_slots = {**scope, **{k: win[k] for k in ("date", "date_range") if win.get(k)}}
            if spec.get("threshold") is not None:
                ctx_slots["threshold"] = spec["threshold"]
            if not grounded_answer(claim_text, draft, rows, facts, ctx_slots, unit):
                return False
            return True

        claim_pieces = [
            (idx, p) for idx, p in enumerate(pieces)
            if len(pieces) == 1 or has_empirical_claim(p) or _SUPERLATIVE_RE.search(p)
        ]
        grouped = [(p, [o for o in usable if matches(p, o, idx == 0)]) for idx, p in claim_pieces]
        matched_chain: list[dict[str, Any]] | None = None
        if grouped:
            for anchor in grouped[0][1]:
                chain = [anchor]
                ok_all = True
                for piece_b, group in grouped[1:]:
                    hit = next((o for o in group if _compatible_claims(anchor, o, sentence, grouped[0][0], piece_b)), None)
                    if hit is None:
                        ok_all = False
                        break
                    chain.append(hit)
                if ok_all:
                    matched_chain = chain
                    break
        if matched_chain is not None:
            for o in matched_chain:
                matched_refs.update(_output_ids(o))
            if list_idx is not None:
                expected_outline_idx = list_idx + 1
            kept_parts.append((sentence, sep))
        else:
            rejected = True

    rebuilt = "".join(s + sep for s, sep in kept_parts).strip()
    return rebuilt, rejected, matched_refs


def checked_reply(
    text: str, outputs: list[dict[str, Any]], refs: list[str], *, user_messages: list[str] | None = None,
) -> tuple[str, bool]:
    """Check empirical statements against one output at a time. Keep independent discussion."""
    rebuilt, rejected, _ = checked_reply_detail(text, outputs, refs, user_messages=user_messages)
    return rebuilt, rejected


__all__ = [
    "checked_reply",
    "checked_reply_detail",
    "grounded_answer",
    "has_empirical_claim",
    "has_non_finite",
    "sanitize_and_check_rows",
    "validate_slot_range",
    "verify_analysis_finding",
]
