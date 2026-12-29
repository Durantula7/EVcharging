"""Unit & ASGI tests for zero-dependency SQLite chat persistence and 4 hidden session endpoints."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.orchestrator import AgentOrchestrator  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.agents.storage import (  # noqa: E402
    ChatHistoryStore,
    get_chat_history_store,
    reset_chat_history_store,
)
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
from app.main import create_app  # noqa: E402


class _FakePorts:
    """Minimal in-memory DataSourcePorts double for SQLite history endpoint tests."""

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        sql_l = sql.lower()
        if "ads_district_supply" in sql_l:
            return PortQueryResult(
                rows=[
                    {"district": "浦东新区", "pile_count": 14200},
                    {"district": "闵行区", "pile_count": 7800},
                    {"district": "嘉定区", "pile_count": 5300},
                ],
                source="cpw_app.ads_district_supply",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.8,
            )
        if "dws_panel" in sql_l:
            return PortQueryResult(
                rows=[{"charge_load_kw": 170906.0}],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.5,
            )
        return PortQueryResult(rows=[], source="cpw_app", data_time="2026-09-07", mode="real", elapsed_ms=1.0)

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        return PortQueryResult(rows=[], source="cpw_app.ads_grid_heatmap", data_time="2026-09-07", mode="real", elapsed_ms=1.0)

    async def street_scan(self, district: str, street: str, date: str, *, daily: bool = False) -> PortQueryResult:
        return PortQueryResult(rows=[], source="cpw_app.dws_panel", data_time=date, mode="real", elapsed_ms=1.0)

    async def realtime_read(self, kind: RealtimeReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        return PortQueryResult(rows=[], source="cpw_app.rt_grid_15min", data_time=None, mode="real", elapsed_ms=1.0)

    async def forecast_read(self, kind: ForecastReadKind, filters: dict[str, Any] | None = None) -> PortQueryResult:
        return PortQueryResult(rows=[], source="cpw_app.ads_forecast", data_time=None, mode="real", elapsed_ms=1.0)


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    query_string: str = "",
    body_obj: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
    req_headers: list[tuple[bytes, bytes]] = []
    if body_obj is not None:
        req_headers.append((b"content-type", b"application/json"))
    for k, v in (headers or {}).items():
        req_headers.append((k.lower().encode("latin1"), v.encode("latin1")))

    sent_body = False
    response_done = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await response_done.wait()
        return {"type": "http.disconnect"}

    msgs: list[dict[str, Any]] = []

    async def send(msg: dict[str, Any]) -> None:
        msgs.append(msg)
        if msg.get("type") == "http.response.body" and not msg.get("more_body", False):
            response_done.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("utf-8"),
        "headers": req_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    await app(scope, receive, send)
    start = next(m for m in msgs if m["type"] == "http.response.start")
    raw_body = b"".join(m.get("body", b"") for m in msgs if m["type"] == "http.response.body")
    resp_headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in start["headers"]}
    return {
        "status": start["status"],
        "headers": resp_headers,
        "raw_body": raw_body.decode("utf-8"),
    }


class ChatHistoryStoreUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "data" / "chat_history.db"
        reset_chat_history_store()

    def tearDown(self) -> None:
        reset_chat_history_store()
        self._tmpdir.cleanup()

    def test_schema_wal_pragmas_and_restart_reload(self) -> None:
        store = ChatHistoryStore(db_path=self.db_path)
        self.assertTrue(self.db_path.is_file())

        # Verify WAL mode and tables directly in SQLite
        conn = sqlite3.connect(str(self.db_path))
        try:
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertIn("chat_sessions", tables)
            self.assertIn("chat_turns", tables)
        finally:
            conn.close()

        steps_payload = [
            {
                "stage": "understand",
                "status": "ok",
                "elapsed_ms": 3.1,
                "detail": "解析槽位",
                "title": "意图识别与规划",
                "tags": ["受控语义层", "浦东新区"],
            },
            {
                "stage": "present",
                "status": "ok",
                "elapsed_ms": 1.2,
                "detail": "生成结论",
                "title": "深度解读生成",
                "tags": ["模板化解读", "认证口径"],
            },
        ]
        saved1 = store.save_turn(
            session_id="sess-restart",
            turn_id="t-001",
            question="充电桩最多的五个区是哪些？",
            date="2026-09-07",
            result={
                "contract_version":2, "session_id": "sess-restart",
                "turn_id": "t-001",
                "status": "answered",
                "answer": "浦东新区最多。",
                "progress": steps_payload,
                "non_finite_check": float("nan"),
            },
            view={"mark": "bar_horizontal", "sort": "desc"},
            favorite=False,
        )
        self.assertEqual(saved1["turn_index"], 1)
        self.assertIsNone(saved1["result"]["non_finite_check"])

        saved2 = store.save_turn(
            session_id="sess-restart",
            turn_id="t-002",
            question="18点全市充电负荷是多少？",
            date="2026-09-07",
            result={"status": "answered", "answer": "170,906 kW", "progress": steps_payload},
        )
        self.assertEqual(saved2["turn_index"], 2)

        patched = store.patch_turn("t-001", view={"mark": "bar", "sort": "asc"}, favorite=True)
        self.assertIsNotNone(patched)
        assert patched is not None
        self.assertTrue(patched["favorite"])
        self.assertEqual(patched["view"], {"mark": "bar", "sort": "asc"})

        # Simulate backend restart by instantiating a brand new store instance on the same file
        store_reloaded = ChatHistoryStore(db_path=self.db_path)
        sessions = store_reloaded.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "sess-restart")
        self.assertEqual(sessions[0]["title"], "充电桩最多的五个区是哪些？")
        self.assertEqual(sessions[0]["turn_count"], 2)
        self.assertEqual(sessions[0]["last_question"], "18点全市充电负荷是多少？")

        detail = store_reloaded.get_session("sess-restart")
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual([t["turn_id"] for t in detail["turns"]], ["t-001", "t-002"])
        self.assertEqual(detail["turns"][0]["view"], {"mark": "bar", "sort": "asc"})
        self.assertTrue(detail["turns"][0]["favorite"])
        self.assertEqual(detail["turns"][0]["result"]["progress"][0]["title"], "意图识别与规划")
        self.assertEqual(detail["turns"][0]["result"]["progress"][0]["tags"], ["受控语义层", "浦东新区"])

        recent = store_reloaded.get_recent_turns("sess-restart", limit=1)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["turn_id"], "t-002")

        # Delete session cascades turns
        self.assertTrue(store_reloaded.delete_session("sess-restart"))
        self.assertFalse(store_reloaded.delete_session("sess-restart"))
        self.assertIsNone(store_reloaded.get_session("sess-restart"))

        conn = sqlite3.connect(str(self.db_path))
        try:
            rem = conn.execute("SELECT COUNT(*) FROM chat_turns WHERE session_id = ?", ("sess-restart",)).fetchone()[0]
            self.assertEqual(rem, 0)
        finally:
            conn.close()

    def test_clarify_resume_upsert_and_thread_safety(self) -> None:
        store = ChatHistoryStore(db_path=self.db_path)

        # Clarify then resume with identical turn_id updates in place without duplicate index
        t_clarify = store.save_turn(
            session_id="sess-clarify",
            turn_id="t-same",
            question="杨浦区的负荷是多少？",
            date="2026-09-07",
            result={"status": "clarify", "answer": "请选择负荷口径"},
        )
        self.assertEqual(t_clarify["status"], "clarify")
        self.assertEqual(t_clarify["turn_index"], 1)

        t_answered = store.save_turn(
            session_id="sess-clarify",
            turn_id="t-same",
            question="日均充电负荷 (kW)",
            date="2026-09-07",
            result={"status": "answered", "answer": "杨浦区日均充电负荷为 7,820.5 kW。"},
        )
        self.assertEqual(t_answered["status"], "answered")
        self.assertEqual(t_answered["turn_index"], 1)
        self.assertEqual(t_answered["question"], "杨浦区的负荷是多少？")

        # Concurrent multi-threaded writes
        def _worker(i: int) -> str:
            res = store.save_turn(
                session_id="sess-concurrent",
                turn_id=f"t-conc-{i}",
                question=f"并发问题 {i}",
                date="2026-09-07",
                result={"status": "answered", "answer": f"回答 {i}"},
            )
            return res["turn_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(_worker, range(12)))
        self.assertEqual(len(ids), 12)
        sess = store.get_session("sess-concurrent")
        assert sess is not None
        self.assertEqual(len(sess["turns"]), 12)


class ChatSqliteEndpointsAndOpenApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "data" / "chat_history.db"
        self._prev_env = os.environ.get("CHAT_HISTORY_DB_PATH")
        os.environ["CHAT_HISTORY_DB_PATH"] = str(self.db_path)
        reset_chat_history_store()
        self.app = create_app()

    def tearDown(self) -> None:
        reset_chat_history_store()
        if self._prev_env is None:
            os.environ.pop("CHAT_HISTORY_DB_PATH", None)
        else:
            os.environ["CHAT_HISTORY_DB_PATH"] = self._prev_env
        self._tmpdir.cleanup()

    def test_openapi_schema_preserves_exact_27_operations(self) -> None:
        openapi_paths = self.app.openapi()["paths"]
        actual_ops: set[tuple[str, str]] = set()
        for path, methods in openapi_paths.items():
            for method in methods:
                if method.lower() in ("get", "post", "put", "delete", "patch"):
                    actual_ops.add((method.upper(), path))

        self.assertEqual(len(actual_ops), 27)
        self.assertIn(("POST", "/api/v1/chat/turn"), actual_ops)
        for hidden in (
            "/api/v1/chat/sessions",
            "/api/v1/chat/sessions/{session_id}",
            "/api/v1/chat/turns/{turn_id}",
        ):
            self.assertNotIn(hidden, openapi_paths, f"Hidden endpoint leaked into OpenAPI: {hidden}")

    def test_chat_turn_persists_ndjson_and_all_4_hidden_endpoints(self) -> None:
        orc = AgentOrchestrator(ports=_FakePorts(), settings=AgentSettings(llm_enabled=False))

        with patch("app.api.v1.chat.get_default_orchestrator", return_value=orc):
            # 1. NDJSON turn
            ndjson_resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={
                        "contract_version": 2, "session_id": "sqlite-e2e-1",
                        "message": "充电桩最多的五个区是哪些？",
                        "context": {"date": "2026-09-07"},
                    },
                    headers={"Accept": "application/x-ndjson"},
                )
            )
            self.assertEqual(ndjson_resp["status"], 200)
            events = [json.loads(line) for line in ndjson_resp["raw_body"].splitlines() if line.strip()]
            final_ev = next(ev for ev in events if ev["type"] == "final")
            turn_id_1 = final_ev["data"]["turn_id"]
            self.assertTrue(turn_id_1)
            self.assertGreaterEqual(len(final_ev["data"]["progress"]), 2)
            self.assertTrue(all(st.get("title") for st in final_ev["data"]["progress"]))

            # 2. JSON turn in the same session
            json_resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={
                        "contract_version": 2, "session_id": "sqlite-e2e-1",
                        "message": "18点全市充电负荷是多少？",
                        "context": {"date": "2026-09-07"},
                    },
                    headers={"Accept": "application/json"},
                )
            )
            self.assertEqual(json_resp["status"], 200)
            json_payload = json.loads(json_resp["raw_body"])
            turn_id_2 = json_payload["data"]["turn_id"]
            self.assertNotEqual(turn_id_1, turn_id_2)

        # Simulate backend restart (reset singleton & create fresh app)
        reset_chat_history_store()
        restarted_app = create_app()

        # 3. GET /api/v1/chat/sessions
        list_resp = asyncio.run(_call_asgi(restarted_app, "GET", "/api/v1/chat/sessions"))
        self.assertEqual(list_resp["status"], 200)
        sessions = json.loads(list_resp["raw_body"])["data"]["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "sqlite-e2e-1")
        self.assertEqual(sessions[0]["turn_count"], 2)
        self.assertEqual(sessions[0]["last_question"], "18点全市充电负荷是多少？")

        # 4. GET /api/v1/chat/sessions/{session_id}
        detail_resp = asyncio.run(_call_asgi(restarted_app, "GET", "/api/v1/chat/sessions/sqlite-e2e-1"))
        self.assertEqual(detail_resp["status"], 200)
        session = json.loads(detail_resp["raw_body"])["data"]["session"]
        self.assertEqual([t["turn_id"] for t in session["turns"]], [turn_id_1, turn_id_2])
        persisted_steps = session["turns"][0]["result"]["progress"]
        self.assertGreaterEqual(len(persisted_steps), 2)
        self.assertTrue(any(st.get("title") == "查询业务数据" for st in persisted_steps))
        self.assertTrue(any(st.get("actor") == "tool" and st["call_id"] for st in persisted_steps))

        # 5. PATCH /api/v1/chat/turns/{turn_id}
        patch_resp = asyncio.run(
            _call_asgi(
                restarted_app,
                "PATCH",
                f"/api/v1/chat/turns/{turn_id_1}",
                body_obj={"view": {"mark": "bar", "sort": "asc"}, "favorite": True},
            )
        )
        self.assertEqual(patch_resp["status"], 200)
        patched_turn = json.loads(patch_resp["raw_body"])["data"]["turn"]
        self.assertEqual(patched_turn["view"], {"mark": "bar", "sort": "asc"})
        self.assertTrue(patched_turn["favorite"])

        # Re-check after another simulated restart
        reset_chat_history_store()
        check_resp = asyncio.run(_call_asgi(restarted_app, "GET", "/api/v1/chat/sessions/sqlite-e2e-1"))
        reloaded_t1 = json.loads(check_resp["raw_body"])["data"]["session"]["turns"][0]
        self.assertEqual(reloaded_t1["view"], {"mark": "bar", "sort": "asc"})
        self.assertTrue(reloaded_t1["favorite"])

        # 6. 404 cases
        missing_sess = asyncio.run(_call_asgi(restarted_app, "GET", "/api/v1/chat/sessions/does-not-exist"))
        self.assertEqual(missing_sess["status"], 404)
        missing_turn = asyncio.run(
            _call_asgi(restarted_app, "PATCH", "/api/v1/chat/turns/does-not-exist", body_obj={"favorite": True})
        )
        self.assertEqual(missing_turn["status"], 404)

        # 7. DELETE /api/v1/chat/sessions/{session_id}
        del_resp = asyncio.run(_call_asgi(restarted_app, "DELETE", "/api/v1/chat/sessions/sqlite-e2e-1"))
        self.assertEqual(del_resp["status"], 200)
        self.assertEqual(
            json.loads(del_resp["raw_body"]),
            {"data": {"deleted": True, "session_id": "sqlite-e2e-1"}},
        )
        after_del = asyncio.run(_call_asgi(restarted_app, "GET", "/api/v1/chat/sessions/sqlite-e2e-1"))
        self.assertEqual(after_del["status"], 404)
        second_del = asyncio.run(_call_asgi(restarted_app, "DELETE", "/api/v1/chat/sessions/sqlite-e2e-1"))
        self.assertEqual(second_del["status"], 404)

    def test_stream_reports_one_error_if_atomic_save_fails(self) -> None:
        orc = AgentOrchestrator(ports=_FakePorts(), settings=AgentSettings(llm_enabled=False))
        store = get_chat_history_store()
        with (
            patch("app.api.v1.chat.get_default_orchestrator", return_value=orc),
            patch.object(store, "save_turn", side_effect=sqlite3.OperationalError("database is locked")),
        ):
            resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"contract_version":2, "session_id": "db-fail-safe", "message": "18点全市充电负荷是多少？"},
                    headers={"Accept": "application/x-ndjson"},
                )
            )
        self.assertEqual(resp["status"], 200)
        events = [json.loads(line) for line in resp["raw_body"].splitlines() if line.strip()]
        final_evs = [ev for ev in events if ev["type"] == "final"]
        self.assertEqual(len(final_evs), 0)
        self.assertEqual([ev["error"]["code"] for ev in events if ev["type"]=="error"], ["INTERNAL_ERROR"])
        self.assertIsNone(store.get_session("db-fail-safe"))


if __name__ == "__main__":
    unittest.main()
