"""Unified verification helpers: NaN/slot sanitization, operator cross-check, and grounded answer gate."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.registry import get_operator
from app.agents.chart import sanitize_rows, sanitize_value, slot_to_time_label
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
    if re.search("最高|最多|最大|第一|首位|榜首", text) and not re.search("最高|最多|最大|第一|首位|榜首", draft):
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
    has_slot_dimension = any(
        isinstance(r, dict) and (r.get("slot") is not None or r.get("target_slot") is not None)
        for r in clean_rows
    )
    for key in ("build_year", "district", "street", "grid_id", "date"):
        if key == "date" and has_slot_dimension:
            # (date, slot) rankings repeat the same date on several rows; composite
            # date+slot claims are validated against the row order in checked_reply.
            continue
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



_SUPERLATIVE_RE = re.compile(
    r"排名第[一二三四五六七八九十\d]+|第[一二三四五六七八九十\d]+名|最高|最多|最大|最低|最少|最小|第一名|第一|首位|榜首"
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


def _row_numbers(row: dict[str, Any]) -> list[float]:
    values: list[float] = []
    for value in row.values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            values.append(float(value))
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
    return [str(raw)]


def _piece_names(piece: str, rows: list[dict[str, Any]], key: str | None) -> list[int]:
    found: list[int] = []
    for idx, row in enumerate(rows):
        if any(alias and alias in piece for alias in _row_aliases(row, key)):
            found.append(idx)
    return found


def _claim_clause(
    piece: str, start: int, end: int, rows: list[dict[str, Any]], key: str | None
) -> str:
    left = max((piece.rfind(ch, 0, start) for ch in _CLAUSE_BREAKS), default=-1) + 1
    rights = [pos for ch in _CLAUSE_BREAKS if (pos := piece.find(ch, end)) != -1]
    right = min(rights) if rights else len(piece)
    # A statement like "最多的区是浦东新区，共 4,939 根" carries its value in the
    # next comma-delimited clause. Pull in contiguous numeric modifiers that do
    # not introduce another entity or superlative of their own.
    while right < len(piece) and piece[right] in ",，":
        seg_start = right + 1
        seg_end = seg_start
        while seg_end < len(piece) and piece[seg_end] not in _CLAUSE_BREAKS:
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


def _claim_numbers(text: str) -> list[float]:
    t = re.sub(r"\d{4}-\d{1,2}-\d{1,2}", " ", text)
    t = re.sub(r"\d{1,2}:\d{2}", " ", t)
    t = re.sub(r"第\s*(?:\d+|[一二三四五六七八九十]+)\s*(?:段|个时段|名|位)", " ", t)
    t = re.sub(r"\d{4}\s*年", " ", t)
    t = re.sub(
        r"(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?\s*(?:个(?!时段)|项|条|区|家|座|天|日|小时|分钟)",
        " ", t,
    )
    return [
        float(raw.replace(",", ""))
        for raw in re.findall(r"(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?", t)
    ]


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
            str(item.get(k)) for k in ("name", "label", "item", "district", "street", "grid_id", "slot")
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
    if term.startswith("排名第"):
        raw = term.removeprefix("排名第")
    elif term.startswith("第") and term.endswith("名"):
        raw = term.removeprefix("第").removesuffix("名")
    else:
        return None
    if raw.isdigit():
        return int(raw)
    digits = "零一二三四五六七八九十"
    return digits.index(raw) if raw in digits else None


def _expected_extreme(
    term: str,
    rows: list[dict[str, Any]],
    facts: dict[str, Any],
    spec: dict[str, Any],
    measure_key: str | None,
    entity_key: str | None,
) -> tuple[list[int], set[str], set[float], bool]:
    """Return expected row indices, extra expected names, values, and whether term is max-like."""
    rank = _parse_rank(term)
    if rank is not None:
        if not 1 <= rank <= len(rows):
            return [], set(), set(), True
        row = rows[rank - 1]
        return [rank - 1], set(_row_aliases(row, entity_key)), set(_row_numbers(row)), True
    is_max = term in _MAX_TERMS
    if not is_max and term not in _MIN_TERMS:
        return [], set(), set(), True
    if spec.get("intent") == "ranking" and rows:
        descending = spec.get("direction") != "ASC"
        idx = (0 if descending else len(rows) - 1) if is_max else (len(rows) - 1 if descending else 0)
        row = rows[idx]
        return [idx], set(_row_aliases(row, entity_key)), set(_row_numbers(row)), is_max

    # Non-ranking outputs: validate against explicit facts first, then the table's extreme row.
    item_key = "max_item" if is_max else "min_item"
    value_key = "max_value" if is_max else "min_value"
    fact_aliases = set(_fact_item_aliases(facts.get(item_key)))
    fact_values: set[float] = set()
    fv = _fact_value(facts.get(value_key)) if facts.get(value_key) is not None else None
    if fv is None:
        fv = _fact_value(facts.get(item_key))
    if fv is not None:
        fact_values.add(fv)
    if is_max and facts.get("peak_slot") is not None:
        try:
            peak_slot = int(facts["peak_slot"])
            fact_aliases.update(_row_aliases({"slot": peak_slot}, "slot"))
            if facts.get("peak_value") is not None:
                peak_val = _fact_value(facts.get("peak_value"))
                if peak_val is not None:
                    fact_values.add(peak_val)
        except (TypeError, ValueError):
            pass
    if facts.get("single_value") is not None:
        sv = _fact_value(facts.get("single_value"))
        if sv is not None:
            fact_values.add(sv)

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
    if not indices and (fact_values or fact_aliases):
        # Facts identify the extreme even if rows lack the measure column.
        return [], fact_aliases, fact_values, is_max
    if not indices:
        return [], fact_aliases, fact_values, is_max
    values = {v for idx in indices for v in _row_numbers(rows[idx])}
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
    if not rows:
        # No rows means no entity/value evidence for an empirical superlative.
        return False, []
    entity_key = _entity_key(rows)
    measure_key = _measure_key(rows, out, facts)
    matched: list[str] = []
    for match in _SUPERLATIVE_RE.finditer(piece):
        term = match.group(0)
        expected_indices, expected_names, expected_values, is_max = _expected_extreme(
            term, rows, facts, spec, measure_key, entity_key,
        )
        rank = _parse_rank(term)
        if rank is not None and not 1 <= rank <= len(rows):
            return False, matched
        if not expected_indices and not expected_values and not expected_names:
            # A max/min term whose target cannot be derived from rows/facts is unverifiable.
            if term in _MAX_TERMS or term in _MIN_TERMS:
                return False, matched
        clause = _claim_clause(piece, match.start(), match.end(), rows, entity_key)
        if re.search(r"全市|全城|全国", clause) and not re.search(r"全市|全城|全国", draft):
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
        if numbers and expected_values:
            if not all(
                any(math.isclose(number, value, rel_tol=1e-6, abs_tol=0.0051)
                    for value in expected_values)
                for number in numbers
            ):
                return False, matched
        elif numbers and not expected_values and not name_indices:
            return False, matched
        if term in _MAX_TERMS or term in _MIN_TERMS:
            matched.append(term)
        elif rank == 1:
            matched.append("第一")
    return True, matched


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
        if not claim and usable and _SUPERLATIVE_RE.search(sentence):
            has_entity = False
            for out in usable:
                rows = (out.get("table") or {}).get("rows") or out.get("rows") or []
                if rows and _entity_key(rows) and _piece_names(sentence, rows, _entity_key(rows)):
                    has_entity = True
                    break
            claim = bool(has_entity or re.search(r"\d", sentence))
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
            if rows:
                if spec.get("intent") == "ranking":
                    names = [str(r.get("street") or r.get("district") or r.get("grid_id") or "") for r in rows]
                    if all(names):
                        positions = [piece.index(n) for n in names if n in piece]
                        if "依次" in piece and positions != sorted(positions):
                            return False
                allowed, terms = _superlative_ok(piece, rows, facts, spec, out, draft)
                if not allowed:
                    return False
                if terms:
                    # Already validated against the rows/facts; mirror the vocabulary into
                    # the draft so the conservative numeric gate accepts the verified claim.
                    draft += " " + " ".join(dict.fromkeys(terms))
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
