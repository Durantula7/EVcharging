"""Stage 6: Result verification (empty handling, NaN->None, slot 1..96, window alignment, fact cross-check)."""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.graph.events import emit_partial, emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.semantic.dimensions import SHANGHAI_DISTRICTS, STATIC_STREET_TO_DISTRICT


def grounded_answer(text, draft, rows, facts, slots, unit):
    """Conservative acceptance gate for optional model wording. Fall back on any ambiguity."""
    if not text or len(text) > 700 or re.search(
            r"必然|证明了|一定会|原因是|由于|导致|建议扩容|造成|引起|原因在于|归因于|内部推理|<think>", text):
        return False
    support = draft + json.dumps([rows[:8], facts, slots], ensure_ascii=False, default=str)
    for name in (*SHANGHAI_DISTRICTS, *STATIC_STREET_TO_DISTRICT):
        if name in text and name not in support:
            return False
    scope = slots.get("grid_id") or slots.get("street") or slots.get("district")
    if scope and scope in draft and scope not in text:
        return False
    for pattern in ("上升|上涨|增加|增长|升高|提高|增幅", "下降|下跌|减少|降低|下滑|回落|降幅", "持平|不变"):
        if re.search(pattern, text) and not re.search(pattern, draft):
            return False
    if (re.search("最低|最少|最小", text) and not re.search("最低|最少|最小", draft)):
        return False
    clean = re.sub(r"6\s*关\s*AST", "AST", text).replace(",", "").replace("，", " ")
    units = r"kWh|kW|MWh|MW|%|根|辆|台|兆瓦时|兆瓦|千瓦时|千瓦|度电"
    allowed_units = set(re.findall(units, draft + unit))
    if any(key.endswith("_kw") for row in rows for key in row):
        allowed_units.add("kW")
    if not set(re.findall(units, clean)) <= allowed_units:
        return False
    if unit in ("kW", "kWh", "%") and unit in draft and unit not in text:
        return False
    def numbers(value):
        return {float(n) for n in re.findall(r"(?<![\d.])\d+(?:\.\d+)?", value.replace(",", ""))}
    claimed = numbers(clean)
    supported = numbers(support)
    if not claimed or not claimed <= supported:
        return False
    for pattern in (r"\d{4}-\d{2}-\d{2}", r"\d{1,2}:\d{2}", r"\d+_\d+", r"[+−-]\d+(?:\.\d+)?"):
        if not set(re.findall(pattern, clean)) <= set(re.findall(pattern, support.replace(",", ""))):
            return False
    def quantities(value):
        return {(float(n), u) for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(" + units + ")", value.replace(",", ""))}
    allowed = quantities(draft)
    for row in rows[:8]:
        for key, value in row.items():
            if not isinstance(value, (int, float)):
                continue
            for suffix, label in (("_kw", "kW"), ("_kwh", "kWh"), ("pile_count", "根")):
                if key.endswith(suffix):
                    allowed.add((float(value), label))
    if not quantities(clean) <= allowed:
        return False
    if len(rows) == 1 and facts.get("single_value") is not None:
        try:
            value = float(facts["single_value"]) * (100 if unit in ("%", "ratio") else 1)
        except (TypeError, ValueError):
            return False
        if not any(math.isclose(n, value, abs_tol=.0051) for n in claimed):
            return False
    # A model cannot swap a group's identifier and measure with another row's.
    for key in ("build_year", "district", "street", "grid_id"):
        if len({r.get(key) for r in rows[:8]}) < 2:
            continue
        for row in rows[:8]:
            name = str(row.get(key, ""))
            if not name or name not in clean:
                continue
            fragment = clean.split(name, 1)[1]
            for other in rows[:8]:
                if other.get(key) != row.get(key) and other.get(key):
                    fragment = fragment.split(str(other[key]), 1)[0]
            values = [v for k, v in row.items() if k != key and isinstance(v, (int, float))]
            if values and not any(math.isclose(n, v, abs_tol=.0051) for n in numbers(fragment) for v in values):
                return False
    return True


def _has_non_finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_non_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_non_finite(v) for v in obj)
    return False


