"""Persistent session memory manager, backend evidence pool access, and legacy checkpointer compatibility."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from app.agents.llm import LLMClient
from app.agents.storage import ChatHistoryStore, get_chat_history_store

MAX_SESSIONS = 200
MAX_TURNS_PER_SESSION = 30
MAX_LINEAGE_DEPTH = 10

DEFAULT_VERBATIM_WINDOW = 8
DEFAULT_EVIDENCE_INDEX_LIMIT = 20
MAX_SUMMARY_CHARS = 1200
MAX_USER_MSG_CHARS = 400
MAX_ASSISTANT_MSG_CHARS = 600
MAX_MEMO_CHARS = 240


def make_session_thread_id(session_id: str) -> str:
    """Unified session-scoped thread_id for continuous multi-turn checkpoints."""
    return str(session_id or "").strip()


def make_thread_id(session_id: str, turn_id: str) -> str:
    """Checkpoints are private to a single business turn."""
    return f"{session_id}:{turn_id}"


def data_reference(
    turn: dict[str, Any], state: dict[str, Any] | None, previous: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Anchor follow-ups to verified outputs in their returned order, never to a draft plan."""
    outputs = [o for o in turn.get("outputs", []) if o.get("status") in {"ok", "empty"}]
    if not outputs:
        return None
    active = dict(state or {})
    for key in ("entities", "outputs", "turn_id", "primary_output_id", "original_message"):
        active.pop(key, None)
    primary = next((o for o in outputs if o["output_id"] == turn.get("primary_output_id")), outputs[0])
    active["turn_id"] = turn["turn_id"]
    active["primary_output_id"] = primary["output_id"]
    prior = previous or {}
    previous_keys = [
        [row["district"], row["street"]] for row in prior.get("entities") or []
        if row.get("district") and row.get("street")
    ]
    if (
        previous_keys and previous_keys == active.get("street_keys")
        and prior.get("intent") in {"ranking", "rank"} and prior.get("metric") == active.get("metric")
    ):
        # Locked rows are fetched by key, not ranked again. Preserve the originating
        # ranking for a later request to remove the key restriction or rerank.
        active.update(intent="ranking", top_n=prior.get("top_n"), direction=prior.get("direction"))
    refs = []
    for output in outputs:
        ref = {k: output[k] for k in (
            "output_id", "title", "status", "answer", "window", "evidence_ids", "sources",
        ) if k in output}
        if spec := (output.get("semantic") or {}).get("query_spec"):
            ref["query_spec"] = spec
        ref["facts"] = {
            k: value for k, value in (output.get("facts") or {}).items()
            if not isinstance(value, (list, dict)) or len(value) <= 8
        }
        source = (output.get("evidence") or [{}])[0]
        ref["scope"] = source.get("scope") or {}
        ref["unit"] = (output.get("chart_spec") or {}).get("unit") or source.get("unit") or ""
        keys = []
        rows = ((output.get("table") or {}).get("rows") or [])[:20]
        for row in rows:
            key = {k: row[k] for k in ("district", "street", "grid_id") if row.get(k)}
            if key and key not in keys:
                keys.append(key)
        if keys:
            ref["table"] = {"rows": rows}
            if output is primary:
                active["entities"] = keys
        refs.append(ref)
    if not active.get("entities"):
        active.pop("locked_entities", None)
        active.pop("street_keys", None)
    active["outputs"] = refs
    return active


def _compact_text(text: Any, *, max_chars: int) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)].rstrip() + "…"


def _format_rule_digest_line(turn: dict[str, Any]) -> str:
    user = _compact_text(turn.get("user") or "", max_chars=70)
    assistant = _compact_text(turn.get("assistant") or "", max_chars=90)
    memo = _compact_text(turn.get("memo") or "", max_chars=60)
    parts = [f"问:{user}" if user else ""]
    if assistant:
        parts.append(f"答:{assistant}")
    if memo:
        parts.append(f"[{memo}]")
    return " ".join(p for p in parts if p)


def _merge_rule_summary(existing_summary: str, overflow_turns: list[dict[str, Any]]) -> str:
    lines = [line.strip() for line in (existing_summary or "").splitlines() if line.strip()]
    for turn in overflow_turns:
        digest = _format_rule_digest_line(turn)
        if digest:
            lines.append(f"- {digest}")
    joined = "\n".join(lines)
    while len(joined) > MAX_SUMMARY_CHARS and len(lines) > 1:
        lines.pop(0)
        joined = "\n".join(lines)
    if len(joined) > MAX_SUMMARY_CHARS:
        joined = joined[-MAX_SUMMARY_CHARS:]
    return joined


