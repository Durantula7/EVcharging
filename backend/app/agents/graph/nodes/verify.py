"""Unified verification helpers: NaN/slot sanitization, operator cross-check, and grounded answer gate."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.agents.analysis.operators import register_builtin_operators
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
    directional_text = re.sub(r"不能(?:据此)?(?:认定|断言|说明|证明)真实需求(?:上升|下降)(?![了约 ]*\d)", "", text)
    for pattern in (
        "上升|上涨|增加|增长|升高|提高|增幅",
        "下降|下跌|减少|降低|下滑|回落|降幅",
        "持平|不变",
    ):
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
    if clean_facts.get("change_pct") is not None:
        for pct in re.findall(r"(?:下降|上升|上涨|降低|增长|下跌|减少|回落|增加)(?:了|约)?\s*(\d+(?:\.\d+)?)%", clean):
            if not math.isclose(float(pct), abs(clean_facts["change_pct"]), abs_tol=.0051):
                return False
    # 9. Prevent swapping group identifiers with another row's numbers
    for key in ("build_year", "district", "street", "grid_id", "date"):
        if len({r.get(key) for r in clean_rows if isinstance(r, dict)}) < 2:
            continue
        for row in clean_rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get(key, ""))
            if not name or name not in clean:
                continue
            fragment = clean.split(name, 1)[1]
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



def checked_reply(
    text: str, outputs: list[dict[str, Any]], refs: list[str], *, user_messages: list[str] | None = None,
) -> tuple[str, bool]:
    """Check empirical statements against one output at a time. Keep independent discussion."""
    usable = [o for o in outputs if o.get("status", "ok") == "ok" and (
        not refs or o.get("output_id") in refs or set(refs).intersection(o.get("evidence_ids") or []))]
    kept = []
    rejected = False
    for sentence in re.split(r"(?<=[。！？；\n])", text):
        if not sentence.strip():
            continue
        if "<think>" in sentence or "</think>" in sentence:
            rejected = True
            continue
        claim = _CLAIM.search(sentence) or (usable and re.search(r"依次为|排名依次|名列第", sentence))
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
        pieces = re.split(r"，(?=(?:但|而|换成|改用|再按|按)?(?:固定|共同网格|全样本|各日|每日))", sentence)
        def matches(piece: str, out: dict[str, Any]) -> bool:
            draft = out.get("answer") or ""
            rows = (out.get("table") or {}).get("rows") or out.get("rows") or []
            facts = out.get("facts") or {}
            scope = ((out.get("evidence") or [{}])[0].get("scope") or out.get("scope") or {})
            if (facts.get("common_only") and facts.get("unit") == "kW" and facts.get("observed_change_pct") is not None
                    and re.search(r"按各日|按每日|各日实际观测", piece) and "共同" not in piece):
                facts = {k.removeprefix("observed_"): v for k, v in facts.items() if k.startswith("observed_")}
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
                        if term not in piece:
                            continue
                        before = piece.split(term, 1)[0]
                        named = [n for n in names if n in before]
                        if named and max(named, key=before.rindex) != expected:
                            return False
                        if named and re.search(r"其中|榜内|这些|这[一二三四五六七八九十0-9]+个", before):
                            draft += f" 其中{expected}{term}。"
            rank = re.search(r"第([一二三四五六七八九十]|\d+)名", piece)
            # The ordinal is supported by row order rather than a metric token.
            claim_text = piece.replace(rank[0], "") if rank else piece
            if not grounded_answer(claim_text, draft, rows, facts, scope, unit):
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
        if all((len(pieces) > 1 and not _CLAIM.search(p)) or any(matches(p, o) for o in usable) for p in pieces):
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
