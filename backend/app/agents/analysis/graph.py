"""Analysis node inputs deliberately omit registry, tool configuration, credentials and SQL."""
from __future__ import annotations

import json
from typing import Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.analysis.methods import compute
from app.agents.llm import generate_json


class AnalysisState(TypedDict, total=False):
    question: str
    goal: str
    evidence: dict[str, Any]
    attempt: int
    method: str
    suggested_by: str
    finding: dict[str, Any]


async def choose_method(state: AnalysisState, config: RunnableConfig):
    # Only the explicit comparison or its stricter common-sample variant is allowed.
    goal = state["goal"]
    client = config["configurable"].get("llm_client")
    if client and client.is_configured and goal in ("compare", "common") and state["attempt"] == 1:
        payload = dict(question=state["question"], goal=goal,
                       evidence={k: e["coverage"] for k, e in state["evidence"].items()})
        try:
            suggestion = await generate_json(
                '选择负荷比较口径，只返回 {"method":"compare"或"common","need_data":"details"或null}。'
                'compare 比较各日有效观测总和。只有要求固定样本、控制缺测或判断其影响才选 common，'
                'common 缺少网格明细时请求 details。禁止查询数据、输出 SQL 或计算数值。',
                json.dumps(payload, ensure_ascii=False), client=client, max_tokens=160, purpose="analysis")
        except Exception:
            suggestion = None
        if isinstance(suggestion, dict) and suggestion.get("method") in ("common", "compare"):
            wants_common = suggestion["method"] == "common" or suggestion.get("need_data") == "details"
            if goal == "common" or wants_common and any(k in state["question"] for k in (
                    "样本", "缺测", "影响", "缺失", "可比", "同一批", "固定", "剔除")):
                return {"method": "common", "suggested_by": "llm"}
            if suggestion["method"] == goal:
                return {"method": goal, "suggested_by": "llm"}
    return {"method": goal, "suggested_by": "template"}


def calculate(state: AnalysisState):
    evidence = state["evidence"]
    goal = state["method"]
    refs = [e["evidence_id"] for e in evidence.values()]
    if goal == "common" and "details" not in evidence:
        latest = evidence.get("latest") or evidence["history"]
        return {"finding": dict(method=goal, evidence_ids=refs, status="insufficient",
                                need_data=dict(goal="details", scope=latest["scope"], window=latest["window"]),
                                error="需要同一范围与窗口的网格级有效记录。")}
    try:
        result = compute(goal, evidence)
    except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "证据字段不足，无法复算该结果。"
        return {"finding": dict(method=goal, evidence_ids=refs, status="insufficient", error=detail)}
    return {"finding": dict(**result, evidence_ids=refs, status="ok")}


def build_analysis_graph():
    graph = StateGraph(AnalysisState)
    graph.add_node("choose_method", choose_method)
    graph.add_node("calculate", calculate)
    graph.add_edge(START, "choose_method")
    graph.add_edge("choose_method", "calculate")
    graph.add_edge("calculate", END)
    return graph.compile(checkpointer=False, name="analysis_agent")