class SessionMemoryManager:
    """SQLite-backed continuous session memory and backend evidence pool manager."""

    def __init__(
        self,
        store: ChatHistoryStore | None = None,
        *,
        window_size: int = DEFAULT_VERBATIM_WINDOW,
        evidence_index_limit: int = DEFAULT_EVIDENCE_INDEX_LIMIT,
    ) -> None:
        self._store = store
        self.window_size = max(1, int(window_size))
        self.evidence_index_limit = max(1, int(evidence_index_limit))

    @property
    def store(self) -> ChatHistoryStore:
        return self._store if self._store is not None else get_chat_history_store()

    def load(
        self,
        session_id: str,
        *,
        evidence_limit: int | None = None,
    ) -> dict[str, Any]:
        """Load session memory (last 8 verbatim turns, rolling summary, active_state, evidence index, pause)."""
        sid = str(session_id or "").strip()
        eff_ev_limit = evidence_limit if evidence_limit is not None else self.evidence_index_limit
        if not sid:
            return {
                "messages": [],
                "summary": "",
                "active_state": {},
                "evidence_index": [],
                "pause": {},
            }

        row = self.store.get_session_memory(sid)
        evidence_index = self.store.list_session_evidence_index(sid, limit=eff_ev_limit)
        if row is None:
            return {
                "messages": [],
                "summary": "",
                "active_state": {},
                "evidence_index": evidence_index,
                "pause": {},
            }

        raw_messages = row.get("messages") if isinstance(row.get("messages"), list) else []
        return {
            "messages": list(raw_messages[-self.window_size :]),
            "summary": str(row.get("summary") or ""),
            "active_state": dict(row.get("active_state") or {}),
            "evidence_index": evidence_index,
            "pause": dict(row.get("pause") or {}),
        }

    async def append_turn(
        self,
        session_id: str,
        turn_id: str,
        *,
        user_message: str,
        assistant_answer: str,
        memo: str = "",
        active_state: dict[str, Any] | None = None,
        evidence_records: list[dict[str, Any]] | None = None,
        llm_client: LLMClient | None = None,
    ) -> dict[str, Any]:
        """Compatibility entry point. Model configuration never changes local summary generation."""
        self.append_turn_sync(
            session_id, turn_id, user_message=user_message, assistant_answer=assistant_answer,
            memo=memo, active_state=active_state, evidence_records=evidence_records,
        )
        return self.load(session_id)

    def append_turn_sync(
        self,
        session_id: str,
        turn_id: str,
        *,
        user_message: str,
        assistant_answer: str,
        memo: str = "",
        active_state: dict[str, Any] | None = None,
        evidence_records: list[dict[str, Any]] | None = None,
        mode: str | None = None,
        clear_pause: bool = False,
    ) -> None:
        """Local-only rolling memory, safe for the synchronous disconnect cleanup path."""
        sid = str(session_id or "").strip()
        tid = str(turn_id or "").strip()
        if not sid:
            raise ValueError("session_id must be non-empty")
        if not tid:
            raise ValueError("turn_id must be non-empty")

        for idx, rec in enumerate(evidence_records or []):
            if not isinstance(rec, dict):
                continue
            if rec.get("turn_id") and rec["turn_id"] != tid:
                # Already owned by a prior turn. Only the output's evidence_ids reference it.
                continue
            task_id = str(rec.get("task_id") or f"task_{idx + 1}").strip()
            evidence_id = str(rec.get("evidence_id") or "").strip() or f"{tid}:{task_id}"
            self.store.save_evidence(sid, tid, task_id, evidence_id, rec)

        existing = self.store.get_session_memory(sid) or {}
        existing_summary = str(existing.get("summary") or "")
        existing_state = dict(existing.get("active_state") or {})
        existing_messages = list(existing.get("messages") or [])
        existing_pause = dict(existing.get("pause") or {})

        new_entry = {
            "turn_id": tid,
            "user": _compact_text(user_message, max_chars=MAX_USER_MSG_CHARS),
            "assistant": _compact_text(assistant_answer, max_chars=MAX_ASSISTANT_MSG_CHARS),
            "memo": _compact_text(memo, max_chars=MAX_MEMO_CHARS),
        }
        if mode:
            new_entry["mode"] = mode

        replaced = False
        for i, msg in enumerate(existing_messages):
            if isinstance(msg, dict) and str(msg.get("turn_id") or "") == tid:
                existing_messages[i] = new_entry
                replaced = True
                break
        if not replaced:
            existing_messages.append(new_entry)

        overflow: list[dict[str, Any]] = []
        if len(existing_messages) > self.window_size:
            overflow = existing_messages[: -self.window_size]
            kept_messages = existing_messages[-self.window_size :]
        else:
            kept_messages = existing_messages

        next_summary = _merge_rule_summary(existing_summary, overflow) if overflow else existing_summary

        next_state = dict(active_state) if active_state is not None else existing_state

        self.store.upsert_session_memory(
            sid,
            summary=next_summary,
            active_state=next_state,
            messages=kept_messages,
            pause={} if clear_pause else existing_pause,
        )

    def get_evidence(self, session_id: str, evidence_id: str) -> dict[str, Any] | None:
        """Fetch full evidence record including raw `rows` from `chat_evidence`."""
        return self.store.get_evidence(session_id, evidence_id)

    def save_pause(self, session_id: str, pause_payload: dict[str, Any]) -> dict[str, Any]:
        """Persist clarification pause payload for a session without overwriting messages or summary."""
        saved = self.store.upsert_session_memory(session_id, pause=dict(pause_payload or {}))
        return dict(saved.get("pause") or {})

    def clear_pause(self, session_id: str) -> None:
        """Clear clarification pause payload for a session if present."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        existing = self.store.get_session_memory(sid)
        if existing is not None and existing.get("pause"):
            self.store.upsert_session_memory(sid, pause={})


def _delete_thread_safe(checkpointer: InMemorySaver, thread_id: str) -> None:
    try:
        checkpointer.delete_thread(thread_id)
    except Exception:
        pass


class SessionMemoryIndex:
    """Legacy bounded LRU session/turn index retained until Wave 2 completes migration."""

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
    """Legacy `parent_turn_id` lineage traversal retained until Wave 2 finishes migration."""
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
    "DEFAULT_EVIDENCE_INDEX_LIMIT",
    "DEFAULT_VERBATIM_WINDOW",
    "MAX_LINEAGE_DEPTH",
    "MAX_SESSIONS",
    "MAX_TURNS_PER_SESSION",
    "data_reference",
    "SessionMemoryIndex",
    "SessionMemoryManager",
    "lineage",
    "make_session_thread_id",
    "make_thread_id",
]
