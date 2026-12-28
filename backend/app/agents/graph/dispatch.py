"""Unified 1..N DAG concurrent dispatcher for Query Sub-Agent and isolated Analysis Sub-Agent.

Key guarantees:
- Concurrency bounded by `Semaphore(min(4, settings.chat_max_concurrency))` under shared turn deadline.
- Evidence pool reuse from `SessionMemoryManager.get_evidence` skips duplicate DB reads cleanly.
- Controlled 1-shot follow-up approval (`approve_followup`) when Analysis Sub-Agent returns `need_data`.
- Graceful partial failure isolation: NEVER raises `RuntimeError` that discards already-verified outputs.
- Registers live verified outputs & evidence records into `turn_collector` for disconnect/timeout persistence.
"""

from __future__ import annotations

import asyncio
import logging
import time
from copy import deepcopy
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.analysis.graph import build_unified_analysis_graph, sanitize_evidence_map
from app.agents.graph.events import emit_output, emit_plan, emit_step, emit_trace, upsert_step
from app.agents.graph.memory import SessionMemoryManager
from app.agents.graph.planning import find_reusable_evidence
from app.agents.graph.report import verify_and_build_output
from app.agents.graph.state import TurnState
from app.agents.llm import turn_usage
from app.agents.query.graph import build_unified_query_graph

logger = logging.getLogger(__name__)


def _as_dict(val: Any) -> dict[str, Any]:
    return dict(val) if isinstance(val, dict) else {}


def approve_followup(
    need: dict[str, Any] | None,
    evidence_map: dict[str, Any],
    approved_set: set[str],
    remaining: float,
) -> bool:
    """Approve at most 1 business follow-up per turn (same scope & window, remaining budget > 0)."""
    if not isinstance(need, dict) or approved_set or remaining <= 0:
        return False
    if need.get("goal") != "details":
        return False
    if "details" in evidence_map and (evidence_map["details"] or {}).get("status") == "ok":
        return False

    anchor = evidence_map.get("latest") or evidence_map.get("history") or {}
    if not isinstance(anchor, dict) or anchor.get("status") != "ok":
        return False

    anchor_scope = anchor.get("scope") or {}
    need_scope = need.get("scope") or {}
    if anchor_scope != need_scope:
        return False

    anchor_win = anchor.get("window") or {}
    need_win = need.get("window") or {}
    if anchor_win.get("date") != need_win.get("date"):
        return False
    if anchor_win.get("slot") is not None and anchor_win.get("slot") != need_win.get("slot"):
        return False

    approved_set.add("details")
    return True


def _collect_relevant_evidence(
    task: dict[str, Any],
    evidence_by_task: dict[str, dict[str, Any]],
    evidence_by_key: dict[str, dict[str, Any]],
    memory_manager: SessionMemoryManager,
    session_id: str,
) -> dict[str, dict[str, Any]]:
    """Build the named evidence dict (`latest`, `history`, `details`, `forecast`, etc.) for an analysis task."""
    relevant: dict[str, dict[str, Any]] = {}

    for dep_id in [*task.get("depends_on", []), *task.get("optional_depends_on", [])]:
        ev = evidence_by_task.get(dep_id)
        if isinstance(ev, dict):
            ev_key = str(ev.get("_evidence_key") or dep_id)
            relevant[ev_key] = ev

    for eid in task.get("reuse_evidence_ids") or []:
        rec = memory_manager.get_evidence(session_id, str(eid))
        if isinstance(rec, dict) and rec.get("status") == "ok":
            ev_key = str(rec.get("_evidence_key") or rec.get("task_id") or eid)
            relevant[ev_key] = rec

    op_id = str(task.get("operator_id") or "")
    # For forecast_risk, include `latest` if available so grid coverage cross-check runs
    if op_id == "forecast_risk" and "latest" not in relevant and "latest" in evidence_by_key:
        if evidence_by_key["latest"].get("status") == "ok":
            relevant["latest"] = evidence_by_key["latest"]

    # For period_compare, include `details` if already fetched in this turn
    if op_id == "period_compare" and "details" not in relevant and "details" in evidence_by_key:
        if evidence_by_key["details"].get("status") == "ok":
            relevant["details"] = evidence_by_key["details"]

    return relevant


def _failure_finding(task: dict[str, Any], reason: str, status: str = "unavailable") -> dict[str, Any]:
    return {
        "operator_id": str(task.get("operator_id") or ""),
        "title": str(task.get("title") or task.get("summary") or ""),
        "status": status,
        "rows": [],
        "facts": {},
        "limitations": [],
        "evidence_ids": [],
        "unit": "",
        "metric": "",
        "formula": "",
        "certified": False,
        "chart_hint": {},
        "need_data": None,
        "error": reason,
    }


