"""Base contracts, result dataclass, and helpers for L3/L4 analysis playbooks (Owned by Role C)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import math
from abc import ABC, abstractmethod
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any, TypeVar

from app.agents.chart import build_table_and_spec
from app.agents.lexicon import ExtractedSlots
from app.agents.tools import BaseAgentTool, build_default_tool_registry
from app.data_sources.ports import DataSourcePorts

_T = TypeVar("_T")


def run_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    """Execute an async coroutine safely from synchronous callers."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def safe_int(val: Any) -> int | None:
    f = safe_float(val)
    if f is None:
        return None
    return int(round(f))


def resolve_tools(
    ports: DataSourcePorts | None = None,
    tools: dict[str, BaseAgentTool] | None = None,
) -> dict[str, BaseAgentTool]:
    if tools is not None:
        return tools
    return build_default_tool_registry(ports=ports)


def make_source_item(
    name: str,
    *,
    source_type: str = "mysql",
    data_time: str | None = None,
    mode: str = "real",
) -> dict[str, Any]:
    return {
        "name": name,
        "source_type": source_type,
        "data_time": data_time,
        "mode": mode,
    }


@dataclass
class PlaybookResult:
    """Structured output returned by every L3/L4 multi-step analysis playbook."""

    playbook_id: str
    title: str
    answer: str
    facts: dict[str, Any] = field(default_factory=dict)
    table: dict[str, Any] = field(default_factory=dict)
    chart_spec: dict[str, Any] = field(default_factory=dict)
    semantic: dict[str, Any] = field(default_factory=dict)
    plan: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    link: dict[str, Any] | None = None
    sql: str | None = None
    follow_up_questions: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    status: str = "ok"
    mode: str = "real"


class BasePlaybook(ABC):
    """Abstract contract for L3/L4 multi-step analytical playbooks."""

    playbook_id: str
    title: str
    description: str
    trigger_examples: tuple[str, ...]

    @abstractmethod
    def matches(
        self,
        question: str,
        slots: ExtractedSlots | None = None,
        context: dict[str, Any] | None = None,
    ) -> float:
        """Return match confidence score in [0.0, 1.0]."""

    @abstractmethod
    async def arun(
        self,
        question: str,
        slots: ExtractedSlots | None = None,
        context: dict[str, Any] | None = None,
        *,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
    ) -> PlaybookResult:
        """Execute multi-step playbook asynchronously."""

    def run(
        self,
        question: str,
        slots: ExtractedSlots | None = None,
        context: dict[str, Any] | None = None,
        *,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
    ) -> PlaybookResult:
        """Synchronous wrapper for `arun`."""
        return run_sync(self.arun(question, slots, context, ports=ports, tools=tools))


def build_unavailable_playbook_result(
    *,
    playbook_id: str,
    title: str,
    reason: str,
    plan: list[dict[str, Any]],
    trace: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    semantic: dict[str, Any],
    sql: str | None = None,
    checks: list[dict[str, Any]] | None = None,
    status: str = "unavailable",
    follow_up_questions: list[str] | None = None,
) -> PlaybookResult:
    empty_table, empty_spec = build_table_and_spec([], title=title, mark_hint="table")
    return PlaybookResult(
        playbook_id=playbook_id,
        title=title,
        answer=f"数据源当前不可用，无法完成「{title}」分析：{reason}。请检查只读数据库或流式服务连接后重试。",
        facts={"available": False, "reason": reason},
        table=empty_table,
        chart_spec=empty_spec,
        semantic=semantic,
        plan=plan,
        trace=trace,
        sources=sources,
        link=None,
        sql=sql,
        follow_up_questions=follow_up_questions or [],
        checks=checks or [{"name": "datasource_available", "passed": False, "detail": reason}],
        status=status,
        mode="real",
    )


__all__ = [
    "BasePlaybook",
    "PlaybookResult",
    "build_unavailable_playbook_result",
    "make_source_item",
    "resolve_tools",
    "run_sync",
    "safe_float",
    "safe_int",
]
