"""Every tool sees a turn-bound port facade. No connection or ACL is a tool argument."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cached_property
from inspect import signature
import json
import logging
import math
from threading import Lock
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
    preferred: Source | None = None
    exclude: list[Source] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def validate_conflicts(self):
        if self.required in self.exclude:
            raise ValueError("指定来源与排除来源冲突")
        if self.preferred in self.exclude or self.required:
            self.preferred = None
        return self

    def allowed(self) -> frozenset[str]:
        excluded = set(self.exclude)
        if "mysql" in excluded:
            # Both service channels read MySQL under their own logical labels.
            excluded.update(("realtime", "forecast"))
        return (frozenset([self.required]) if self.required else ALL_SOURCES) - excluded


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


def sql_timeout(engine: str, settings: Any, requested: float | None = None) -> float:
    """Apply the engine cap within the caller's remaining time budget."""
    cap = float(getattr(settings, "hive_query_timeout_sec", 30)) if engine == "hive" else 10.0
    seconds = cap if requested is None else float(requested)
    if not math.isfinite(seconds) or seconds <= 0:
        raise TimeoutError("查询时间预算已用完。")
    return min(cap, seconds)


@dataclass
class Budget:
    policy: Access
    settings: Any
    usage: dict
    deadline: float
    sql: dict = field(default_factory=dict)
    windows: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)
    read_log: list[dict] = field(default_factory=list)
    read_locks: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    attempts: int = 0
    main_attempts: int = 0
    cancelled: bool = False
    routing_cache: dict = field(default_factory=dict)
    progress_hook: Any = None

    def __post_init__(self):
        self.sql.setdefault("remaining", self.settings.chat_sql_budget)
        self.semaphore = asyncio.Semaphore(self.settings.chat_max_concurrency)
        # Real SQL adapters charge on entry to the driver worker. Mock and
        # non-SQL readers charge immediately before entering the async port.
        self.read_count_lock = Lock()

    @cached_property
    def coverage(self):
        from app.data_sources.coverage import snapshot
        return snapshot()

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


def _notify_read_progress(budget: "Budget", record: dict, *, cached: bool) -> None:
    hook = getattr(budget, "progress_hook", None)
    if not callable(hook) or not record:
        return
    try:
        from app.agents.runtime.observability import turn_parent

        engine = str(record.get("engine") or "")
        label = {"mysql": "MySQL", "hive": "Hive", "hbase": "HBase"}.get(engine, engine)
        parent = turn_parent.get()
        meta = {
            "read_id": record.get("read_id"),
            "engine_label": label,
            "source": record.get("source"),
            "row_count": record.get("row_count"),
            "status": record.get("status"),
            "cached": cached,
        }
        if not cached:
            for key in ("read_ms", "connect_ms", "sql", "error"):
                if record.get(key) is not None:
                    meta[key] = record[key]
        else:
            meta["cache_hits"] = record.get("cache_hits", 0)
        if parent:
            meta["parent_call_id"] = parent[0]
        else:
            meta["parent_call_id"] = record.get("call_id")
        hook(
            kind="observe",
            actor="data",
            status="ok" if record.get("status") in ("ok", "empty") else "failed",
            title=(f"复用缓存 {record.get('read_id')}（{label}）" if cached else
                   f"物理读取 {label} · {record.get('row_count') if record.get('row_count') is not None else 0} 行"),
            detail=(f"命中本轮 {record.get('read_id')} 的相同查询结果，未重复访问数据源。" if cached else
                    record.get("error") or f"数据源 {record.get('source') or label} 返回，已记录独立读取凭据。"),
            duration_ms=None if cached else record.get("duration_ms"),
            meta=meta,
        )
    except Exception:
        logger.debug("read progress hook failed", exc_info=True)


