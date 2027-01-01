"""Comprehensive ASGI & unit tests for BE-M5: `/api/v1/chat/turn` JSON/NDJSON & heartbeat."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.orchestrator import AgentOrchestrator  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.api.v1 import chat as chat_api  # noqa: E402
from app.main import create_app  # noqa: E402


def _assert_no_nan_or_inf(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float at {path}: {obj}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan_or_inf(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_nan_or_inf(item, f"{path}[{idx}]")


from app.agents.local_ports import SamplePorts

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


class ChatApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._prev_db_path = os.environ.get("CHAT_HISTORY_DB_PATH")
        os.environ["CHAT_HISTORY_DB_PATH"] = str(Path(self._tmpdir.name) / "test_chat_api.db")
        try:
            from app.agents.storage import reset_chat_history_store

            reset_chat_history_store()
        except Exception:
            pass
        self.app = create_app()

    def tearDown(self) -> None:
        try:
            from app.agents.storage import reset_chat_history_store

            reset_chat_history_store()
        except Exception:
            pass
        if self._prev_db_path is None:
            os.environ.pop("CHAT_HISTORY_DB_PATH", None)
        else:
            os.environ["CHAT_HISTORY_DB_PATH"] = self._prev_db_path
        self._tmpdir.cleanup()

    def test_exact_27_routes_preserved(self) -> None:
        openapi_paths = self.app.openapi()["paths"]
        actual_ops: set[tuple[str, str]] = set()
        for path, methods in openapi_paths.items():
            for method in methods:
                if method.lower() in ("get", "post", "put", "delete", "patch"):
                    actual_ops.add((method.upper(), path))
        self.assertEqual(len(actual_ops), 27)
        self.assertIn(("POST", "/api/v1/chat/turn"), actual_ops)

    def test_with_heartbeat_keeps_anext_alive_and_emits_single_terminal_event(self) -> None:
        self.assertEqual(chat_api.DEFAULT_HEARTBEAT_SEC, 5.0)

        cancelled_flag = False
        closed_flag = False
        anext_runs = 0

        async def slow_events() -> AsyncIterator[dict[str, Any]]:
            nonlocal cancelled_flag, closed_flag, anext_runs
            try:
                yield {"type": "start", "request_id": "req_hb", "session_id": "s", "turn_id": "t", "contract_version":2}
                anext_runs += 1
                try:
                    await asyncio.sleep(0.14)
                except asyncio.CancelledError:
                    cancelled_flag = True
                    raise
                yield {"type": "final", "meta": {"request_id": "req_hb"}, "data": {"status": "answered"}}
                # Extra trailing event after terminal must never be emitted as a second terminal event
                yield {"type": "final", "meta": {"request_id": "req_hb"}, "data": {"status": "answered"}}
            finally:
                closed_flag = True

        async def collect() -> list[dict[str, Any]]:
            out = []
            async for line in chat_api.with_heartbeat(slow_events(), every=0.04, request_id="req_hb"):
                self.assertTrue(line.endswith("\n"))
                out.append(json.loads(line))
            return out

        parsed = asyncio.run(collect())
        self.assertFalse(cancelled_flag, "with_heartbeat must NOT cancel pending anext task on timeout")
        self.assertTrue(closed_flag)
        self.assertEqual(anext_runs, 1)

        heartbeats = [e for e in parsed if e["type"] == "heartbeat"]
        self.assertGreaterEqual(len(heartbeats), 2)
        for hb in heartbeats:
            self.assertIn("t", hb)
            self.assertTrue(hb["t"])

        terminal = [e for e in parsed if e["type"] in ("final", "error")]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["type"], "final")

    def test_with_heartbeat_api_streaming_and_fault_termination_rules(self) -> None:
        # 1. End-to-end ASGI streaming with heartbeat using patched short heartbeat interval
        orc = AgentOrchestrator(ports=SamplePorts(delays={"hbase":0.14}), settings=AgentSettings(llm_enabled=False))
        with (
            patch("app.api.v1.chat.get_default_orchestrator", return_value=orc),
            patch.object(chat_api, "DEFAULT_HEARTBEAT_SEC", 0.04),
        ):
            resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"contract_version":2, "session_id": "hb-api", "message": "18点全市充电负荷是多少？"},
                    headers={"Accept": "application/x-ndjson"},
                )
            )
        self.assertEqual(resp["status"], 200)
        events = [json.loads(line) for line in resp["raw_body"].splitlines() if line.strip()]
        self.assertGreaterEqual(sum(1 for e in events if e["type"] == "heartbeat"), 2)
        terminal = [e for e in events if e["type"] in ("final", "error")]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["type"], "final")

        # 2. Iterator stopping without terminal event -> emits exactly ONE error event
        async def empty_stop() -> AsyncIterator[dict[str, Any]]:
            yield {"type": "start", "request_id": "req_empty"}

        async def run_empty() -> list[dict[str, Any]]:
            return [json.loads(line) async for line in chat_api.with_heartbeat(empty_stop(), every=0.05, request_id="req_empty")]

        empty_events = asyncio.run(run_empty())
        empty_term = [e for e in empty_events if e["type"] in ("final", "error")]
        self.assertEqual(len(empty_term), 1)
        self.assertEqual(empty_term[0]["type"], "error")
        self.assertEqual(empty_term[0]["error"]["code"], "INTERNAL_ERROR")
        self.assertEqual(empty_term[0]["error"]["request_id"], "req_empty")

        # 3. Iterator raising exception mid-stream -> emits exactly ONE error event & closes cleanly
        closed_on_err = False

        async def boom_stream() -> AsyncIterator[dict[str, Any]]:
            nonlocal closed_on_err
            try:
                yield {"type": "start", "request_id": "req_boom"}
                raise RuntimeError("boom")
            finally:
                closed_on_err = True

        async def run_boom() -> list[dict[str, Any]]:
            return [json.loads(line) async for line in chat_api.with_heartbeat(boom_stream(), every=0.05, request_id="req_boom")]

        boom_events = asyncio.run(run_boom())
        self.assertTrue(closed_on_err)
        boom_term = [e for e in boom_events if e["type"] in ("final", "error")]
        self.assertEqual(len(boom_term), 1)
        self.assertEqual(boom_term[0]["type"], "error")
        self.assertEqual(boom_term[0]["error"]["code"], "INTERNAL_ERROR")
