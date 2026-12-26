"""LangGraph checkpointer LRU index and parent_turn_id lineage traversal (Owned by Role C)."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

MAX_SESSIONS = 200
MAX_TURNS_PER_SESSION = 30
MAX_LINEAGE_DEPTH = 10


def make_thread_id(session_id: str, turn_id: str) -> str:
    """Format thread_id as `{session_id}:{turn_id}` so each turn has an isolated checkpoint."""
    return f"{session_id}:{turn_id}"


def _delete_thread_safe(checkpointer: InMemorySaver, thread_id: str) -> None:
    try:
        checkpointer.delete_thread(thread_id)
    except Exception:
        pass


class SessionMemoryIndex:
    """Bounded LRU session/turn index evicting old checkpoints via `checkpointer.delete_thread`."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_SESSIONS,
        max_turns_per_session: int = MAX_TURNS_PER_SESSION,
    ) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self.max_turns_per_session = max(1, int(max_turns_per_session))
        self._sessions: OrderedDict[str, list[str]] = OrderedDict()

    def session_count(self) -> int:
        return len(self._sessions)

    def turn_ids(self, session_id: str) -> list[str]:
        return list(self._sessions.get(session_id, ()))

    def register_turn(
        self,
        session_id: str,
        turn_id: str,
        checkpointer: InMemorySaver,
    ) -> list[str]:
        """Record `(session_id, turn_id)` and evict excess turns/sessions, returning evicted thread_ids."""
        evicted_threads: list[str] = []

        if session_id in self._sessions:
            self._sessions.move_to_end(session_id)
            turns = self._sessions[session_id]
        else:
            turns = []
            self._sessions[session_id] = turns

        if turn_id in turns:
            turns.remove(turn_id)
        turns.append(turn_id)

        while len(turns) > self.max_turns_per_session:
            old_turn_id = turns.pop(0)
            tid = make_thread_id(session_id, old_turn_id)
            _delete_thread_safe(checkpointer, tid)
            evicted_threads.append(tid)

        while len(self._sessions) > self.max_sessions:
            old_session, old_turns = self._sessions.popitem(last=False)
            for old_turn_id in old_turns:
                tid = make_thread_id(old_session, old_turn_id)
                _delete_thread_safe(checkpointer, tid)
                evicted_threads.append(tid)

        return evicted_threads

    def delete_session(self, session_id: str, checkpointer: InMemorySaver) -> list[str]:
        old_turns = self._sessions.pop(session_id, [])
        evicted: list[str] = []
        for tid_turn in old_turns:
            tid = make_thread_id(session_id, tid_turn)
            _delete_thread_safe(checkpointer, tid)
            evicted.append(tid)
        return evicted


def _snapshot_exists(snapshot: Any) -> bool:
    if snapshot is None:
        return False
    values = getattr(snapshot, "values", None)
    created_at = getattr(snapshot, "created_at", None)
    next_nodes = getattr(snapshot, "next", None)
    tasks = getattr(snapshot, "tasks", None)
    return bool(values or created_at or next_nodes or tasks)


def _merge_inherited_slots(chain_oldest_first: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge slots along lineage oldest-to-newest, clearing street/grid when district changes."""
    merged: dict[str, Any] = {}
    for values in chain_oldest_first:
        slots = values.get("slots") or {}
        if not isinstance(slots, dict):
            continue

        new_district = slots.get("district")
        new_street = slots.get("street")
        new_grid = slots.get("grid_id")
        new_date = slots.get("data_date")
        new_slot = slots.get("slot")
        new_metric = slots.get("metric")

        if new_district and new_district != merged.get("district"):
            merged["district"] = new_district
            merged.pop("street", None)
            merged.pop("grid_id", None)
        elif new_district:
            merged["district"] = new_district

        if new_street:
            if new_street != merged.get("street") and not new_grid:
                merged.pop("grid_id", None)
            merged["street"] = new_street
        if new_grid:
            merged["grid_id"] = new_grid
        if new_date:
            merged["data_date"] = new_date
        if new_slot is not None and isinstance(new_slot, int) and 1 <= new_slot <= 96:
            merged["slot"] = new_slot
        if new_metric:
            merged["metric"] = new_metric
    return merged


async def lineage(
    graph: Any,
    session_id: str,
    parent_turn_id: str | None,
    *,
    max_depth: int = MAX_LINEAGE_DEPTH,
) -> tuple[dict[str, Any], bool]:
    """Traverse `parent_turn_id` up to `max_depth` hops via `graph.aget_state`.

    Returns `(inherited_slots, expired_notice)`.
    If `parent_turn_id` is provided but its checkpoint is missing (e.g. server restart
    or LRU eviction), returns `({}, True)` so callers can surface `"上下文已过期"`.
    """
    if not parent_turn_id:
        return {}, False

    chain: list[dict[str, Any]] = []
    visited: set[str] = set()
    cur_id: str | None = parent_turn_id
    depth = 0

    while cur_id and depth < max_depth:
        if cur_id in visited:
            break
        visited.add(cur_id)
        cfg = {"configurable": {"thread_id": make_thread_id(session_id, cur_id)}}
        try:
            snapshot = await graph.aget_state(cfg)
        except Exception:
            snapshot = None

        if not _snapshot_exists(snapshot):
            if depth == 0:
                return {}, True
            break

        values = dict(getattr(snapshot, "values", {}) or {})
        chain.append(values)
        cur_id = values.get("parent_turn_id")
        depth += 1

    if not chain:
        return {}, True

    chain.reverse()  # oldest -> newest
    return _merge_inherited_slots(chain), False


__all__ = [
    "MAX_LINEAGE_DEPTH",
    "MAX_SESSIONS",
    "MAX_TURNS_PER_SESSION",
    "SessionMemoryIndex",
    "lineage",
    "make_thread_id",
]
