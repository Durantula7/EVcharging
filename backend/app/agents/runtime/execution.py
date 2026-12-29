"""Every tool sees a turn-bound port facade. No connection or ACL is a tool argument."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.guard import validate_sql_ast
from app.agents.semantic.catalog import WHITELIST_TABLES

Source = Literal["mysql", "hive", "hbase", "realtime", "forecast"]
ALL_SOURCES = frozenset(("mysql", "hive", "hbase", "realtime", "forecast"))
BUSINESS_TOOLS = frozenset(("compare_realtime_load", "analyze_forecast_risk",
                           "diagnose_fault_window", "analyze_supply_gap", "analyze_curve"))
ALL_TOOLS = BUSINESS_TOOLS | {"query_data"}
logger = logging.getLogger(__name__)


class ClosedInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class SourceConstraint(ClosedInput):
    required: Source | None = None
    exclude: list[Source] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def validate_conflicts(self):
        if self.required in self.exclude:
            raise ValueError("指定来源与排除来源冲突")
        return self

    def allowed(self) -> frozenset[str]:
        return (frozenset([self.required]) if self.required else ALL_SOURCES) - set(self.exclude)


class Reference(ClosedInput):
    result_id: str = Field(min_length=1, max_length=128)
    use: Literal["ordered_entities", "window", "curve", "facts"] = "facts"


class Requirement(ClosedInput):
    id: str = Field(min_length=1, max_length=48)
    text: str = Field(min_length=1, max_length=250)


class Scope(ClosedInput):
    district: str = Field(default="", max_length=40)
    street: str = Field(default="", max_length=64)
    grid_id: str = Field(default="", max_length=40)
    date: str | None = Field(None, max_length=10)
    date_range: list[str] | None = Field(None, min_length=2, max_length=2)
    slot: int | None = Field(None, ge=1, le=96)
    slot_window: list[int] | None = Field(None, min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_windows(self):
        if self.slot_window and not 1 <= self.slot_window[0] <= self.slot_window[1] <= 96:
            raise ValueError("时段范围不正确")
        if self.slot and self.slot_window or self.date and self.date_range:
            raise ValueError("单点与区间不能同时指定")
        return self


class DataRequest(ClosedInput):
    objective: str = Field(min_length=1, max_length=1000)
    scope: Scope = Field(default_factory=Scope)
    source: SourceConstraint = Field(default_factory=SourceConstraint)
    requirements: list[Requirement] = Field(default_factory=list, max_length=12)
    references: list[Reference] = Field(default_factory=list, max_length=10)


@dataclass(frozen=True)
class Access:
    """Local installation is the trust boundary. Session IDs are not user identities."""
    session_id: str
    turn_id: str
    sources: frozenset[str] = ALL_SOURCES
    tables: frozenset[str] = WHITELIST_TABLES
    tools: frozenset[str] = ALL_TOOLS


def new_id() -> str:
    return uuid4().hex[:16]


@dataclass
class Budget:
    policy: Access
    settings: Any
    usage: dict
    deadline: float
    sql: dict = field(default_factory=dict)
    windows: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)
    read_locks: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    attempts: int = 0
    main_attempts: int = 0
    cancelled: bool = False

    def __post_init__(self):
        self.sql.setdefault("remaining", self.settings.chat_sql_budget)
        self.semaphore = asyncio.Semaphore(self.settings.chat_max_concurrency)

    def check(self):
        if self.cancelled:
            raise asyncio.CancelledError()
        if self.deadline <= time.monotonic():
            raise TimeoutError()

    def reserve_tool(self, name: str):
        self.check()
        if name not in self.policy.tools or name not in ALL_TOOLS:
            raise PermissionError("工具未获授权。")
        if self.usage["tool_calls"] >= self.settings.chat_max_tool_calls:
            raise PermissionError("本轮工具调用额度已用完。")
        self.usage["tool_calls"] += 1

    def reserve_model(self, main: bool) -> bool:
        self.check()
        if self.attempts >= self.settings.chat_max_model_calls - int(not main):
            return False
        if main and self.main_attempts >= self.settings.chat_max_decisions:
            return False
        self.main_attempts += int(main)
        self.attempts += 1
        return True


class AuthorizedPorts:
    """Check access even on hits and coalesce identical reads within a turn."""

    def __init__(self, ports, budget: Budget, source: SourceConstraint, call_id: str, *, read=True):
        self._ports = ports
        self.mode = getattr(ports, "mode", "real")
        self.sources = getattr(ports, "sources", ())
        self._budget = budget
        self._allowed = budget.policy.sources & source.allowed() if read else frozenset()
        self.call_id = call_id
        self.attempts = 0
        self.tables_read = set()
        self.sources_read = set()

    async def _read(self, source, method, *args, **kwargs):
        b = self._budget
        b.check()
        if source not in self._allowed or source not in ALL_SOURCES:
            logger.info("p2 denied call=%s source=%s", self.call_id, source)
            raise PermissionError("当前任务不允许读取该来源。")
        self.sources_read.add(source)
        # Strip dynamic timeout_s from dedup key so shrinking turn budget does not bypass
        # in-turn caching or failure memoization (limit and engine remain part of the key).
        key_kwargs = {k: v for k, v in kwargs.items() if k != "timeout_s"}
        key = json.dumps([method, args, key_kwargs], sort_keys=True, default=str, ensure_ascii=False)
        async with b.read_locks.setdefault(key, asyncio.Lock()):
            b.check()
            if key in b.cache:
                return deepcopy(b.cache[key])
            if key in b.failures:
                # The failure is scoped to this turn. Rephrasing may not retry a timed-out read.
                raise b.failures[key]
            try:
                return await self._perform(key, source, method, *args, **kwargs)
            except Exception as exc:
                b.failures[key] = exc
                raise

    async def _perform(self, key, source, method, *args, **kwargs):
        b = self._budget
        start = time.monotonic()
        if source == "hive":
            hive_cap = max(1.0, min(60.0, float(getattr(b.settings, "hive_query_timeout_sec", 30) or 30)))
            req_timeout = kwargs.get("timeout_s")
            read_cap = min(hive_cap, float(req_timeout)) if isinstance(req_timeout, (int, float)) and req_timeout > 0 else hive_cap
        else:
            read_cap = 10.0
        async with b.semaphore:
            b.check()
            if b.usage["reads"] >= b.settings.chat_max_reads:
                raise PermissionError("本轮数据读取预算已用完。")
            b.usage["reads"] += 1
            self.attempts += 1
            try:
                async with asyncio.timeout_at(min(start + read_cap, b.deadline)):
                    response = await getattr(self._ports, method)(*args, **kwargs)
                b.check()
                if len(response.get("rows", ())) > 500:
                    raise ValueError("数据源返回超出 500 行，无法核实完整性。")
                b.cache[key] = deepcopy(response)
                return response
            finally:
                logger.info("p2 read turn=%s call=%s source=%s method=%s elapsed_ms=%.1f",
                            b.policy.turn_id, self.call_id, source, method, 1000*(time.monotonic()-start))

    async def select(self, engine, sql, params=(), *, timeout_s=10, limit=500):
        if engine not in {"mysql", "hive"} or not 1 <= limit <= 500:
            raise PermissionError("不支持的查询来源或规模。")
        guard = validate_sql_ast(sql, max_limit=limit)
        if not guard.allowed or not set(guard.tables) <= self._budget.policy.tables:
            raise PermissionError("查询未通过只读访问校验。")
        self.tables_read.update(guard.tables)
        cap = (
            max(1, min(60, int(getattr(self._budget.settings, "hive_query_timeout_sec", 30) or 30)))
            if engine == "hive"
            else 10
        )
        return await self._read(engine, "select", engine, guard.rewritten_sql, params,
                                timeout_s=min(max(1, int(timeout_s)), cap), limit=limit)

    async def grid_get(self, grid_id):
        return await self._read("hbase", "grid_get", grid_id)

    async def street_scan(self, district, street, date, *, daily=False):
        return await self._read("hbase", "street_scan", district, street, date, daily=daily)

    async def realtime_read(self, kind, filters=None):
        return await self._read("realtime", "realtime_read", kind, filters)

    async def forecast_read(self, kind, filters=None):
        return await self._read("forecast", "forecast_read", kind, filters)
