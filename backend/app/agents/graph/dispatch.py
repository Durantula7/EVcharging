"""Run validated DAG nodes as independent LangGraph invocations, publish only accepted outputs."""
from __future__ import annotations

import asyncio
import logging
import time
from copy import deepcopy

from langchain_core.runnables import RunnableConfig

from app.agents.analysis.graph import build_analysis_graph
from app.agents.graph.events import emit_output, emit_plan, emit_step, emit_trace, upsert_step
from app.agents.graph.report import accept_output, finish_plan
from app.agents.graph.state import TurnState
from app.agents.llm import turn_usage
from app.agents.query.graph import build_query_graph

logger = logging.getLogger(__name__)


def approve_details(need, evidence, seen, remaining):
    """One business follow-up at most, independent from SQL syntax repair."""
    anchor = evidence.get("latest") or evidence.get("history") or {}
    if (seen or remaining <= 0 or "details" in evidence or need.get("goal") != "details"
            or set(need) != {"goal", "scope", "window"} or anchor.get("status") != "ok"
            or anchor["scope"] != need["scope"] or anchor["window"] != need["window"]):
        return False
    seen.add("details")
    return True


def _relevant(task, evidence):
    keys = {"risk": ("latest", "forecast"), "current": ("latest",), "curve": ("curve",),
            "compare": ("latest", "history"), "common": ("latest", "history", "details")}
    return {k: evidence[k] for k in keys[task["goal"]] if k in evidence}


def _failure(reason, status="unavailable"):
    return dict(status=status, error=reason)


