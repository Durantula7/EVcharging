"""Zero-dependency SQLite persistence for multi-turn chat sessions and turns.

Uses Python stdlib `sqlite3` ONLY (WAL mode + foreign key cascades) and stores
sessions/turns under `<repo_root>/data/chat_history.db` by default (overridable
via `CHAT_HISTORY_DB_PATH` env var or `ChatHistoryStore(db_path=...)`).
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "chat_history.db"
_SHANGHAI_TZ = timezone(timedelta(hours=8))

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_inflight (
    session_id TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    expires    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_turns (
    turn_id     TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    turn_index  INTEGER NOT NULL,
    question    TEXT NOT NULL,
    date        TEXT NOT NULL,
    status      TEXT NOT NULL,
    result_json TEXT NOT NULL,
    view_json   TEXT NOT NULL DEFAULT '{}',
    favorite    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS chat_requests (
    session_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    turn_id TEXT NOT NULL REFERENCES chat_turns(turn_id) ON DELETE CASCADE,
    payload TEXT NOT NULL,
    PRIMARY KEY(session_id, client_id)
);

CREATE INDEX IF NOT EXISTS idx_chat_turns_session_order
    ON chat_turns(session_id, turn_index);

CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated
    ON chat_sessions(updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_session_memory (
    session_id        TEXT PRIMARY KEY,
    summary           TEXT NOT NULL DEFAULT '',
    active_state_json TEXT NOT NULL DEFAULT '{}',
    messages_json     TEXT NOT NULL DEFAULT '[]',
    pause_json        TEXT NOT NULL DEFAULT '{}',
    updated_at        TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS chat_evidence (
    evidence_id  TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    turn_id      TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES chat_sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chat_evidence_session_created
    ON chat_evidence(session_id, created_at DESC);
"""


def _now_iso() -> str:
    return datetime.now(_SHANGHAI_TZ).isoformat(timespec="microseconds")


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in value]
    return value


def _dumps_json(value: Any) -> str:
    return json.dumps(_sanitize_json_value(value), ensure_ascii=False, allow_nan=False, default=str)


def _loads_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _loads_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _derive_session_title(question: str, max_len: int = 36) -> str:
    cleaned = " ".join((question or "").split()).strip()
    if not cleaned:
        return "新对话"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[:max_len].rstrip() + "…"


def resolve_chat_history_db_path(db_path: str | Path | None = None) -> Path | str:
    """Resolve the SQLite database path from explicit arg, env var, or repo default."""
    raw = db_path if db_path is not None else os.environ.get("CHAT_HISTORY_DB_PATH", "").strip()
    if not raw:
        from app.agents.settings import get_agent_settings

        settings = get_agent_settings()
        if settings.chat_history_db_path.strip():
            return resolve_chat_history_db_path(settings.chat_history_db_path.strip())
        if settings.sample_sources:
            return REPO_ROOT / "tmp" / "p2-sample.db"
        return DEFAULT_DB_PATH
    raw_str = str(raw).strip()
    if raw_str == ":memory:":
        return ":memory:"
    candidate = Path(raw_str).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    return (REPO_ROOT / candidate).resolve()