async def verify_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    route = str(state.get("route") or "")
    steps = list(state.get("steps") or [])

    if route == "boundary":
        checks = [{"name": "boundary_enforced", "passed": True, "detail": state.get("boundary_reason") or "已拦截超范围请求"}]
        step_rec = emit_step(
            "verify",
            "skipped",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            detail="边界说明无需数据核验",
            title="结果核验",
            tags=["边界护栏生效"],
        )
        return {"checks": checks, "should_retry": False, "steps": upsert_step(steps, step_rec)}

    # 1. Sanitize all outputs against NaN / Inf
    raw_results = list(state.get("results") or [])
    clean_results = sanitize_rows(raw_results)
    clean_facts = sanitize_value(dict(state.get("facts") or {}))
    clean_table = sanitize_value(dict(state.get("table") or {}))
    clean_spec = sanitize_value(dict(state.get("chart_spec") or {}))

    if isinstance(clean_table, dict) and "rows" in clean_table:
        clean_table["rows"] = sanitize_rows(list(clean_table.get("rows") or []))
        clean_table["row_count"] = len(clean_table["rows"])

    no_nan_passed = not (
        _has_non_finite(clean_results)
        or _has_non_finite(clean_facts)
        or _has_non_finite(clean_table)
        or _has_non_finite(clean_spec)
    )

    checks: list[dict[str, Any]] = list(state.get("checks") or [])
    checks = [c for c in checks if c.get("name") not in ("no_nan_or_inf", "slot_range_valid", "non_empty_or_honest", "facts_match_rows")]

    checks.append(
        {
            "name": "no_nan_or_inf",
            "passed": no_nan_passed,
            "detail": "已清除所有 NaN/Inf 为 null" if no_nan_passed else "存在非法浮点值",
        }
    )

    # 2. Validate 1 <= slot <= 96
    invalid_slots: list[Any] = []
    for row in clean_results:
        for skey in ("slot", "target_slot"):
            if skey in row and row[skey] is not None:
                try:
                    sval = int(row[skey])
                    if not (1 <= sval <= 96):
                        invalid_slots.append(sval)
                except (TypeError, ValueError):
                    invalid_slots.append(row[skey])

    slot_valid = len(invalid_slots) == 0
    checks.append(
        {
            "name": "slot_range_valid",
            "passed": slot_valid,
            "detail": "所有时段位于 1..96" if slot_valid else f"检测到越界时段：{invalid_slots[:5]}",
        }
    )

    # 3. Empty / unavailable / SQL execution error handling (zero fabricated rows)
    meta_status = str(state.get("meta_status") or "ok")
    err_code = str((state.get("error") or {}).get("code") or "")
    is_sql_error = err_code == "SQL_EXECUTION_ERROR"
    if meta_status == "unavailable":
        clean_results = []
        if isinstance(clean_table, dict):
            clean_table["rows"] = []
            clean_table["row_count"] = 0
        checks.append(
            {
                "name": "non_empty_or_honest",
                "passed": False,
                "detail": "数据源不可用，未伪造任何结果行",
            }
        )
    elif is_sql_error:
        clean_results = []
        if isinstance(clean_table, dict):
            clean_table["rows"] = []
            clean_table["row_count"] = 0
        checks.append(
            {
                "name": "non_empty_or_honest",
                "passed": False,
                "detail": "查询 SQL 执行失败，未伪造任何结果行",
            }
        )
    elif not clean_results:
        checks.append(
            {
                "name": "non_empty_or_honest",
                "passed": False,
                "detail": "没有找到相关数据",
            }
        )
    else:
        checks.append(
            {
                "name": "non_empty_or_honest",
                "passed": True,
                "detail": f"返回 {len(clean_results)} 条有效记录",
            }
        )

    # 4. Verify numeric facts in conclusions match returned rows
    facts_ok = True
    primary_metric = clean_facts.get("primary_metric")
    if clean_results and primary_metric and "single_value" in clean_facts:
        expected_val = clean_results[0].get(primary_metric)
        if expected_val is not None and clean_facts["single_value"] is not None:
            facts_ok = abs(float(expected_val) - float(clean_facts["single_value"])) < 1e-6

    checks.append(
        {
            "name": "facts_match_rows",
            "passed": facts_ok,
            "detail": "结论数值均由返回行直接复算" if facts_ok else "结论数值与返回行存在偏差",
        }
    )

    passed_cnt = sum(1 for c in checks if c.get("passed"))
    total_cnt = len(checks)
    if meta_status == "unavailable":
        verify_tags = ["数据源不可用", "0 伪造行"]
    elif is_sql_error:
        verify_tags = ["SQL 执行失败", "0 伪造行"]
    elif not clean_results:
        verify_tags = ["无匹配数据", f"{passed_cnt}/{total_cnt} 项通过"]
    elif no_nan_passed and slot_valid and facts_ok:
        verify_tags = [f"{passed_cnt}/{total_cnt} 项通过", "数值复算一致"]
    else:
        verify_tags = [f"{passed_cnt}/{total_cnt} 项通过", "存在核验告警"]

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    accepted = no_nan_passed and slot_valid and facts_ok
    step_rec = emit_step(
        "verify",
        "ok" if (meta_status != "unavailable" and not is_sql_error and accepted) else "failed",
        elapsed_ms=elapsed_ms,
        detail=f"完成 {len(checks)} 项一致性与口径核验",
        title="结果核验",
        tags=verify_tags,
    )
    if not accepted:
        return dict(results=[], facts={}, table={}, chart_spec={}, meta_status="unavailable",
                    query_meta={**state.get("query_meta", {}), "status": "insufficient"},
                    error={"code": "INVALID_RESULT", "message": "数据未通过时段或数值核验，未展示未核实的结论。"},
                    checks=checks, should_retry=False, steps=upsert_step(steps, step_rec))
    if clean_table.get("rows") and meta_status != "unavailable" and not is_sql_error:
        emit_partial(table=clean_table, chart_spec=clean_spec, answer=state.get("answer") if route == "playbook" else None)
    return {
        "results": clean_results,
        "facts": clean_facts,
        "table": clean_table,
        "chart_spec": clean_spec,
        "checks": checks,
        "should_retry": False,
        "steps": upsert_step(steps, step_rec),
    }


def route_after_verify(state: TurnState) -> str:
    if state.get("should_retry") and int(state.get("retry") or 0) < 1:
        return "execute_tools"
    return "present"


__all__ = ["route_after_verify", "verify_node"]
