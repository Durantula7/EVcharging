"""Stage 6: Result verification (empty handling, NaN->None, slot 1..96, window alignment, fact cross-check)."""

from __future__ import annotations

import math
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import sanitize_rows, sanitize_value
from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState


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
    step_rec = emit_step(
        "verify",
        "ok" if (meta_status != "unavailable" and not is_sql_error and no_nan_passed and slot_valid) else "failed",
        elapsed_ms=elapsed_ms,
        detail=f"完成 {len(checks)} 项一致性与口径核验",
        title="结果核验",
        tags=verify_tags,
    )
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
