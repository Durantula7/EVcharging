"""Execute one ready queue. The main model alone decides whether to schedule another."""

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
from app.agents.graph.report import verified_active_state, verify_and_build_output
from app.agents.graph.state import TurnState
from app.agents.llm import turn_usage
from app.agents.query.graph import build_unified_query_graph

logger = logging.getLogger(__name__)


def _as_dict(val: Any) -> dict[str, Any]:
    return dict(val) if isinstance(val, dict) else {}


def _matches_scope(request: Any, scope: dict[str, Any]) -> bool:
    if isinstance(request, str):
        # A dimension name can refer to an explicit upstream entity at that grain.
        level = next((k for k in ("grid_id", "street", "district") if scope.get(k)), "city")
        return request in (level, scope.get(level))
    return request == scope


def _check_conditions(rec: dict[str, Any], task: dict[str, Any]) -> None:
    params = {**_as_dict(task.get("params")), **_as_dict(task.get("extra_params")), **_as_dict(task.get("query_spec"))}
    scope = rec.get("scope") or {}
    window = rec.get("window") or {}
    requested = {**_as_dict(task.get("window_ref")), **params}
    if task.get("role") == "analysis" and params.get("metric") and params["metric"] != rec.get("metric"):
        raise ValueError("分析指标与引用的证据不一致。")
    if "scope" in params and not _matches_scope(params["scope"], scope):
        raise ValueError("引用与查询范围不一致。")
    for key in ("district", "street", "grid_id", "slot", "date"):
        if key in requested and requested[key] != {**scope, **window}.get(key):
            raise ValueError("引用与指定范围或窗口不一致。")


def _check_reference(rec: dict[str, Any], task: dict[str, Any], cfg: dict[str, Any]) -> None:
    if not rec or rec.get("status") != "ok" or not rec.get("rows"):
        raise ValueError("指定的证据不可用，未改用其他来源。")
    if rec.get("mode") == "placeholder" or rec.get("window", {}).get("stale"):
        raise ValueError("指定证据已过期或为占位数据。")
    if cfg.get("mode") == "strict" and rec.get("strategy") == "model_sql":
        raise ValueError("严格模式不复用模型 SQL 的结果。")
    if rec.get("version") != _version(cfg):
        raise ValueError("数据来源或版本已变更，请重新查询。")
    _check_conditions(rec, task)
    params = {**_as_dict(task.get("extra_params")), **_as_dict(task.get("query_spec"))}
    if task.get("role") == "query" and task.get("reuse_evidence_id"):
        if task["evidence_key"] != rec.get("_evidence_key"):
            raise ValueError("引用与目标证据粒度不一致。")
        source = params.get("source") or task.get("source_hint")
        if source not in (None, "auto", rec.get("expected_source")):
            raise ValueError("引用与指定数据源不一致。")
        if params.get("metric") and params["metric"] != rec.get("metric"):
            raise ValueError("引用与目标指标不一致。")
        if params.get("days") and params["days"] + 1 != (rec.get("coverage") or {}).get("days"):
            raise ValueError("引用的天数与目标不一致。")
        spec = (rec.get("semantic") or {}).get("query_spec") or {}
        for key in ("group_by", "direction", "top_n", "threshold", "op", "date_range", "street_keys",
                    "intent", "compare_districts", "count_of"):
            if key in params and params[key] != spec.get(key):
                raise ValueError("引用的查询条件不一致。")


def _version(cfg: dict[str, Any]) -> str:
    ports = cfg.get("ports")
    return "|".join([str(getattr(ports, "mode", "real")), ",".join(sorted(getattr(ports, "sources", ()))),
                     str(getattr(ports, "data_version", "") or getattr(ports, "version", "") or getattr(ports, "scenario", ""))])


