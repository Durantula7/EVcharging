"""Unified verification helpers: NaN/slot sanitization, operator cross-check, and grounded answer gate."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.operators._common import slot_to_time_label
from app.agents.analysis.registry import get_operator
from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, STATIC_STREET_TO_DISTRICT

register_builtin_operators()

_UNIT_RE_PATTERN = r"kWh|kW|MWh|MW|%|根|辆|台|兆瓦时|兆瓦|千瓦时|千瓦|度电"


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

    # Each relationship has distinct operands. Absolute changes are signed;
    # Chinese '降幅 3%' and '-3%' refer to the same quantity.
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

    # A list of intervals before a colon can introduce the readings in order.
    # Validate each against its own window, never the union of the listed events.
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

    clean_rows = sanitize_value(rows[:20]) if isinstance(rows, list) else []
    clean_facts = sanitize_value(facts) if isinstance(facts, dict) else {}
    clean_slots = sanitize_value(slots) if isinstance(slots, dict) else {}
    curve = all(k in clean_facts for k in ("slot_from", "slot_to", "mean_kw"))
    if curve:
        if not _curve_claim(text, clean_facts):
            return False
        # A compact chart conclusion need not spell out each verified derivative.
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

    # 4. Unit consistency
    clean = re.sub(r"6\s*关\s*AST", "AST", text).replace(",", "").replace("，", " ")
    allowed_units = set(re.findall(_UNIT_RE_PATTERN, draft + " " + (unit or "")))
    if any(isinstance(row, dict) and any(k.endswith("_kw") for k in row) for row in clean_rows):
        allowed_units.add("kW")
    if any(isinstance(row, dict) and any(k.endswith("_kwh") for k in row) for row in clean_rows):
        allowed_units.add("kWh")
    if not set(re.findall(_UNIT_RE_PATTERN, clean)) <= allowed_units:
        return False
    # 5. Every numeric token in polished answer must exist in supported numbers
    def _numbers(value: str) -> set[float]:
        return {float(n) for n in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", value.replace(",", ""))}

    claimed = _numbers(clean)
    supported = _numbers(support)
    supported.update(round(n, 2) for n in list(supported))
    if not claimed <= supported:
        return False

    # 6. Exact date, clock time, grid_id, and signed delta preservation
    for pattern in (r"\d{4}-\d{2}-\d{2}", r"\d{1,2}:\d{2}", r"\d+_\d+", r"[+−-]\d+(?:\.\d+)?"):
        if not set(re.findall(pattern, clean)) <= set(re.findall(pattern, support.replace(",", ""))):
            return False

    # 7. Exact (number, unit) pairing preservation
    def _quantities(value: str) -> set[tuple[float, str]]:
        return {
            (float(n), u)
            for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(" + _UNIT_RE_PATTERN + ")", value.replace(",", ""))
        }

    allowed_q = _quantities(draft)
    for row in clean_rows:
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            for suffix, label in (
                ("_kw", "kW"),
                ("_kwh", "kWh"),
                ("pile_count", "根"),
                ("veh_count", "辆"),
                ("_pct", "%"),
            ):
                if key.endswith(suffix):
                    allowed_q.add((float(value), label))
    if not _quantities(clean) <= allowed_q | {(round(n, 2), u) for n, u in allowed_q}:
        return False

    # 8. Single-value preservation
    if len(clean_rows) == 1 and clean_facts.get("single_value") is not None:
        try:
            expected_val = float(clean_facts["single_value"]) * (100 if unit in ("%", "ratio") else 1)
        except (TypeError, ValueError):
            return False
        if claimed and not any(math.isclose(n, expected_val, abs_tol=0.0051) for n in claimed):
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
    # Strip date-range headers (e.g. "2026-09-01 至 2026-09-07") so the end date
    # of an interval header is not mistaken for the subject of the next figure.
    clean_no_range = re.sub(r"\d{4}-\d{2}-\d{2}\s*(?:至|到|~|[-–—])\s*\d{4}-\d{2}-\d{2}", " ", clean)
    for key in ("build_year", "district", "street", "grid_id", "date"):
        if len({r.get(key) for r in clean_rows if isinstance(r, dict)}) < 2:
            continue
        subject_text = clean_no_range if key == "date" else clean
        for row in clean_rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get(key, ""))
            if not name or name not in subject_text:
                continue
            before_name, fragment = subject_text.split(name, 1)
            # If the identifier closes a parenthetical attribution like "20,832,904 辆（2026-09-01）",
            # do not bleed past the closing parenthesis into the next clause's value.
            if before_name.rstrip().endswith(("（", "(")) and fragment.lstrip().startswith(("）", ")")):
                continue
            for other in clean_rows:
                if isinstance(other, dict) and other.get(key) != row.get(key) and other.get(key):
                    fragment = fragment.split(str(other[key]), 1)[0]
            values = [v for k, v in row.items() if k != key and isinstance(v, (int, float)) and not isinstance(v, bool)]
            if key == "date" and "current_value" in clean_facts:
                # A period observation reports a window and an aggregated baseline, not a per-day series.
                continue
            if key == "district" and row.get("street"):
                continue
            if not _quantities(fragment):
                continue
            if values and any(not any(math.isclose(n, v, abs_tol=.0051) for v in values)
                              for n, _ in _quantities(fragment)):
                return False

    return True


_CLAIM = re.compile(r"\d[\d,.]*\s*(?:" + _UNIT_RE_PATTERN + r"|个网格)|实测(?:为|值|显示)|查到|数据显示|排名第|第[一二三四五六七八九十\d]+名|最高的是|最低的是"
                    r"|(?:实测|实际|本项目|本次查询|样例中|当前负荷|充电量为)[^，。！？]{0,15}\d+"
                    r"|(?:本期|本次|本项目|实测|数据显示|样例数据|较同期|相比同期)[^，。！？]{0,15}(?:上升|下降|持平)", re.I)
_HYPOTHESIS = re.compile(r"假设|假如|如果|举例|例如|比如|示例|仅作说明|打个比方|假定|设想|比如说|若")

_CURVE_CLAIM = re.compile(r"\d+\s*条(?:网格(?:记录)?|记录)缺测|缺测\s*\d+\s*条|(?:最大回落|最大上升|绝对差最大)[^\n。]{0,12}\d{1,2}:\d{2}")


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
        # Multi-region comparison in one sentence is valid only when both clauses
        # explicitly name their own region (preventing silent scope conflation).
        a_names, b_names = _scope_mentions(scope), _scope_mentions(other)
        if not (a_names and b_names and piece_a and piece_b):
            return False
        if not (any(n in piece_a for n in a_names) and any(n in piece_b for n in b_names)):
            return False
        return bounds == other_bounds
    if bounds == other_bounds:
        return True
    # Cross-metric statements about a point must lie in both measured intervals.
    times = re.findall(_CLOCK, sentence)
    return bool(times and bounds and other_bounds and all(
        max(bounds[0], other_bounds[0]) <= 1 + int(t.split(":")[0])*4 + int(t[-2:]) // 15 <= min(bounds[1], other_bounds[1])
        for t in times
    ))



def checked_reply(
    text: str, outputs: list[dict[str, Any]], refs: list[str], *, user_messages: list[str] | None = None,
) -> tuple[str, bool]:
    """Check empirical statements against one output at a time. Keep independent discussion."""
    usable = [o for o in outputs if o.get("status", "ok") in ("ok", "partial") and (
        not refs or o.get("result_id") in refs or set(refs).intersection(o.get("evidence_ids") or []))]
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
    kept = []
    rejected = False
    sentences = []
    for sentence in re.split(r"(?<=[。！？\n])", text):
        # Subset anchors (其中…最高；…最低) govern both clauses of the same sentence.
        if re.search(r"(?:其中|榜内|这些)[^；]*；[^；]*(?:最高|最低)", sentence):
            sentences.append(sentence)
        else:
            sentences.extend(re.split(r"(?<=；)", sentence))
    for sentence in sentences:
        if not sentence.strip():
            continue
        if "<think>" in sentence or "</think>" in sentence:
            rejected = True
            continue
        claim = _CLAIM.search(sentence) or _CURVE_CLAIM.search(sentence) or (usable and re.search(r"依次为|排名依次|名列第", sentence))
        measured = re.search(r"查到|实测|数据显示|本项目实际|实际(?:下降|增长|上升|为)", sentence)
        if not claim or (_HYPOTHESIS.search(sentence) and not measured):
            kept.append(sentence)
            continue
        if user_messages and not measured and re.search("可能|或许|推测|原因", sentence):
            # A rewrite can refer to a hypothetical change supplied several turns earlier.
            changes = re.findall(r"(?:下降|上升|增长|减少)\d+(?:\.\d+)?%", re.sub(r"\s|了", "", sentence))
            if changes and any(_HYPOTHESIS.search(q) and all(v in re.sub(r"\s|了", "", q) for v in changes)
                               for q in user_messages) and len(re.findall(_UNIT_RE_PATTERN, sentence)) == len(changes):
                kept.append("按你提出的假设，" + sentence)
                continue
        # Several comparisons may share one sentence. Check each independently.
        pieces = piece_split_re.split(sentence)
        def matches(piece: str, out: dict[str, Any]) -> bool:
            draft = out.get("answer") or ""
            rows = (out.get("table") or {}).get("rows") or out.get("rows") or []
            facts = out.get("facts") or {}
            scope = ((out.get("evidence") or [{}])[0].get("scope") or out.get("scope") or {})
            if facts.get("curve") and facts.get("row_count") == 96 and facts.get("min_slot"):
                # Compact history intentionally omits all 96 rows, but verified
                # minimum, maximum and mean retain their own time/value bindings.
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
            if spec.get("intent") == "ranking" and rows:
                names = [str(r.get("street") or r.get("district") or r.get("grid_id") or "") for r in rows]
                if all(names):
                    positions = [piece.index(n) for n in names if n in piece]
                    if "依次" in piece and positions != sorted(positions):
                        return False
                    # “其中最低” refers only to the returned subset, never the city minimum.
                    ascending = spec.get("direction") == "ASC"
                    for term, expected in (("最低", names[0 if ascending else -1]),
                                           ("最高", names[-1 if ascending else 0])):
                        for match in re.finditer(term, piece):
                            before = piece[:match.start()]
                            named = [n for n in names if n in before]
                            if named and max(named, key=before.rindex) != expected:
                                return False
                            if named and re.search(r"其中|榜内|这些|这[一二三四五六七八九十0-9]+个", before):
                                if re.search(r"全市|全上海", before.split("；")[-1].split("其中")[-1]):
                                    return False
                                draft += f" 其中{expected}{term}。"
            rank = re.search(r"第([一二三四五六七八九十]|\d+)名", piece)
            # The ordinal is supported by row order rather than a metric token.
            claim_text = piece.replace(rank[0], "") if rank else piece
            win = out.get("window") or {}
            ctx_slots = {**scope, **{k: win[k] for k in ("date", "date_range") if win.get(k)}}
            if not grounded_answer(claim_text, draft, rows, facts, ctx_slots, unit):
                return False
            if rank:
                n = int(rank[1]) if rank[1].isdigit() else "零一二三四五六七八九十".index(rank[1])
                if not 1 <= n <= len(rows):
                    return False
                obj = rows[n - 1]
                name = obj.get("street") or obj.get("district") or obj.get("grid_id")
                if name and str(name) not in piece:
                    return False
            return True
        claim_pieces = [p for p in pieces if len(pieces) == 1 or _CLAIM.search(p) or _CURVE_CLAIM.search(p)]
        grouped = [(p, [o for o in usable if matches(p, o)]) for p in claim_pieces]
        if grouped and any(
            all(
                any(_compatible_claims(anchor, o, sentence, grouped[0][0], piece_b) for o in group)
                for piece_b, group in grouped[1:]
            )
            for anchor in grouped[0][1]
        ):
            kept.append(sentence)
        else:
            rejected = True
    return "".join(kept).strip(), rejected


__all__ = [
    "checked_reply",
    "grounded_answer",
    "has_non_finite",
    "sanitize_and_check_rows",
    "validate_slot_range",
    "verify_analysis_finding",
]
