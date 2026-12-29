"""Unit tests for Module 1: pooled AsyncOpenAI client, stream_text, probe TTL, SQLite memory/evidence, schemas."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from openai import AsyncOpenAI, BadRequestError

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import llm  # noqa: E402
from app.agents.graph.memory import SessionMemoryManager  # noqa: E402
from app.agents.llm import (  # noqa: E402
    LLMClient,
    cached_json_mode_capability,
    close_llm_client_pool,
    generate_json,
    get_async_openai_client,
    probe_json_mode,
    reset_llm_capability_cache,
    reset_llm_client_pool,
    stream_text,
    turn_usage,
)
from app.agents.settings import AgentSettings  # noqa: E402
from app.agents.storage import ChatHistoryStore, reset_chat_history_store  # noqa: E402
from app.schemas.chat import ChatOutput, ChatTurnData, ChatTurnRequest, Evidence  # noqa: E402


class LLMPoolStreamingAndProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_llm_capability_cache()
        reset_llm_client_pool()

    def tearDown(self) -> None:
        reset_llm_capability_cache()
        reset_llm_client_pool()

    def test_async_openai_client_pool_reuses_and_keys_by_five_tuple(self) -> None:
        async def run() -> None:
            created: list[dict[str, Any]] = []

            def _fake_factory(**kwargs: Any) -> MagicMock:
                inst = MagicMock()
                inst.kwargs = kwargs
                inst.is_closed = MagicMock(return_value=False)
                inst.close = AsyncMock()
                created.append(kwargs)
                return inst

            base_client = LLMClient(
                enabled=True,
                base_url="https://llm.example.com/v1",
                model="deepseek-chat",
                timeout_sec=15,
                api_key="sk-pool-1",
                session_id="sess-a",
                user_agent="ua-1",
            )

            with patch.object(llm, "AsyncOpenAI", side_effect=_fake_factory):
                c1 = get_async_openai_client(base_client)
                c2 = base_client.get_async_client()
                c3 = get_async_openai_client(base_client, timeout_sec=15.0)
                self.assertIs(c1, c2)
                self.assertIs(c1, c3)
                self.assertEqual(len(created), 1)

                # Changing any component of (base_url, api_key, timeout_sec, user_agent, session_id) yields a new entry
                variants = [
                    LLMClient(enabled=True, base_url="https://other.example.com/v1", api_key="sk-pool-1", timeout_sec=15, session_id="sess-a", user_agent="ua-1"),
                    LLMClient(enabled=True, base_url="https://llm.example.com/v1", api_key="sk-pool-2", timeout_sec=15, session_id="sess-a", user_agent="ua-1"),
                    LLMClient(enabled=True, base_url="https://llm.example.com/v1", api_key="sk-pool-1", timeout_sec=30, session_id="sess-a", user_agent="ua-1"),
                    LLMClient(enabled=True, base_url="https://llm.example.com/v1", api_key="sk-pool-1", timeout_sec=15, session_id="sess-a", user_agent="ua-2"),
                    LLMClient(enabled=True, base_url="https://llm.example.com/v1", api_key="sk-pool-1", timeout_sec=15, session_id="sess-b", user_agent="ua-1"),
                ]
                seen = {id(c1)}
                for variant in variants:
                    cv = get_async_openai_client(variant)
                    self.assertNotIn(id(cv), seen)
                    seen.add(id(cv))
                self.assertEqual(len(created), 6)

                await close_llm_client_pool()
                c1.close.assert_awaited_once()
                self.assertEqual(len(llm._ASYNC_CLIENT_POOL), 0)

                # Fresh instance created after pool close
                c_after = get_async_openai_client(base_client)
                self.assertIsNot(c_after, c1)
                self.assertEqual(len(created), 7)

                reset_llm_client_pool()
                self.assertEqual(len(llm._ASYNC_CLIENT_POOL), 0)

        asyncio.run(run())

    def test_pooled_client_shared_across_probe_generate_and_stream(self) -> None:
        async def run() -> None:
            factory_calls = 0

            def _handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                if body.get("stream"):
                    sse = (
                        'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m",'
                        '"choices":[{"index":0,"delta":{"content":"浦东新区"},"finish_reason":null}]}\n\n'
                        'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"m",'
                        '"choices":[{"index":0,"delta":{"content":"负荷正常。"},"finish_reason":"stop"}],'
                        '"usage":{"prompt_tokens":10,"completion_tokens":8,"total_tokens":18}}\n\n'
                        "data: [DONE]\n\n"
                    )
                    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

                return httpx.Response(
                    200,
                    json={
                        "id": "j1",
                        "model": body["model"],
                        "created": 1,
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": '{"ok": true}'},
                            }
                        ],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                    },
                )

            def _mock_oai(**kwargs: Any) -> AsyncOpenAI:
                nonlocal factory_calls
                factory_calls += 1
                return AsyncOpenAI(
                    **kwargs,
                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
                )

            client = LLMClient(
                enabled=True,
                base_url="https://fixture.invalid/v1",
                model="test-model",
                timeout_sec=15,
                api_key="sk-reuse",
            )
            usage = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
            tok = turn_usage.set(usage)
            try:
                with patch.object(llm, "AsyncOpenAI", side_effect=_mock_oai):
                    cap = await probe_json_mode(client)
                    self.assertTrue(cap.json_mode_supported)
                    res = await generate_json("sys", "usr", client=client, purpose="plan")
                    self.assertEqual(res, {"ok": True})
                    chunks = [delta async for delta in stream_text("sys", "usr", client=client, purpose="present")]
                    self.assertEqual(chunks, ["浦东新区", "负荷正常。"])
                    self.assertEqual(factory_calls, 1)
                    self.assertEqual(usage["calls"], 3)
                    self.assertEqual(usage["stages"], ["probe", "plan", "present"])
                    self.assertEqual(usage["tokens"], 34)
                    self.assertTrue(usage["tokens_reported"])
                    await close_llm_client_pool()
            finally:
                turn_usage.reset(tok)

        asyncio.run(run())

    def test_stream_text_fallback_and_stream_options_retry(self) -> None:
        async def run() -> None:
            # 1. Disabled client yields nothing and does not count usage
            usage_off = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
            tok = turn_usage.set(usage_off)
            try:
                out_off = [c async for c in stream_text("sys", "usr", client=LLMClient(enabled=False))]
                self.assertEqual(out_off, [])
                self.assertEqual(usage_off["calls"], 0)
            finally:
                turn_usage.reset(tok)

            # 2. Gateway rejecting stream_options retries cleanly without stream_options
            calls: list[dict[str, Any]] = []

            async def _fake_stream():
                yield types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="第一段"))],
                    usage=None,
                )
                yield types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="第二段"))],
                    usage=None,
                )

            async def _create(**kwargs: Any):
                calls.append(dict(kwargs))
                if "stream_options" in kwargs:
                    req = httpx.Request("POST", "https://fixture.invalid/v1/chat/completions")
                    resp = httpx.Response(400, request=req)
                    raise BadRequestError("unsupported stream_options", response=resp, body=None)
                return _fake_stream()

            fake_oai = types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=_create)),
                close=AsyncMock(),
                is_closed=lambda: False,
            )
            client = LLMClient(enabled=True, base_url="https://fixture.invalid/v1", api_key="sk-stream-opt")
            usage_retry = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
            tok = turn_usage.set(usage_retry)
            try:
                with patch.object(llm, "AsyncOpenAI", return_value=fake_oai):
                    chunks = [c async for c in stream_text("sys", "usr", client=client, max_tokens=200)]
                self.assertEqual(chunks, ["第一段", "第二段"])
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0]["temperature"], 0.2)
                self.assertTrue(calls[0]["stream"])
                self.assertEqual(calls[0]["max_tokens"], 200)
                self.assertNotIn("stream_options", calls[1])
                self.assertEqual(usage_retry["calls"], 1)
                self.assertEqual(usage_retry["stages"], ["present"])
                self.assertFalse(usage_retry["tokens_reported"])
            finally:
                turn_usage.reset(tok)

            # 3. Mid-stream exception falls back gracefully without raising
            reset_llm_client_pool()

            async def _broken_stream():
                yield types.SimpleNamespace(
                    choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content="部分内容"))],
                    usage=None,
                )
                raise RuntimeError("socket reset")

            fake_oai_broken = types.SimpleNamespace(
                chat=types.SimpleNamespace(
                    completions=types.SimpleNamespace(create=AsyncMock(return_value=_broken_stream()))
                ),
                close=AsyncMock(),
                is_closed=lambda: False,
            )
            usage_err = {"calls": 0, "tokens": 0, "tokens_reported": True, "stages": []}
            tok = turn_usage.set(usage_err)
            try:
                with patch.object(llm, "AsyncOpenAI", return_value=fake_oai_broken):
                    chunks = [c async for c in stream_text("sys", "usr", client=client)]
                self.assertEqual(chunks, ["部分内容"])
                self.assertFalse(usage_err["tokens_reported"])
            finally:
                turn_usage.reset(tok)

        asyncio.run(run())

    def test_probe_json_mode_failure_cached_with_ttl_then_retries_and_recovers(self) -> None:
        async def run() -> None:
            now = [1000.0]
            attempts = 0
            should_fail = [True]

            async def _create(**kwargs: Any):
                nonlocal attempts
                attempts += 1
                if should_fail[0]:
                    raise RuntimeError("temporary 503")
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=types.SimpleNamespace(content='{"ok": true}'))],
                    usage=types.SimpleNamespace(total_tokens=9),
                )

            fake_oai = types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=_create)),
                close=AsyncMock(),
                is_closed=lambda: False,
            )
            client = LLMClient(
                enabled=True,
                base_url="https://ttl.example.com/v1",
                model="deepseek-chat",
                api_key="sk-ttl-test",
            )

            with (
                patch.object(llm, "AsyncOpenAI", return_value=fake_oai),
                patch.object(llm.time, "monotonic", side_effect=lambda: now[0]),
            ):
                # 1. Initial failure cached for 30s
                cap1 = await probe_json_mode(client)
                self.assertFalse(cap1.available)
                self.assertFalse(cap1.json_mode_supported)
                self.assertEqual(attempts, 1)
                self.assertIsNotNone(cached_json_mode_capability(client))

                # 2. Within 30s TTL -> returns cached failure without network call
                now[0] += 15.0
                cap2 = await probe_json_mode(client)
                self.assertEqual(cap2, cap1)
                self.assertEqual(attempts, 1)

                # 3. Past 30s TTL -> expires, retries endpoint, recovers & caches permanently
                now[0] += 20.0
                self.assertIsNone(cached_json_mode_capability(client))
                should_fail[0] = False
                cap3 = await probe_json_mode(client)
                self.assertTrue(cap3.available)
                self.assertTrue(cap3.json_mode_supported)
                self.assertEqual(attempts, 2)

                # 4. Success stays cached even far in the future until explicit reset
                now[0] += 3600.0
                cap4 = await probe_json_mode(client)
                self.assertTrue(cap4.json_mode_supported)
                self.assertEqual(attempts, 2)

                # 5. reset_llm_capability_cache forces a fresh probe
                reset_llm_capability_cache()
                cap5 = await probe_json_mode(client)
                self.assertTrue(cap5.json_mode_supported)
                self.assertEqual(attempts, 3)

        asyncio.run(run())


class SQLiteSessionMemoryAndEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "chat_memory.db"
        reset_chat_history_store()

    def tearDown(self) -> None:
        reset_chat_history_store()
        self._tmpdir.cleanup()

    def test_sqlite_memory_and_evidence_tables_persistence_isolation_and_cascade_delete(self) -> None:
        store = ChatHistoryStore(db_path=self.db_path)

        # Verify tables & index exist in schema
        conn = sqlite3.connect(str(self.db_path))
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            indexes = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("chat_session_memory", tables)
            self.assertIn("chat_evidence", tables)
            self.assertIn("idx_chat_evidence_session_created", indexes)
        finally:
            conn.close()

        # Upsert memory & save evidence BEFORE save_turn (must auto-upsert parent chat_sessions stub!)
        self.assertIsNone(store.get_session_memory("sess-mem-1"))
        saved_mem = store.upsert_session_memory(
            "sess-mem-1",
            summary="较早讨论了杨浦区充电负荷",
            active_state={"district": "杨浦区", "metric": "charge_load_kw"},
            messages=[{"turn_id": "t1", "user": "杨浦区负荷", "assistant": "7820 kW", "memo": "日均负荷"}],
            pause={"slot": "metric", "turn_id": "t1"},
        )
        self.assertEqual(saved_mem["summary"], "较早讨论了杨浦区充电负荷")
        self.assertEqual(saved_mem["active_state"]["district"], "杨浦区")
        self.assertEqual(saved_mem["pause"]["slot"], "metric")

        # Partial upsert updates pause without clobbering summary/messages/active_state
        cleared = store.upsert_session_memory("sess-mem-1", pause={})
        self.assertEqual(cleared["pause"], {})
        self.assertEqual(cleared["summary"], "较早讨论了杨浦区充电负荷")
        self.assertEqual(len(cleared["messages"]), 1)

        # Save evidence with raw rows + NaN sanitization
        ev_payload = {
            "evidence_id": "ev-1",
            "task_id": "q1",
            "question": "长海路街道最新完整窗口负荷",
            "actual_source": "cpw_app.rt_grid_15min",
            "expected_source": "realtime",
            "mode": "real",
            "strategy": "tool_lookup",
            "scope": {"district": "杨浦区", "street": "长海路街道"},
            "window": {"date": "2026-09-07", "slot": 73},
            "coverage": {"grid_count": 34, "truncated": False},
            "unit": "kW",
            "metric": "charge_load_kw",
            "status": "ok",
            "rows": [
                {"grid_id": "125_120", "charge_load_kw": 138.8},
                {"grid_id": "125_121", "charge_load_kw": float("nan")},
            ],
        }
        saved_ev = store.save_evidence("sess-mem-1", "t1", "q1", "ev-1", ev_payload)
        self.assertEqual(len(saved_ev["rows"]), 2)
        self.assertIsNone(saved_ev["rows"][1]["charge_load_kw"])

        # Cross-session isolation
        self.assertIsNone(store.get_evidence("sess-other", "ev-1"))
        with self.assertRaises(ValueError):
            store.save_evidence("sess-other", "t9", "q1", "ev-1", {"rows": []})

        # Subsequent save_turn upgrades stub title cleanly
        store.save_turn(
            session_id="sess-mem-1",
            turn_id="t1",
            question="长海路街道最新负荷怎样？",
            date="2026-09-07",
            result={"status": "answered", "answer": "当前负荷正常。"},
        )

        # Simulate restart with fresh store instance
        reloaded = ChatHistoryStore(db_path=self.db_path)
        sess_info = reloaded.get_session("sess-mem-1")
        self.assertIsNotNone(sess_info)
        assert sess_info is not None
        self.assertEqual(sess_info["title"], "长海路街道最新负荷怎样？")

        full_ev = reloaded.get_evidence("sess-mem-1", "ev-1")
        self.assertIsNotNone(full_ev)
        assert full_ev is not None
        self.assertEqual(len(full_ev["rows"]), 2)

        ev_index = reloaded.list_session_evidence_index("sess-mem-1", limit=20)
        self.assertEqual(len(ev_index), 1)
        item = ev_index[0]
        self.assertNotIn("rows", item)
        self.assertEqual(
            set(item.keys()),
            {
                "evidence_id",
                "turn_id",
                "task_id",
                "question",
                "actual_source",
                "expected_source",
                "mode",
                "strategy",
                "scope",
                "window",
                "coverage",
                "unit",
                "metric",
                "status",
                "row_count",
                "created_at",
            },
        )
        self.assertEqual(item["row_count"], 2)
        self.assertEqual(item["metric"], "charge_load_kw")
        self.assertEqual(item["strategy"], "tool_lookup")

        # Cascade delete removes chat_turns, chat_session_memory, and chat_evidence
        self.assertTrue(reloaded.delete_session("sess-mem-1"))
        self.assertIsNone(reloaded.get_session_memory("sess-mem-1"))
        self.assertIsNone(reloaded.get_evidence("sess-mem-1", "ev-1"))
        self.assertEqual(reloaded.list_session_evidence_index("sess-mem-1"), [])

        conn = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM chat_session_memory WHERE session_id='sess-mem-1'").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM chat_evidence WHERE session_id='sess-mem-1'").fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_thread_safe_concurrent_memory_and_evidence_writes(self) -> None:
        store = ChatHistoryStore(db_path=self.db_path)

        def _write(idx: int) -> str:
            store.upsert_session_memory(
                "sess-conc",
                summary=f"sum-{idx}",
                active_state={"turn": idx},
                messages=[{"turn_id": f"t-{idx}", "user": f"u-{idx}", "assistant": f"a-{idx}", "memo": ""}],
                pause={},
            )
            store.save_evidence(
                "sess-conc",
                f"t-{idx}",
                "q1",
                f"ev-conc-{idx}",
                {"question": f"q-{idx}", "rows": [{"v": idx}]},
            )
            return f"ev-conc-{idx}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(_write, range(12)))
        self.assertEqual(len(ids), 12)
        self.assertEqual(len(store.list_session_evidence_index("sess-conc", limit=20)), 12)


class SessionMemoryManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "manager.db"
        self.store = ChatHistoryStore(db_path=self.db_path)
        self.mgr = SessionMemoryManager(store=self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def test_ten_turn_rolling_compression_and_evidence_retrieval(self) -> None:
        async def run() -> None:
            empty = self.mgr.load("sess-roll")
            self.assertEqual(
                empty,
                {"messages": [], "summary": "", "active_state": {}, "evidence_index": [], "pause": {}},
            )

            districts = [
                "浦东新区",
                "杨浦区",
                "闵行区",
                "嘉定区",
                "徐汇区",
                "静安区",
                "松江区",
                "宝山区",
                "青浦区",
                "奉贤区",
            ]
            for idx, dist in enumerate(districts, start=1):
                ev_records = [
                    {
                        "evidence_id": f"ev-roll-{idx}",
                        "task_id": "q1",
                        "question": f"{dist}充电量前五街道",
                        "actual_source": "cpw_app.ads_street_daily",
                        "expected_source": "mysql",
                        "mode": "real",
                        "strategy": "semantic",
                        "scope": {"district": dist},
                        "window": {"date": "2026-09-07"},
                        "coverage": {"truncated": False},
                        "unit": "kWh",
                        "metric": "energy_kwh",
                        "status": "ok",
                        "rows": [{"street": f"{dist}街道{r}", "energy_kwh": 1000.0 + r} for r in range(5)],
                    }
                ]
                await self.mgr.append_turn(
                    "sess-roll",
                    f"turn-{idx}",
                    user_message=f"{dist}充电量前五街道",
                    assistant_answer=f"{dist}最高街道为{dist}街道4，日充电量 1004 kWh。",
                    memo=f"{dist} Top5 街道日充电量",
                    active_state={"district": dist, "metric": "energy_kwh"},
                    evidence_records=ev_records,
                )

            # Reload via a brand new SessionMemoryManager to verify SQLite durability
            reloaded_mgr = SessionMemoryManager(store=ChatHistoryStore(db_path=self.db_path))
            mem = reloaded_mgr.load("sess-roll")

            # Last 8 turns kept verbatim (turn-3..turn-10)
            self.assertEqual(len(mem["messages"]), 8)
            self.assertEqual([m["turn_id"] for m in mem["messages"]], [f"turn-{i}" for i in range(3, 11)])
            self.assertEqual(set(mem["messages"][0].keys()), {"turn_id", "user", "assistant", "memo"})

            # Older turns (turn-1: 浦东新区, turn-2: 杨浦区) rolled into summary
            self.assertTrue(mem["summary"])
            self.assertIn("浦东新区", mem["summary"])
            self.assertIn("杨浦区", mem["summary"])
            self.assertEqual(mem["active_state"], {"district": "奉贤区", "metric": "energy_kwh"})

            # Evidence index omits raw rows, while get_evidence returns full rows
            self.assertEqual(len(mem["evidence_index"]), 10)
            for idx_item in mem["evidence_index"]:
                self.assertNotIn("rows", idx_item)
                self.assertEqual(idx_item["row_count"], 5)

            full_ev_1 = reloaded_mgr.get_evidence("sess-roll", "ev-roll-1")
            self.assertIsNotNone(full_ev_1)
            assert full_ev_1 is not None
            self.assertEqual(len(full_ev_1["rows"]), 5)
            self.assertEqual(full_ev_1["rows"][0]["street"], "浦东新区街道0")

            # Pause save & clear do not clobber messages or summary
            reloaded_mgr.save_pause("sess-roll", {"turn_id": "turn-11", "slot": "street", "options": ["长海路街道"]})
            self.assertEqual(reloaded_mgr.load("sess-roll")["pause"]["slot"], "street")
            reloaded_mgr.clear_pause("sess-roll")
            after_clear = reloaded_mgr.load("sess-roll")
            self.assertEqual(after_clear["pause"], {})
            self.assertEqual(len(after_clear["messages"]), 8)
            self.assertIn("浦东新区", after_clear["summary"])

            # clear_pause on unknown session does not create phantom session
            reloaded_mgr.clear_pause("sess-never-created")
            self.assertIsNone(reloaded_mgr.store.get_session("sess-never-created"))

        asyncio.run(run())

    def test_rolling_summary_is_local_even_with_model_client(self) -> None:
        async def run() -> None:
            mgr = SessionMemoryManager(store=self.store, window_size=2)
            client = LLMClient(enabled=True, api_key="sk-summary-test", model="deepseek-chat")

            with patch(
                "app.agents.llm.generate_json",
                new=AsyncMock(side_effect=AssertionError("memory must not invoke a model")),
            ) as mock_gen:
                for i in range(1, 4):
                    await mgr.append_turn(
                        "sess-llm-sum",
                        f"t-{i}",
                        user_message=f"问题 {i}",
                        assistant_answer=f"回答 {i}",
                        memo=f"备忘 {i}",
                        llm_client=client,
                    )

            mock_gen.assert_not_awaited()
            loaded = mgr.load("sess-llm-sum")
            self.assertEqual([m["turn_id"] for m in loaded["messages"]], ["t-2", "t-3"])
            self.assertIn("问题 1", loaded["summary"])
            self.assertIn("回答 1", loaded["summary"])
            self.assertNotIn("问题 2", loaded["summary"])

        asyncio.run(run())


class SchemaAndSettingsCompatibilityTests(unittest.TestCase):
    def test_chat_schemas_and_settings_unified_compatibility(self) -> None:
        # ChatTurnRequest accepts omitted/null/legacy mode & optional parent fields
        req_minimal = ChatTurnRequest(session_id="s1", message="浦东新区充电量前五")
        self.assertEqual(req_minimal.mode, "auto")
        self.assertIsNone(req_minimal.parent_turn_id)
        self.assertIsNone(req_minimal.parent_output_id)

        req_null_mode = ChatTurnRequest(session_id="s1", message="hi", mode=None)
        self.assertEqual(req_null_mode.mode, "auto")

        req_legacy = ChatTurnRequest(
            session_id="s1",
            message="杨浦区呢",
            mode="strict",
            parent_turn_id="t1",
            parent_output_id="main",
        )
        self.assertEqual(req_legacy.mode, "strict")
        self.assertEqual(req_legacy.parent_turn_id, "t1")

        # Evidence includes optional metric, strategy, certified, question
        ev = Evidence(
            evidence_id="ev-1",
            task_id="q1",
            expected_source="mysql",
            actual_source="cpw_app.ads_street_daily",
            mode="real",
            metric="energy_kwh",
            strategy="semantic",
            certified=True,
            question="浦东新区充电量前五街道",
        )
        self.assertEqual(ev.metric, "energy_kwh")
        self.assertEqual(ev.strategy, "semantic")
        self.assertTrue(ev.certified)
        self.assertEqual(ev.question, "浦东新区充电量前五街道")

        # Defaults work when omitted
        ev_min = Evidence(
            evidence_id="ev-2",
            task_id="q2",
            expected_source="mysql",
            actual_source="cpw_app.dws_panel",
            mode="mock",
        )
        self.assertEqual(ev_min.metric, "")
        self.assertEqual(ev_min.strategy, "")
        self.assertTrue(ev_min.certified)
        self.assertEqual(ev_min.question, "")

        # ChatTurnData supports unified outputs without requiring mode or graph_version="v1"
        out = ChatOutput(
            output_id="o1",
            title="浦东新区街道排行",
            status="ok",
            query_method="semantic",
            answer="前五街道如表所示。",
            evidence=[ev],
        )
        data = ChatTurnData(
            session_id="s1",
            turn_id="t1",
            answer="前五街道如表所示。",
            status="partial",
            mode=None,
            graph_version="unified",
            outputs=[out],
        )
        self.assertEqual(data.status, "partial")
        self.assertIsNone(data.mode)
        self.assertEqual(data.graph_version, "unified")
        self.assertEqual(len(data.outputs), 1)

        # AgentSettings safely ignores extra env keys and exposes unified defaults
        cfg = AgentSettings(llm_enabled=False, unknown_legacy_env_key="ignored")  # type: ignore[call-arg]
        self.assertEqual(cfg.chat_memory_window, 8)
        self.assertEqual(cfg.chat_evidence_index_limit, 20)
        self.assertEqual(cfg.chat_max_tasks, 6)
        self.assertEqual(cfg.llm_probe_failure_ttl_sec, 30.0)


if __name__ == "__main__":
    unittest.main()