def build_dispatch():
    query_graph = build_unified_query_graph()
    analysis_graph = build_unified_analysis_graph()

    async def dispatch_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
        cfg = (config or {}).get("configurable") or {}
        tasks = deepcopy(list(state.get("tasks") or []))
        steps = list(state.get("steps") or [])
        session_id = str(state.get("session_id") or "")
        turn_id = str(state.get("turn_id") or "")
        memory = _as_dict(state.get("memory"))
        evidence_index = list(memory.get("evidence_index") or [])
        memory_manager: SessionMemoryManager = cfg.get("memory_manager") or SessionMemoryManager()
        collector: dict[str, Any] | None = cfg.get("turn_collector")

        settings = cfg.get("settings")
        max_conc = int(getattr(settings, "chat_max_concurrency", 4) or 4)
        sem = asyncio.Semaphore(max(1, min(4, max_conc)))
        raw_deadline = float(cfg.get("deadline") or (time.monotonic() + 60.0))
        margin = min(0.05, max(0.0, (raw_deadline - time.monotonic()) * 0.1))
        deadline = raw_deadline - margin
        client = cfg.get("llm_client")
        saw_timeout = False

        query_config = {
            "configurable": {
                k: cfg.get(k)
                for k in ("ports", "tools", "deadline", "settings", "llm_client")
                if k in cfg
            }
        }

        evidence_by_task: dict[str, dict[str, Any]] = {}
        evidence_by_key: dict[str, dict[str, Any]] = {}
        evidence_records: list[dict[str, Any]] = []
        outputs_by_id: dict[str, dict[str, Any]] = {}
        findings_by_id: dict[str, dict[str, Any]] = {}
        trace: list[dict[str, Any]] = []
        approved_followups: set[str] = set()
        started: dict[tuple[str, int], float] = {}

        def _sync_collector() -> None:
            if collector is None:
                return
            ordered = _ordered_outputs()
            collector["tasks"] = deepcopy(tasks)
            collector["outputs"] = ordered
            collector["evidence_records"] = list(evidence_records)
            collector["steps"] = list(steps)
            collector["trace"] = list(trace)

        def _ordered_outputs() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for t in tasks:
                oid = t.get("output_id")
                if oid and oid in outputs_by_id and oid not in seen:
                    seen.add(oid)
                    out.append(outputs_by_id[oid])
            return out

        def _is_offline() -> bool:
            return not client or not getattr(client, "is_configured", False) or bool(
                (turn_usage.get() or {}).get("probe_failed")
            )

        def _progress(task: dict[str, Any], status: str, detail: str = "", *, verify: bool = False, tags: list[str] | None = None) -> None:
            nonlocal steps
            key = (str(task["task_id"]), int(task.get("attempt") or 1))
            if status == "running":
                started[key] = time.monotonic()
            elapsed_ms = (
                (time.monotonic() - started[key]) * 1000.0
                if status != "running" and not verify and key in started
                else 0.0
            )
            stage = "verify" if verify else ("query" if task["role"] == "query" else "analysis")
            step = emit_step(
                stage,
                status,
                elapsed_ms=elapsed_ms,
                title="分项核验" if verify else str(task.get("title") or task.get("summary") or task["task_id"]),
                detail=detail,
                tags=tags or [str(task.get("tool") or task["role"])],
                task_id=str(task["task_id"]),
                role="main" if verify else str(task["role"]),
                attempt=int(task.get("attempt") or 1),
            )
            steps = upsert_step(steps, step)

        def _mark(task: dict[str, Any], status: str, detail: str = "", **kwargs: Any) -> None:
            task["status"] = status
            _progress(task, "ok" if status == "empty" else status, detail, **kwargs)
            emit_plan(tasks)
            _sync_collector()

        def _publish(task: dict[str, Any], finding: dict[str, Any] | None, relevant: dict[str, Any]) -> dict[str, Any]:
            oid = str(task["output_id"])
            output = verify_and_build_output(
                task,
                finding=finding,
                relevant_evidence=relevant,
                offline=_is_offline(),
            )
            check_detail = (
                output["checks"][-1]["detail"]
                if output.get("checks")
                else (output.get("answer") or "")
            )
            _progress(
                task,
                "ok" if output["status"] == "ok" else "failed",
                check_detail,
                verify=True,
                tags=[str(task.get("title") or oid)],
            )
            outputs_by_id[oid] = output
            if finding is not None:
                findings_by_id[oid] = finding
            # Only stream `partial` preview once verified!
            if output["status"] == "ok" or len([t for t in tasks if t.get("output_id")]) > 1:
                emit_output(output)
            _sync_collector()
            return output

        async def _execute_query(task: dict[str, Any]) -> dict[str, Any]:
            nonlocal steps
            ev_key = str(task.get("evidence_key") or task["task_id"])
            reuse_id = task.get("reuse_evidence_id")

            # 1. Try reusing verified evidence from session pool (skips DB read!)
            if reuse_id and session_id:
                cached_rec = memory_manager.get_evidence(session_id, str(reuse_id))
                if isinstance(cached_rec, dict) and cached_rec.get("status") == "ok":
                    rec = deepcopy(cached_rec)
                    rec["_evidence_key"] = ev_key
                    rec["task_id"] = str(task["task_id"])
                    rec_trace = _as_dict(rec.get("trace"))
                    rec_trace.update(
                        task_id=str(task["task_id"]),
                        step=int(task.get("step") or 1),
                        status="skipped",
                        elapsed_ms=0.0,
                        summary="复用会话证据池，未重复读取数据源",
                    )
                    rec["trace"] = rec_trace
                    _mark(task, "skipped", "复用会话证据池", tags=["复用证据"])
                    evidence_by_task[task["task_id"]] = rec
                    evidence_by_key[ev_key] = rec
                    trace.append(rec_trace)
                    emit_trace(rec_trace)
                    _sync_collector()
                    return rec

            # 2. Propagate upstream completed window_ref (e.g. from `latest` to `history` / `forecast` / `details`)
            win_ref = deepcopy(task.get("window_ref")) if isinstance(task.get("window_ref"), dict) else None
            extra_params = deepcopy(_as_dict(task.get("extra_params")))
            if win_ref is None and task.get("goal") in ("history", "details", "forecast"):
                for dep_id in task.get("depends_on") or []:
                    dep_ev = evidence_by_task.get(dep_id)
                    if isinstance(dep_ev, dict) and isinstance(dep_ev.get("window"), dict) and dep_ev.get("window"):
                        win_ref = deepcopy(dep_ev["window"])
                        if not extra_params.get("scope") and isinstance(dep_ev.get("scope"), dict) and dep_ev.get("scope"):
                            extra_params["scope"] = deepcopy(dep_ev["scope"])
                        break
                if win_ref is None and "latest" in evidence_by_key and isinstance(evidence_by_key["latest"].get("window"), dict) and evidence_by_key["latest"].get("window"):
                    win_ref = deepcopy(evidence_by_key["latest"]["window"])

            if win_ref:
                task.setdefault("inputs", {})["window"] = win_ref

            q_input = {
                "task_id": str(task["task_id"]),
                "question": str(task.get("question") or ""),
                "source_hint": str(task.get("source_hint") or "auto"),
                "window_ref": win_ref,
                "extra_params": extra_params,
                "goal": str(task.get("goal") or ""),
                "step": int(task.get("step") or 1),
                "attempt": int(task.get("attempt") or 1),
                "summary": str(task.get("summary") or task.get("title") or ""),
            }

            async with sem:
                _mark(task, "running", "正在从指定数据源查询")
                res = await query_graph.ainvoke(
                    {"task": q_input, "turn_id": turn_id},
                    config=query_config,
                )

            for sub_step in res.get("steps") or []:
                if isinstance(sub_step, dict):
                    steps = upsert_step(steps, sub_step)

            rec = _as_dict(res.get("evidence"))
            rec["_evidence_key"] = ev_key
            rec_trace = _as_dict(rec.get("trace"))
            t_status = str(rec_trace.get("status") or ("ok" if rec.get("status") == "ok" else "failed"))
            _mark(task, t_status, str(rec_trace.get("summary") or rec.get("error") or "查询完成"))

            evidence_by_task[task["task_id"]] = rec
            evidence_by_key[ev_key] = rec
            evidence_records.append(rec)
            if rec_trace:
                trace.append(rec_trace)
                emit_trace(rec_trace)
            _sync_collector()
            return rec

        async def _execute_analysis(task: dict[str, Any]) -> dict[str, Any]:
            current_task = task
            op_id = str(current_task.get("operator_id") or "auto")
            params = _as_dict(current_task.get("params"))

            # Pre-check session evidence pool for existing `details` when `common_only=True`
            if op_id == "period_compare" and params.get("common_only") and "details" not in evidence_by_key:
                anchor = evidence_by_key.get("latest") or evidence_by_key.get("history") or {}
                reused_details_meta = find_reusable_evidence(
                    evidence_index,
                    kind="details",
                    scope=anchor.get("scope"),
                    window=anchor.get("window"),
                    metric=params.get("metric") or anchor.get("metric"),
                    days=params.get("days"),
                )
                if reused_details_meta and session_id:
                    cached_det = memory_manager.get_evidence(session_id, str(reused_details_meta["evidence_id"]))
                    if isinstance(cached_det, dict) and cached_det.get("status") == "ok":
                        det = deepcopy(cached_det)
                        det["_evidence_key"] = "details"
                        det_trace = _as_dict(det.get("trace"))
                        det_trace.update(status="skipped", elapsed_ms=0.0, summary="复用会话证据池网格明细")
                        det["trace"] = det_trace
                        evidence_by_key["details"] = det
                        trace.append(det_trace)
                        emit_trace(det_trace)

            for attempt in (1, 2):
                _mark(current_task, "running", "基于授权证据执行确定性计算")
                relevant = _collect_relevant_evidence(
                    current_task,
                    evidence_by_task,
                    evidence_by_key,
                    memory_manager,
                    session_id,
                )
                sanitized_ev = sanitize_evidence_map(relevant)
                analyzed = await analysis_graph.ainvoke(
                    {
                        "question": str(state.get("message") or ""),
                        "operator_id": op_id,
                        "params": params,
                        "evidence": sanitized_ev,
                        "attempt": attempt,
                    },
                    config={"configurable": {"llm_client": client}},
                )
                finding = _as_dict(analyzed.get("finding"))
                need = finding.get("need_data")

                if not need or not approve_followup(need, relevant, approved_followups, deadline - time.monotonic()):
                    f_status = str(finding.get("status") or "insufficient")
                    _mark(
                        current_task,
                        "ok" if f_status == "ok" else "failed",
                        str(finding.get("error") or "计算完成"),
                        tags=["模型选取口径" if analyzed.get("suggested_by") == "llm" else "确定性算子"],
                    )
                    if current_task.get("output_id"):
                        _publish(current_task, finding, relevant)
                    return finding

                # Approved 1-shot follow-up query for missing grid-level details!
                _mark(current_task, "skipped", "缺少网格明细，主 Agent 已批准 1 次同窗口补查", tags=["审批补查"])
                det_id = "details"
                existing_ids = {t["task_id"] for t in tasks}
                while det_id in existing_ids:
                    det_id += "_1"

                followup_task: dict[str, Any] = {
                    "task_id": det_id,
                    "role": "query",
                    "step": len(tasks) + 1,
                    "tool": "hive_query",
                    "goal": "details",
                    "title": "补查各日网格明细",
                    "summary": "补查各日网格明细",
                    "question": str(need.get("question") or "补查同范围同窗口网格明细"),
                    "source_hint": "hive",
                    "evidence_key": "details",
                    "window_ref": _as_dict(need.get("window")),
                    "extra_params": {
                        "details_only": True,
                        "scope": _as_dict(need.get("scope")),
                        "days": int(need.get("days") or params.get("days") or 5),
                        "metric": str(need.get("metric") or params.get("metric") or "charge_load_kw"),
                    },
                    "depends_on": list(current_task.get("depends_on") or []),
                    "optional_depends_on": [],
                    "output_id": None,
                    "attempt": 1,
                    "status": "pending",
                    "inputs": {"scope": _as_dict(need.get("scope")), "window": _as_dict(need.get("window"))},
                }
                retry_task = {
                    **deepcopy(current_task),
                    "step": len(tasks) + 2,
                    "attempt": 2,
                    "status": "pending",
                    "title": "共同网格对比" if op_id == "period_compare" else current_task.get("title"),
                    "summary": "共同网格对比" if op_id == "period_compare" else current_task.get("summary"),
                    "depends_on": [*current_task.get("depends_on", []), det_id],
                    "params": {**params, "common_only": True},
                }
                params = dict(retry_task["params"])
                tasks.extend([followup_task, retry_task])
                emit_plan(tasks)

                det_rec = await _execute_query(followup_task)
                if det_rec.get("status") != "ok":
                    fail = _failure_finding(
                        retry_task,
                        "补查未能提供足够证据。" + str(det_rec.get("error") or ""),
                        "insufficient",
                    )
                    _mark(retry_task, "skipped", fail["error"])
                    if retry_task.get("output_id"):
                        _publish(retry_task, fail, _collect_relevant_evidence(retry_task, evidence_by_task, evidence_by_key, memory_manager, session_id))
                    return fail

                current_task = retry_task

            return _failure_finding(current_task, "分析重算次数已达上限。", "insufficient")

        done: dict[str, dict[str, Any]] = {}
        waiting: dict[str, dict[str, Any]] = {t["task_id"]: t for t in tasks}
        running: dict[asyncio.Task[Any], dict[str, Any]] = {}

        def _stop_task(task: dict[str, Any], reason: str, status: str = "unavailable", *, skipped: bool = True) -> dict[str, Any]:
            _mark(task, "skipped" if skipped else "failed", reason)
            fail = _failure_finding(task, reason, status)
            if task.get("output_id") and task["output_id"] not in outputs_by_id:
                rel = _collect_relevant_evidence(task, evidence_by_task, evidence_by_key, memory_manager, session_id)
                if task["role"] == "analysis":
                    _publish(task, fail, rel)
                else:
                    fake_ev = {
                        "evidence_id": f"{turn_id}.{task['task_id']}",
                        "task_id": task["task_id"],
                        "expected_source": task.get("source_hint") or "mysql",
                        "actual_source": "未执行",
                        "mode": "real",
                        "status": status,
                        "error": reason,
                        "rows": [],
                        "scope": _as_dict(_as_dict(task.get("extra_params")).get("scope")),
                        "window": _as_dict(task.get("window_ref")),
                        "coverage": {},
                    }
                    _publish(task, None, {task["task_id"]: fake_ev})
            return fail

        async def _run_task(task: dict[str, Any]) -> dict[str, Any]:
            # Check hard upstream dependencies
            for dep_id in task.get("depends_on") or []:
                dep_res = done.get(dep_id) or {}
                if dep_res.get("status") != "ok":
                    dep_status = str(dep_res.get("status") or "unavailable")
                    dep_err = str(dep_res.get("error") or "上游数据未就绪，已跳过下游计算。")
                    return _stop_task(task, dep_err, dep_status, skipped=True)
            try:
                if task["role"] == "analysis":
                    return await _execute_analysis(task)
                rec = await _execute_query(task)
                if task.get("output_id"):
                    _publish(task, None, {str(task.get("evidence_key") or task["task_id"]): rec})
                return rec
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unified dispatch task %s failed", task["task_id"])
                return _stop_task(
                    task,
                    f"{task.get('title') or task['task_id']}执行异常，请稍后重试。",
                    "unavailable",
                    skipped=False,
                )

        try:
            while waiting or running:
                for tid, task in list(waiting.items()):
                    all_deps = [*task.get("depends_on", []), *task.get("optional_depends_on", [])]
                    if all(dep in done for dep in all_deps):
                        running[asyncio.create_task(_run_task(task))] = waiting.pop(tid)

                if not running:
                    # Graceful isolation: NEVER raise RuntimeError and discard valid outputs!
                    for tid, task in list(waiting.items()):
                        waiting.pop(tid)
                        done[tid] = _stop_task(task, "上游任务依赖未满足，已跳过该分项。", "unavailable", skipped=True)
                    break

                rem = max(0.0, deadline - time.monotonic())
                if rem <= 0:
                    saw_timeout = True
                    break

                finished, _ = await asyncio.wait(
                    running.keys(),
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=rem,
                )
                if not finished:
                    saw_timeout = True
                    break
                for fut in finished:
                    task = running.pop(fut)
                    try:
                        done[task["task_id"]] = fut.result()
                    except asyncio.CancelledError:
                        done[task["task_id"]] = _stop_task(task, "任务已取消。", "unavailable", skipped=False)
                    except Exception:
                        logger.exception("Task future %s raised unexpected error", task["task_id"])
                        done[task["task_id"]] = _stop_task(task, "任务执行异常。", "unavailable", skipped=False)
        finally:
            for fut in running:
                fut.cancel()
            if running:
                await asyncio.gather(*running.keys(), return_exceptions=True)

        # Mark any remaining pending/running tasks as timed out without dropping already-verified outputs
        for task in tasks:
            if task.get("status") in ("pending", "running"):
                _stop_task(
                    task,
                    "本轮剩余时间不足，已停止未完成的任务。",
                    "unavailable",
                    skipped=task.get("status") == "pending",
                )

        ordered_outputs = _ordered_outputs()
        _sync_collector()

        # If the turn hit timeout and ZERO outputs succeeded, propagate TimeoutError so HTTP 504 / QUERY_TIMEOUT fires!
        if saw_timeout and not any(o.get("status") == "ok" for o in ordered_outputs):
            raise TimeoutError("turn deadline exceeded before any output verified")

        return {
            "tasks": tasks,
            "evidence_map": evidence_by_key,
            "evidence_records": evidence_records,
            "findings": findings_by_id,
            "outputs": ordered_outputs,
            "steps": steps,
            "trace": trace,
        }

    return dispatch_node


__all__ = ["approve_followup", "build_dispatch"]