class ChatHistoryStore:
    """Thread-safe SQLite store for chat sessions, turns, chart views, and favorites."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path: Path | str = resolve_chat_history_db_path(db_path)
        self._is_memory = str(self.db_path) == ":memory:"
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None
        self._transaction: sqlite3.Connection | None = None

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._transaction is not None:
                yield self._transaction
                return
            if self._is_memory:
                if self._mem_conn is None:
                    self._mem_conn = self._open_connection()
                conn = self._mem_conn
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            else:
                conn = self._open_connection()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group synchronous writes for one turn. No awaits inside this block."""
        with self._connect() as conn:
            if self._transaction is not None:
                raise RuntimeError("不能嵌套对话事务")
            self._transaction = conn
            try:
                yield
            finally:
                self._transaction = None

    def _init_schema(self) -> None:
        with self._connect() as conn:
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                try:
                    self._mem_conn.close()
                finally:
                    self._mem_conn = None

    def claim_session(self, sid: str, owner: str, ttl: float) -> bool:
        """Short SQLite write, shared by workers. A lost worker does not lock out the user forever."""
        with self._connect() as conn:
            now = time.time()
            return conn.execute(
                """INSERT INTO chat_inflight(session_id, owner, expires) VALUES (?, ?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET owner=excluded.owner, expires=excluded.expires
                   WHERE chat_inflight.expires <= ?""", (sid, owner, now + ttl, now)
            ).rowcount == 1

    def release_session(self, sid: str, owner: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM chat_inflight WHERE session_id=? AND owner=?", (sid, owner))

    def check_session(self, sid: str, owner: str) -> None:
        """Fence a delayed writer inside the same transaction as the turn and evidence."""
        if self._transaction is None:
            raise RuntimeError("会话检查需要写事务")
        count = self._transaction.execute(
            "UPDATE chat_inflight SET owner=owner WHERE session_id=? AND owner=? AND expires>?",
            (sid, owner, time.time()),
        ).rowcount
        if not count:
            raise RuntimeError("会话写入权已过期")

    def register_request(self, request, turn_id: str) -> None:
        if request.client_turn_id and not (request.resume or request.followup):
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO chat_requests(session_id,client_id,turn_id,payload) VALUES(?,?,?,?)",
                    (request.session_id, request.client_turn_id, turn_id, request.model_dump_json()),
                )

    def previous_request(self, request) -> str | None:
        if request.resume or request.followup or not request.client_turn_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT turn_id,payload FROM chat_requests WHERE session_id=? AND client_id=?",
                (request.session_id, request.client_turn_id),
            ).fetchone()
        if not row:
            return None
        payload = _loads_json_dict(row["payload"])
        payload.setdefault("followup", None)
        if payload != request.model_dump(mode="json"):
            raise ValueError("同一请求编号不能用于不同的问题或上下文。")
        return row["turn_id"]

    def is_archived(self, session_id: str) -> bool:
        # Read-only projection leaves the original history intact for rollback.
        with self._connect() as conn:
            row = conn.execute(
                "SELECT json_extract(result_json, '$.contract_version') AS cv, 1 AS has_row "
                "FROM chat_turns WHERE session_id=? ORDER BY turn_index LIMIT 1",
                (session_id,),
            ).fetchone()
        return bool(row and row["cv"] != 2)

    def get_turn_session_id(self, turn_id: str) -> str | None:
        tid = str(turn_id or "").strip()
        if not tid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT session_id FROM chat_turns WHERE turn_id = ?",
                (tid,),
            ).fetchone()
        return str(row["session_id"]) if row is not None else None

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> dict[str, Any]:
        result = _loads_json_dict(row["result_json"])
        if result.get("contract_version") != 2:
            from app.schemas.chat import ChatOutput, ChatTurnData
            from pydantic import ValidationError

            cards = []
            items = result.get("outputs") or ([result] if any(result.get(k) for k in ("table","sql","chart","link")) else [])
            for index, old in enumerate(items):
                if isinstance(old, dict):
                    try:
                        cards.append(ChatOutput.model_validate({
                            "title":"历史结果", "answer":str(result.get("answer") or ""),
                            "query_method":"unknown", **old, "status":old.get("status","ok") if old is not result else "ok",
                            "result_id":str(old.get("output_id") or f"archive-{row['turn_id']}-{index}"),
                        }))
                    except ValidationError:
                        cards.append(ChatOutput(
                            result_id=f"archive-{row['turn_id']}-{index}", title="历史结果", status="unverified",
                            answer=str(old.get("answer") or "旧版数据格式"), query_method="unknown",
                            sql=old.get("sql") if isinstance(old.get("sql"), str) else None,
                        ))
            result = ChatTurnData(
                session_id=row["session_id"], turn_id=row["turn_id"], archived=True,
                answer=str(result.get("answer") or result.get("conclusion") or "历史记录"),
                outputs=cards, status="answered", primary_result_id=(result.get("primary_output_id") or cards[0].result_id) if cards else None,
            ).model_dump()
        return {
            "turn_id": str(row["turn_id"]),
            "session_id": str(row["session_id"]),
            "turn_index": int(row["turn_index"]),
            "question": str(row["question"]),
            "date": str(row["date"]),
            "status": str(row["status"]),
            "result": result,
            "view": _loads_json_dict(row["view_json"]),
            "favorite": bool(row["favorite"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        eff_limit = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    s.session_id,
                    s.title,
                    (SELECT json_extract(t.result_json, '$.contract_version')
                        FROM chat_turns t WHERE t.session_id=s.session_id
                        ORDER BY t.turn_index LIMIT 1) AS first_cv,
                    s.created_at,
                    s.updated_at,
                    (SELECT COUNT(*) FROM chat_turns t WHERE t.session_id = s.session_id) AS turn_count,
                    COALESCE(
                        (
                            SELECT t.question
                            FROM chat_turns t
                            WHERE t.session_id = s.session_id
                            ORDER BY t.turn_index DESC, t.rowid DESC
                            LIMIT 1
                        ),
                        ''
                    ) AS last_question
                FROM chat_sessions s
                ORDER BY s.updated_at DESC, s.rowid DESC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        return [
            {
                "session_id": str(r["session_id"]),
                "title": str(r["title"]),
                "turn_count": int(r["turn_count"]),
                "archived": bool(int(r["turn_count"]) > 0 and r["first_cv"] != 2),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
                "last_question": str(r["last_question"] or ""),
            }
            for r in rows
        ]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._connect() as conn:
            srow = conn.execute(
                """SELECT s.session_id, s.title, s.created_at, s.updated_at, m.pause_json
                   FROM chat_sessions s LEFT JOIN chat_session_memory m ON s.session_id = m.session_id
                   WHERE s.session_id = ?""",
                (sid,),
            ).fetchone()
            if srow is None:
                return None
            turn_rows = conn.execute(
                """
                SELECT turn_id, session_id, turn_index, question, date, status,
                       result_json, view_json, favorite, created_at, updated_at
                FROM chat_turns
                WHERE session_id = ?
                ORDER BY turn_index ASC, rowid ASC
                """,
                (sid,),
            ).fetchall()
        archived = bool(
            turn_rows and _loads_json_dict(turn_rows[0]["result_json"]).get("contract_version") != 2
        )
        pause = _loads_json_dict(srow["pause_json"])
        expires = pause.get("expires")
        active = isinstance(expires, (float, int)) and expires > time.time() and not archived
        return {
            "session_id": str(srow["session_id"]),
            "title": str(srow["title"]),
            "created_at": str(srow["created_at"]),
            "updated_at": str(srow["updated_at"]),
            "archived": archived,
            "pause_turn_id": pause.get("turn_id") if active else None,
            "turns": [self._row_to_turn(r) for r in turn_rows],
        }

    def get_turn(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_turns WHERE session_id=? AND turn_id=?", (session_id, turn_id)
            ).fetchone()
        return self._row_to_turn(row) if row else None

    def save_turn(
        self,
        session_id: str,
        turn_id: str,
        question: str,
        date: str,
        result: dict[str, Any],
        view: dict[str, Any] | None = None,
        favorite: bool = False,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        tid = str(turn_id or "").strip()
        if not sid:
            raise ValueError("session_id must be non-empty")
        if not tid:
            raise ValueError("turn_id must be non-empty")

        question_str = str(question or "")
        date_str = str(date or "")
        result_dict = dict(result) if isinstance(result, dict) else {}
        result_dict["turn_id"] = tid
        result_dict.setdefault("session_id", sid)
        status_str = str(result_dict.get("status") or "answered")
        result_json = _dumps_json(result_dict)
        now = _now_iso()

        with self._connect() as conn:
            existing_session = conn.execute(
                "SELECT session_id, title FROM chat_sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if existing_session is None:
                title = _derive_session_title(question_str)
                conn.execute(
                    """
                    INSERT INTO chat_sessions (session_id, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (sid, title, now, now),
                )
            else:
                cur_title = str(existing_session["title"] or "").strip()
                if (not cur_title or cur_title == "新对话") and question_str.strip():
                    conn.execute(
                        "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                        (_derive_session_title(question_str), now, sid),
                    )
                else:
                    conn.execute(
                        "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                        (now, sid),
                    )

            existing_turn = conn.execute(
                """
                SELECT turn_id, session_id, turn_index, question, status, view_json, favorite
                FROM chat_turns
                WHERE turn_id = ?
                """,
                (tid,),
            ).fetchone()

            if existing_turn is not None:
                if str(existing_turn["session_id"]) == sid:
                    turn_index = int(existing_turn["turn_index"])
                else:
                    raise ValueError("不能跨会话移动问答记录")
                # Preserve original ambiguous question if resuming a clarify turn with a short option label
                saved_question = (
                    str(existing_turn["question"])
                    if str(existing_turn["status"]) == "clarify" and str(existing_turn["question"]).strip()
                    else (question_str or str(existing_turn["question"]))
                )
                view_json = _dumps_json(view) if view is not None else str(existing_turn["view_json"] or "{}")
                fav_int = 1 if (favorite or bool(existing_turn["favorite"])) else 0
                conn.execute(
                    """
                    UPDATE chat_turns
                    SET session_id = ?, turn_index = ?, question = ?, date = ?,
                        status = ?, result_json = ?, view_json = ?, favorite = ?, updated_at = ?
                    WHERE turn_id = ?
                    """,
                    (
                        sid,
                        turn_index,
                        saved_question,
                        date_str,
                        status_str,
                        result_json,
                        view_json,
                        fav_int,
                        now,
                        tid,
                    ),
                )
            else:
                idx_row = conn.execute(
                    "SELECT COALESCE(MAX(turn_index), 0) + 1 AS next_idx FROM chat_turns WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                turn_index = int(idx_row["next_idx"])
                view_json = _dumps_json(view if view is not None else {})
                fav_int = 1 if favorite else 0
                conn.execute(
                    """
                    INSERT INTO chat_turns (
                        turn_id, session_id, turn_index, question, date, status,
                        result_json, view_json, favorite, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        sid,
                        turn_index,
                        question_str,
                        date_str,
                        status_str,
                        result_json,
                        view_json,
                        fav_int,
                        now,
                        now,
                    ),
                )

            saved_row = conn.execute(
                """
                SELECT turn_id, session_id, turn_index, question, date, status,
                       result_json, view_json, favorite, created_at, updated_at
                FROM chat_turns
                WHERE turn_id = ?
                """,
                (tid,),
            ).fetchone()

        assert saved_row is not None
        return self._row_to_turn(saved_row)

    def patch_turn(
        self,
        turn_id: str,
        *,
        view: dict[str, Any] | None = None,
        favorite: bool | None = None,
    ) -> dict[str, Any] | None:
        tid = str(turn_id or "").strip()
        if not tid:
            return None
        now = _now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT turn_id, session_id, view_json, favorite
                FROM chat_turns
                WHERE turn_id = ?
                """,
                (tid,),
            ).fetchone()
            if existing is None:
                return None

            previous = _loads_json_dict(existing["view_json"])
            merged = {**previous, **(view or {})}
            if view and isinstance(view.get("outputs"), dict):
                old = previous.get("outputs") if isinstance(previous.get("outputs"), dict) else {}
                merged["outputs"] = {**old, **view["outputs"]}
            new_view_json = _dumps_json(merged)
            new_fav = int(bool(favorite)) if favorite is not None else int(existing["favorite"])

            conn.execute(
                """
                UPDATE chat_turns
                SET view_json = ?, favorite = ?, updated_at = ?
                WHERE turn_id = ?
                """,
                (new_view_json, new_fav, now, tid),
            )
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                (now, str(existing["session_id"])),
            )
            updated_row = conn.execute(
                """
                SELECT turn_id, session_id, turn_index, question, date, status,
                       result_json, view_json, favorite, created_at, updated_at
                FROM chat_turns
                WHERE turn_id = ?
                """,
                (tid,),
            ).fetchone()

        return self._row_to_turn(updated_row) if updated_row is not None else None

    def cancel_pause(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        """Only the server's current pending turn can be dismissed by a tab."""
        with self.transaction():
            pause = (self.get_session_memory(session_id) or {}).get("pause") or {}
            if pause.get("turn_id") != turn_id:
                return None
            turn = self.get_turn(session_id, turn_id)
            if not turn or turn["status"] not in ("clarify", "partial"):
                return None
            self.upsert_session_memory(session_id, pause={})
            result = dict(turn["result"], clarify=None)
            if turn["status"] == "clarify":
                result.update(status="boundary", answer="已取消这次提问。")
            self.save_turn(session_id, turn_id, turn["question"], turn["date"], result)
            return self.patch_turn(turn_id, view={"dismissed": True})

    def delete_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (sid,))
            return cur.rowcount > 0

    def get_recent_turns(self, session_id: str, limit: int = 6) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        if not sid:
            return []
        eff_limit = max(1, min(int(limit), 100))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT turn_id, session_id, turn_index, question, date, status,
                       result_json, view_json, favorite, created_at, updated_at
                FROM (
                    SELECT turn_id, session_id, turn_index, question, date, status,
                           result_json, view_json, favorite, created_at, updated_at, rowid
                    FROM chat_turns
                    WHERE session_id = ?
                    ORDER BY turn_index DESC, rowid DESC
                    LIMIT ?
                ) AS recent
                ORDER BY turn_index ASC, rowid ASC
                """,
                (sid, eff_limit),
            ).fetchall()
        return [self._row_to_turn(r) for r in rows]

    @staticmethod
    def _ensure_session_row(
        conn: sqlite3.Connection,
        session_id: str,
        now: str,
        *,
        title_hint: str = "",
    ) -> None:
        existing = conn.execute(
            "SELECT session_id FROM chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO chat_sessions (session_id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, _derive_session_title(title_hint), now, now),
            )
        else:
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )

    @staticmethod
    def _row_to_session_memory(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": str(row["session_id"]),
            "summary": str(row["summary"] or ""),
            "active_state": _loads_json_dict(row["active_state_json"]),
            "messages": _loads_json_list(row["messages_json"]),
            "pause": _loads_json_dict(row["pause_json"]),
            "updated_at": str(row["updated_at"]),
        }

    def get_session_memory(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT session_id, summary, active_state_json, messages_json, pause_json, updated_at
                FROM chat_session_memory
                WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()
        return self._row_to_session_memory(row) if row is not None else None

    def upsert_session_memory(
        self,
        session_id: str,
        *,
        summary: str | None = None,
        active_state: dict[str, Any] | None = None,
        messages: list[dict[str, Any]] | None = None,
        pause: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id must be non-empty")
        now = _now_iso()

        with self._connect() as conn:
            self._ensure_session_row(conn, sid, now)
            existing = conn.execute(
                """
                SELECT summary, active_state_json, messages_json, pause_json
                FROM chat_session_memory
                WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()

            if existing is not None:
                next_summary = str(summary) if summary is not None else str(existing["summary"] or "")
                next_active_json = (
                    _dumps_json(dict(active_state))
                    if active_state is not None
                    else str(existing["active_state_json"] or "{}")
                )
                next_messages_json = (
                    _dumps_json(list(messages))
                    if messages is not None
                    else str(existing["messages_json"] or "[]")
                )
                next_pause_json = (
                    _dumps_json(dict(pause))
                    if pause is not None
                    else str(existing["pause_json"] or "{}")
                )
            else:
                next_summary = str(summary) if summary is not None else ""
                next_active_json = _dumps_json(dict(active_state) if active_state is not None else {})
                next_messages_json = _dumps_json(list(messages) if messages is not None else [])
                next_pause_json = _dumps_json(dict(pause) if pause is not None else {})

            conn.execute(
                """
                INSERT INTO chat_session_memory (
                    session_id, summary, active_state_json, messages_json, pause_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    summary = excluded.summary,
                    active_state_json = excluded.active_state_json,
                    messages_json = excluded.messages_json,
                    pause_json = excluded.pause_json,
                    updated_at = excluded.updated_at
                """,
                (sid, next_summary, next_active_json, next_messages_json, next_pause_json, now),
            )
            saved_row = conn.execute(
                """
                SELECT session_id, summary, active_state_json, messages_json, pause_json, updated_at
                FROM chat_session_memory
                WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()

        assert saved_row is not None
        return self._row_to_session_memory(saved_row)

    def save_evidence(
        self,
        session_id: str,
        turn_id: str,
        task_id: str,
        evidence_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        eid = str(evidence_id or "").strip()
        tid = str(turn_id or "").strip()
        task = str(task_id or "").strip()
        if not sid:
            raise ValueError("session_id must be non-empty")
        if not eid:
            raise ValueError("evidence_id must be non-empty")

        now = _now_iso()
        stored_payload = dict(payload) if isinstance(payload, dict) else {}
        for key, value in (("session_id", sid), ("turn_id", tid), ("task_id", task), ("evidence_id", eid)):
            if stored_payload.get(key) and stored_payload[key] != value:
                raise ValueError("证据归属与保存目标不一致")
            stored_payload[key] = value
        payload_json = _dumps_json(stored_payload)

        with self._connect() as conn:
            self._ensure_session_row(conn, sid, now)
            existing = conn.execute(
                "SELECT session_id, turn_id, task_id FROM chat_evidence WHERE evidence_id = ?",
                (eid,),
            ).fetchone()
            if existing is not None and tuple(existing) != (sid, tid, task):
                raise ValueError("不能变更证据的原会话、轮次或任务")

            conn.execute(
                """
                INSERT INTO chat_evidence (
                    evidence_id, session_id, turn_id, task_id, payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(evidence_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (eid, sid, tid, task, payload_json, now),
            )
            saved_row = conn.execute(
                """
                SELECT evidence_id, session_id, turn_id, task_id, payload_json, created_at
                FROM chat_evidence
                WHERE session_id = ? AND evidence_id = ?
                """,
                (sid, eid),
            ).fetchone()

        assert saved_row is not None
        out = _loads_json_dict(saved_row["payload_json"])
        out.setdefault("evidence_id", str(saved_row["evidence_id"]))
        out.setdefault("session_id", str(saved_row["session_id"]))
        out.setdefault("turn_id", str(saved_row["turn_id"]))
        out.setdefault("task_id", str(saved_row["task_id"]))
        out["created_at"] = str(saved_row["created_at"])
        return out

    def get_evidence(self, session_id: str, evidence_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        eid = str(evidence_id or "").strip()
        if not sid or not eid:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT evidence_id, session_id, turn_id, task_id, payload_json, created_at
                FROM chat_evidence
                WHERE session_id = ? AND evidence_id = ?
                """,
                (sid, eid),
            ).fetchone()
        if row is None:
            return None
        out = _loads_json_dict(row["payload_json"])
        out.setdefault("evidence_id", str(row["evidence_id"]))
        out.setdefault("session_id", str(row["session_id"]))
        out.setdefault("turn_id", str(row["turn_id"]))
        out.setdefault("task_id", str(row["task_id"]))
        out["created_at"] = str(row["created_at"])
        return out

    def list_session_evidence_index(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """Return lightweight evidence metadata summaries for a session WITHOUT raw `rows`."""
        sid = str(session_id or "").strip()
        if not sid:
            return []
        eff_limit = max(1, min(int(limit), 200))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT evidence_id, turn_id, task_id, payload_json, created_at
                FROM chat_evidence
                WHERE session_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (sid, eff_limit),
            ).fetchall()

        index: list[dict[str, Any]] = []
        for r in rows:
            payload = _loads_json_dict(r["payload_json"])
            scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
            window = payload.get("window") if isinstance(payload.get("window"), dict) else {}
            coverage = payload.get("coverage") if isinstance(payload.get("coverage"), dict) else {}
            raw_rows = payload.get("rows")
            if isinstance(raw_rows, list):
                row_count = len(raw_rows)
            elif isinstance(payload.get("row_count"), int):
                row_count = int(payload["row_count"])
            elif isinstance(coverage.get("row_count"), int):
                row_count = int(coverage["row_count"])
            else:
                row_count = 0

            status_val = str(payload.get("status") or ("error" if payload.get("error") else "ok"))
            index.append(
                {
                    "evidence_id": str(r["evidence_id"]),
                    "turn_id": str(r["turn_id"]),
                    "task_id": str(r["task_id"]),
                    "question": str(payload.get("question") or ""),
                    "actual_source": str(payload.get("actual_source") or ""),
                    "expected_source": str(payload.get("expected_source") or ""),
                    "mode": str(payload.get("mode") or ""),
                    "strategy": str(payload.get("strategy") or ""),
                    "kind": str(payload.get("_evidence_key") or ""),
                    "version": str(payload.get("version") or ""),
                    "scope": scope,
                    "window": window,
                    "coverage": coverage,
                    "unit": str(payload.get("unit") or ""),
                    "metric": str(payload.get("metric") or ""),
                    "status": status_val,
                    "row_count": row_count,
                    "created_at": str(r["created_at"]),
                }
            )
        return index


_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: ChatHistoryStore | None = None
_DEFAULT_STORE_PATH: str | None = None


def get_chat_history_store() -> ChatHistoryStore:
    """Return process-wide lazy singleton `ChatHistoryStore`, tracking `CHAT_HISTORY_DB_PATH`."""
    global _DEFAULT_STORE, _DEFAULT_STORE_PATH
    resolved = str(resolve_chat_history_db_path())
    with _STORE_LOCK:
        if _DEFAULT_STORE is None or _DEFAULT_STORE_PATH != resolved:
            if _DEFAULT_STORE is not None:
                _DEFAULT_STORE.close()
            _DEFAULT_STORE = ChatHistoryStore(db_path=resolved)
            _DEFAULT_STORE_PATH = resolved
        return _DEFAULT_STORE


def reset_chat_history_store() -> None:
    """Close and reset the singleton store (intended for tests)."""
    global _DEFAULT_STORE, _DEFAULT_STORE_PATH
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            _DEFAULT_STORE.close()
        _DEFAULT_STORE = None
        _DEFAULT_STORE_PATH = None


__all__ = [
    "ChatHistoryStore",
    "DEFAULT_DB_PATH",
    "get_chat_history_store",
    "reset_chat_history_store",
    "resolve_chat_history_db_path",
]
