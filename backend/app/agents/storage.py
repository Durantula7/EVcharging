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
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "chat_history.db"
_SHANGHAI_TZ = timezone(timedelta(hours=8))

_SCHEMA_SQL = """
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

CREATE INDEX IF NOT EXISTS idx_chat_turns_session_order
    ON chat_turns(session_id, turn_index);

CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated
    ON chat_sessions(updated_at DESC);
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

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "turn_id": str(row["turn_id"]),
            "session_id": str(row["session_id"]),
            "turn_index": int(row["turn_index"]),
            "question": str(row["question"]),
            "date": str(row["date"]),
            "status": str(row["status"]),
            "result": _loads_json_dict(row["result_json"]),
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
                "SELECT session_id, title, created_at, updated_at FROM chat_sessions WHERE session_id = ?",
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
        return {
            "session_id": str(srow["session_id"]),
            "title": str(srow["title"]),
            "created_at": str(srow["created_at"]),
            "updated_at": str(srow["updated_at"]),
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