def build_dispatch():
    query = build_query_graph()
    analysis = build_analysis_graph()

    async def dispatch(state: TurnState, config: RunnableConfig):
        cfg = config["configurable"]
        tasks = deepcopy(state["tasks"])
        steps = list(state.get("steps") or [])
        trace, evidence, outputs, findings = [], {}, {}, {}
        request = state["window_request"]
        cached = state["parent_snapshot"].get("window_evidence", {}) if request["reuse"] else {}
        if cached and cached.get("history", {}).get("coverage", {}).get("days") != request["days"] + 1:
            cached = {"latest": cached["latest"]} if "latest" in cached else {}
        limit = asyncio.Semaphore(max(1, min(4, cfg["settings"].chat_max_concurrency)))
        deadline = cfg["deadline"] - .05
        approved = set()
        started = {}
        client = cfg.get("llm_client")
        query_config = {"configurable": {k: cfg.get(k) for k in ("ports", "tools", "deadline", "settings")}}

        def progress(task, status, detail="", *, verify=False, tags=None):
            nonlocal steps
            key = (task["task_id"], task["attempt"])
            if status == "running":
                started[key] = time.monotonic()
            step = emit_step("verify" if verify else "query" if task["role"] == "query" else "analyze",
                             status, title="分项核验" if verify else task["summary"],
                             task_id=task["task_id"], role="main" if verify else task["role"],
                             attempt=task["attempt"], detail=detail,
                             elapsed_ms=(time.monotonic() - started.get(key, time.monotonic())) * 1000
                             if status != "running" and not verify and key in started else 0,
                             tags=tags or [task["tool"]])
            steps = upsert_step(steps, step)

        def mark(task, status, detail="", **kwargs):
            task["status"] = status
            progress(task, status if status != "empty" else "ok", detail, **kwargs)
            emit_plan(tasks)

        async def read(task):
            goal = task["goal"]
            if goal in cached and goal in ("latest", "history", "details") and cached[goal]["status"] == "ok":
                record = deepcopy(cached[goal])
                record["trace"].update(status="skipped", summary="复用父轮已校验证据，未读取数据源", elapsed_ms=0)
                mark(task, "skipped", "复用父轮已校验证据", tags=["复用证据"])
            else:
                if goal in ("history", "details", "forecast") and "window" not in task["inputs"]:
                    task["inputs"]["window"] = evidence["latest"]["window"]
                async with limit:
                    mark(task, "running", "正在读取指定范围")
                    result = await query.ainvoke(dict(query_task=deepcopy(task), turn_id=state["turn_id"],
                                                       mode=state["mode"]), config=query_config)
                record = result["task_result"]
                mark(task, record["trace"]["status"], record["trace"]["summary"])
            evidence[goal] = record
            trace.append(record["trace"])
            emit_trace(record["trace"])
            return record

        def publish(task, finding):
            relevant = _relevant(task, evidence)
            offline = not client or not client.is_configured or bool((turn_usage.get() or {}).get("probe_failed"))
            output = accept_output(task, finding, relevant, offline=offline)
            progress(task, "ok" if output["status"] == "ok" else "failed",
                     output["checks"][-1]["detail"], verify=True, tags=[task["summary"]])
            outputs[task["output_id"]] = output
            findings[task["output_id"]] = finding
            emit_output(output)

        async def analyze(task):
            current = task
            if task["goal"] == "common" and "details" in cached and cached["details"]["status"] == "ok":
                evidence["details"] = deepcopy(cached["details"])
                evidence["details"]["trace"].update(status="skipped", elapsed_ms=0, summary="复用父轮网格明细")
                trace.append(evidence["details"]["trace"])
                emit_trace(trace[-1])
            for attempt in (1, 2):
                mark(current, "running", "按已获准证据计算")
                relevant = _relevant(current, evidence)
                clean = {key: {k: e[k] for k in ("evidence_id", "scope", "window", "unit", "coverage", "rows")}
                         for key, e in relevant.items()}
                analyzed = await analysis.ainvoke(dict(question=state["message"], goal=current["goal"],
                                                       attempt=attempt, evidence=clean),
                                                  config={"configurable": {"llm_client": client}})
                finding = analyzed["finding"]
                need = finding.get("need_data")
                if need and cfg["settings"].chat_rollout != "full":
                    finding["error"] = "当前环境未开放明细补查，无法核实共同网格。"
                    need = None
                if not need or not approve_details(need, evidence, approved, deadline - time.monotonic()):
                    mark(current, "ok" if finding["status"] == "ok" else "failed",
                         finding.get("error", "证据充分，已完成计算"),
                         tags=["模型选取口径" if analyzed["suggested_by"] == "llm" else "受控计算"])
                    publish(current, finding)
                    return finding
                mark(task, "skipped", "缺少网格明细，已批准一次同窗口补查", tags=["申请补查"])
                key = "details"
                while key in {t["task_id"] for t in tasks}:
                    key += "_1"
                extra = dict(task_id=key, role="query", tool="hive_query", goal="details", status="pending",
                             output_id=None, summary="补查各日网格明细", inputs=deepcopy(task["inputs"]), attempt=1,
                             step=len(tasks) + 1, depends_on=[next(t["task_id"] for t in tasks if t["goal"] == "history")])
                current = dict(task, goal="common", step=len(tasks) + 2, attempt=2, status="pending",
                               depends_on=[*task["depends_on"], key], summary="共同网格对比")
                tasks.extend((extra, current))
                emit_plan(tasks)
                detail_result = await read(extra)
                if detail_result["status"] != "ok":
                    finding = _failure("补查未能提供足够证据。" + detail_result["error"], "insufficient")
                    mark(current, "skipped", finding["error"])
                    publish(current, finding)
                    return finding

        done = {}
        waiting = {task["task_id"]: task for task in tasks}
        running = {}

        def stop(task, failed, *, skipped=True):
            mark(task, "skipped" if skipped else "failed", failed["error"])
            if task["output_id"] and task["output_id"] not in outputs:
                publish(task, failed)
            return failed

        async def run(task):
            upstream = [done[dep] for dep in task["depends_on"]]
            problem = next((e for e in upstream if e["status"] != "ok"), None)
            if problem:
                return stop(task, _failure(problem["error"], problem["status"]))
            try:
                if task["role"] == "analysis":
                    return await analyze(task)
                record = await read(task)
                if task["goal"] == "curve":
                    publish(task, dict(method="curve", status=record["status"], error=record["error"],
                                       evidence_ids=[record["evidence_id"]], facts={}, rows=record["rows"]))
                return record
            except Exception:
                logger.exception("P2 task %s failed", task["task_id"])
                return stop(task, _failure(f"{task['summary']}未完成，请检查数据源或缩小范围。"), skipped=False)

        try:
            while waiting or running:
                for key, task in list(waiting.items()):
                    if all(dep in done for dep in task["depends_on"]):
                        running[asyncio.create_task(run(task))] = waiting.pop(key)
                if not running:
                    raise RuntimeError("任务依赖未满足")
                finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED,
                                                 timeout=max(0, deadline - time.monotonic()))
                if not finished:
                    break
                for future in finished:
                    task = running.pop(future)
                    done[task["task_id"]] = future.result()
        finally:
            for future in running:
                future.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
        if waiting or running:
            for task in tasks:
                if task["status"] in ("pending", "running"):
                    stop(task, _failure("本轮剩余时间不足，已停止未完成的任务。"), skipped=task["status"] == "pending")
        steps = upsert_step(steps, emit_step("present", "ok", title="汇总结果",
                                             detail=f"已逐项核验 {len(outputs)} 项结果"))
        return finish_plan(state, tasks, evidence, findings, outputs, steps, trace)

    return dispatch