class AuthorizedPorts:
    """Check access even on hits and coalesce identical reads within a turn."""

    def __init__(self, ports, budget: Budget, source: SourceConstraint, call_id: str, *, read=True, independent=False):
        self._ports = ports
        self.mode = getattr(ports, "mode", "real")
        self.sources = getattr(ports, "sources", ())
        self._budget = budget
        self._allowed = budget.policy.sources & source.allowed() if read else frozenset()
        self.call_id = call_id
        self.cache_group = call_id if independent else None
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
        # A budget belongs to one turn, access policy and coverage snapshot.
        # Only the per-action narrowing can still differ within it.
        key = json.dumps([self.cache_group, sorted(self._allowed), source, method, args, key_kwargs],
                         sort_keys=True, default=str, ensure_ascii=False)
        start = time.monotonic()
        deadline = min(b.deadline, start + kwargs.get("timeout_s", 10.0))
        async with asyncio.timeout_at(deadline), b.read_locks.setdefault(key, asyncio.Lock()):
            b.check()
            if key in b.cache:
                record, data = b.cache[key]
                record["cache_hits"] = record.get("cache_hits", 0) + 1
                _notify_read_progress(b, record, cached=True)
                return deepcopy(data)
            if key in b.failures:
                # The failure is scoped to this turn. Rephrasing may not retry a timed-out read.
                raise b.failures[key]
            try:
                return await self._perform(key, source, method, deadline, *args, **kwargs)
            except Exception as exc:
                b.failures[key] = exc
                raise

    async def _perform(self, key, source, method, deadline, *args, **kwargs):
        b = self._budget
        start = time.monotonic()
        started = closed = False
        record = {}
        charged_at = start

        def charge():
            nonlocal started, charged_at
            with b.read_count_lock:
                b.check()
                left = deadline - time.monotonic()
                if closed or left <= 0:
                    raise TimeoutError()
                if b.usage["reads"] >= b.settings.chat_max_reads:
                    raise PermissionError("本轮数据读取预算已用完。")
                b.usage["reads"] += 1
                charged_at = time.monotonic()
                record.update(read_id=f"r{b.usage['reads']}", call_id=self.call_id,
                              engine=source, method="sql_query" if method == "select" else method,
                              status="failed", sql=args[1] if method == "select" else None)
                b.read_log.append(record)
                self.attempts += 1
                started = True
                return left

        async with b.semaphore:
            try:
                reader = getattr(self._ports, method)
                if method == "select" and "_on_start" in signature(reader).parameters:
                    kwargs["_on_start"] = charge
                    kwargs["timeout_s"] = deadline - time.monotonic()
                elif method == "select":
                    kwargs["timeout_s"] = charge()
                else:
                    charge()
                response = await reader(*args, **kwargs)
                b.check()
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                if len(response.get("rows", ())) > 500:
                    raise ValueError("数据源返回超出 500 行，无法核实完整性。")
                if started:
                    rows = response.get("rows") or ()
                    record.update(row_count=len(rows), source=response.get("source"),
                                  status=response.get("status") or ("ok" if rows else "empty"))
                    for timing_key in ("read_ms", "connect_ms"):
                        if response.get(timing_key) is not None:
                            record[timing_key] = response[timing_key]
                    response = {**response, "read_id": record["read_id"]}
                b.cache[key] = (record, deepcopy(response))
                return response
            except asyncio.CancelledError:
                # The tool/turn timeout can expire before our own timer. A
                # physically issued query must not be retried under a new ID.
                with b.read_count_lock:
                    closed = True
                    if started:
                        b.failures[key] = TimeoutError("本轮同一读取已超时或取消。")
                raise
            except Exception as exc:
                record["error"] = str(exc)[:200] or type(exc).__name__
                raise
            finally:
                if started:
                    record["duration_ms"] = round((time.monotonic() - charged_at) * 1000, 1)
                    _notify_read_progress(b, record, cached=False)
                logger.info("p2 read turn=%s call=%s source=%s method=%s elapsed_ms=%.1f",
                            b.policy.turn_id, self.call_id, source, method, 1000*(time.monotonic()-start))

    async def select(self, engine, sql, params=(), *, timeout_s: float | None = None, limit=500):
        if engine not in {"mysql", "hive"} or not 1 <= limit <= 500:
            raise PermissionError("不支持的查询来源或规模。")
        guard = validate_sql_ast(sql, max_limit=limit)
        if not guard.allowed or not set(guard.tables) <= self._budget.policy.tables:
            raise PermissionError("查询未通过只读访问校验。")
        self.tables_read.update(guard.tables)
        settings = self._budget.settings
        return await self._read(engine, "select", engine, guard.rewritten_sql, params,
                                timeout_s=sql_timeout(engine, settings, timeout_s), limit=limit)

    async def grid_get(self, grid_id):
        return await self._read("hbase", "grid_get", grid_id)

    async def grid_scan(self, grid_id, date, *, slot=None):
        return await self._read("hbase", "grid_scan", grid_id, date, slot=slot)

    async def street_scan(self, district, street, date, *, daily=False, slot=None):
        return await self._read("hbase", "street_scan", district, street, date, daily=daily, slot=slot)

    async def city_scan(self, date, *, daily=False, slot=None):
        return await self._read("hbase", "city_scan", date, daily=daily, slot=slot)

    async def district_scan(self, district, date, *, daily=False, slot=None):
        return await self._read("hbase", "district_scan", district, date, daily=daily, slot=slot)

    async def realtime_read(self, kind, filters=None):
        return await self._read("realtime", "realtime_read", kind, filters)

    async def forecast_read(self, kind, filters=None):
        return await self._read("forecast", "forecast_read", kind, filters)