def _observation(batch, records, outputs, findings):
    """Bound the feedback to facts, provenance, coverage and gaps. Never expose raw tool state."""
    keys = ("task_id", "evidence_id", "_evidence_key", "actual_source", "mode", "scope", "window", "metric",
            "unit", "coverage", "status", "error")
    return {
        "batch_id": batch[0]["batch_id"],
        "evidence": [{k: r[k] for k in keys if k in r} for r in records],
        "outputs": [
            {**{k: o[k] for k in ("output_id", "status", "answer", "limitations", "evidence_ids")},
             "facts": {k: v for k, v in o["facts"].items()
                       if not isinstance(v, dict) and (not isinstance(v, list) or len(v) <= 7)},
             "need_data": (findings.get(o["output_id"]) or {}).get("need_data")}
            for o in outputs
        ],
    }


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
        batch = tasks[-len(state["batch"]):]
        for item in batch:
            item.setdefault("batch_id", 1)
        steps = list(state.get("steps") or [])
        session_id = str(state.get("session_id") or "")
        turn_id = str(state.get("turn_id") or "")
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
                for k in ("ports", "tools", "deadline", "settings", "llm_client", "street_cache", "mode", "sql_budget")
                if k in cfg
            }
        }

        evidence_by_task: dict[str, dict[str, Any]] = {}
        evidence_records = list(state.get("evidence_records") or [])
        previous = {e["evidence_id"]: e for e in evidence_records}
        outputs_by_id = {o["output_id"]: o for o in state.get("outputs") or []}
        findings_by_id = dict(state.get("findings") or {})
        trace = list(state.get("trace") or [])

        def _relevant(task):
            relevant = {}
            for dep in [*task["depends_on"], *task["optional_depends_on"]]:
                ev = evidence_by_task.get(dep)
                if ev and ev.get("status") == "ok":
                    if task["role"] == "analysis":
                        _check_conditions(ev, task)
                    key = ev["_evidence_key"]
                    if key in relevant:
                        raise ValueError("多个上游证据重名，请分别计算。")
                    relevant[key] = ev
            for eid in [*task["input_refs"], *task["reuse_evidence_ids"]]:
                rec = previous.get(eid) if eid in task["input_refs"] else memory_manager.get_evidence(session_id, eid)
                _check_reference(rec, task, cfg)
                key = rec["_evidence_key"]
                if key in relevant and relevant[key]["evidence_id"] != eid:
                    raise ValueError("所引用的证据存在歧义。")
                relevant[key] = rec
            return relevant

        started: dict[tuple[str, int], float] = {}

        def _sync_collector() -> None:
            if collector is None:
                return
            ordered = _ordered_outputs()
            collector["tasks"] = deepcopy(tasks)
            collector["outputs"] = ordered
            if ordered:
                collector["active_state"] = verified_active_state({**state, "outputs": ordered,
                                                                     "evidence_records": evidence_records})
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
            engine = str(task.get("engine") or "") or None
            step_tags = tags
            if step_tags is None:
                step_tags = [str(task.get("tool") or task["role"])]
                if engine:
                    step_tags.append(f"引擎: {engine}")
            step = emit_step(
                stage,
                status,
                elapsed_ms=elapsed_ms,
                title="分项核验" if verify else str(task.get("title") or task.get("summary") or task["task_id"]),
                detail=detail,
                tags=step_tags,
                task_id=str(task["task_id"]),
                batch_id=task["batch_id"],
                role="main" if verify else str(task["role"]),
                attempt=int(task.get("attempt") or 1),
                engine=engine,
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
            if output["status"] == "ok":
                emit_output(output)
            _sync_collector()
            return output

        async def _execute_query(task: dict[str, Any]) -> dict[str, Any]:
            nonlocal steps
            ev_key = str(task.get("evidence_key") or task["task_id"])
            reuse_id = task.get("reuse_evidence_id")

            deps = _relevant(task)
            win_ref = deepcopy(task.get("window_ref"))
            extra_params = deepcopy(_as_dict(task.get("extra_params")))
            if task.get("goal") in ("history", "details", "forecast"):
                for ev in deps.values():
                    win = ev.get("window") or {}
                    if not win.get("slot") or not win.get("date"):
                        raise ValueError("缺少明确的窗口证据。")
                    if win_ref and any(win.get(k) != win_ref[k] for k in ("slot", "date") if k in win_ref):
                        raise ValueError("引用的时间窗口不一致。")
                    if "scope" in extra_params and not _matches_scope(extra_params["scope"], ev["scope"]):
                        raise ValueError("引用的查询范围不一致。")
                    if task["goal"] == "details" and ev["_evidence_key"] == "history":
                        observed_days = (ev.get("coverage") or {}).get("days")
                        if not observed_days or observed_days < 2:
                            raise ValueError("同期证据缺少可比日期。")
                        if extra_params.setdefault("days", observed_days - 1) != observed_days - 1:
                            raise ValueError("所请求的明细天数与引用的同期汇总不一致。")
                    win_ref = win
                    extra_params["scope"] = ev["scope"]
                    if task["goal"] != "forecast" and ev.get("metric"):
                        extra_params.setdefault("metric", ev["metric"])
                if not win_ref or (task["goal"] == "forecast" and not deps):
                    raise ValueError("缺少显式引用的时间锚点。")
            if reuse_id:
                rec = memory_manager.get_evidence(session_id, str(reuse_id)) or {}
                _check_reference(rec, {**task, "window_ref": win_ref, "extra_params": extra_params}, cfg)
                rec_trace = {**rec.get("trace", {}), "task_id": task["task_id"], "batch_id": task["batch_id"],
                             "step": task["step"], "status": "skipped", "elapsed_ms": 0,
                             "summary": "复用本会话已核验证据"}
                reused_engine = rec.get("engine") or rec_trace.get("engine")
                if reused_engine:
                    rec_trace["engine"] = reused_engine
                    task["engine"] = reused_engine
                task["tool"] = rec_trace.get("tool") or task.get("tool") or "hive_query"
                evidence_by_task[task["task_id"]] = rec
                trace.append(rec_trace)
                emit_trace(rec_trace)
                _mark(task, "skipped", "复用本会话已核验证据")
                return rec

            if win_ref:
                task.setdefault("inputs", {})["window"] = win_ref

            q_input = {
                "task_id": str(task["task_id"]),
                "question": str(task.get("question") or ""),
                "original_question": task.get("original_question") or state["message"],
                "query_spec": task.get("query_spec"),
                "sibling_districts": [(t.get("query_spec") or {}).get("district") for t in batch
                                      if t["role"] == "query" and (t.get("query_spec") or {}).get("district")],
                "input_refs": task.get("input_refs") or [],
                "batch_id": task.get("batch_id", 1),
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
            if rec_trace:
                task["tool"] = rec_trace["tool"]
                if rec_trace.get("engine"):
                    task["engine"] = rec_trace["engine"]
                rec_trace["batch_id"] = task.get("batch_id", 1)
                rec["trace"] = rec_trace
            t_status = str(rec_trace.get("status") or ("ok" if rec.get("status") == "ok" else "failed"))
            _mark(task, t_status, str(rec_trace.get("summary") or rec.get("error") or "查询完成"))

            evidence_by_task[task["task_id"]] = rec
            rec["version"] = _version(cfg)
            evidence_records.append(rec)
            if rec_trace:
                trace.append(rec_trace)
                emit_trace(rec_trace)
            _sync_collector()
            return rec

        async def _execute_analysis(task: dict[str, Any]) -> dict[str, Any]:
            relevant = _relevant(task)
            _mark(task, "running", "根据指定证据计算")
            async with sem:
                result = await analysis_graph.ainvoke({
                    "question": task.get("question") or task.get("title") or "",
                    "operator_id": task["operator_id"], "params": task["params"],
                    "evidence": sanitize_evidence_map(relevant),
                }, config={"configurable": {}})
            finding = result["finding"]
            _mark(task, "ok" if finding["status"] == "ok" else "failed", finding.get("error") or "计算完成")
            if task["output_id"]:
                _publish(task, finding, relevant)
            return finding

        done: dict[str, dict[str, Any]] = {}
        waiting: dict[str, dict[str, Any]] = {t["task_id"]: t for t in batch}
        running: dict[asyncio.Task[Any], dict[str, Any]] = {}

        def _stop_task(task: dict[str, Any], reason: str, status: str = "unavailable", *, skipped: bool = True) -> dict[str, Any]:
            _mark(task, "skipped" if skipped else "failed", reason)
            fail = _failure_finding(task, reason, status)
            if task.get("output_id") and task["output_id"] not in outputs_by_id:
                rel = {evidence_by_task[k]["_evidence_key"]: evidence_by_task[k]
                       for k in task["depends_on"] if k in evidence_by_task}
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
            except ValueError as exc:
                return _stop_task(task, str(exc), "insufficient", skipped=False)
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
                    if len(running) < max(1, min(4, max_conc)) and all(dep in done for dep in all_deps):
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
        for task in batch:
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

        records = [evidence_by_task[t["task_id"]] for t in batch if t["task_id"] in evidence_by_task]
        cards = [outputs_by_id[t["output_id"]] for t in batch if t["output_id"] in outputs_by_id]
        observation = _observation(batch, records, cards, findings_by_id)
        complete = bool(cards) and all(
            card["status"] == "ok" and not card["facts"].get("missing_days")
            and not card["facts"].get("shortfall") and not card["window"].get("stale")
            and not any(not check["passed"] for check in card["checks"])
            and not any("缺测" in note or "缺失" in note or "不足" in note for note in card["limitations"])
            for card in ordered_outputs
        ) and all(t["status"] == "ok" or t["status"] == "skipped" and t.get("reuse_evidence_id") for t in tasks)
        should_finish = state.get("used_fallback_planner") or state.get("return_direct") and complete
        exhausted = state.get("decisions", 1) >= getattr(settings, "chat_max_decisions", 3) or deadline <= time.monotonic()
        return {
            "tasks": tasks, "batch": [],
            "observations": [*state.get("observations", []), observation],
            "return_direct": bool(should_finish or exhausted),
            "limit_reason": "本轮决策额度或处理时间已用完，以下仅列出已核验结果。" if exhausted and not should_finish else "",
            "evidence_records": evidence_records,
            "findings": findings_by_id,
            "outputs": ordered_outputs,
            "steps": steps,
            "trace": trace,
        }

    return dispatch_node


__all__ = ["build_dispatch"]
