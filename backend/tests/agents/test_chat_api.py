"""Comprehensive ASGI & unit tests for BE-M5: `/api/v1/chat/turn` JSON/NDJSON & heartbeat."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import unittest
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.hive.mysql_ro import DataSourceUnavailableError  # noqa: E402
from app.agents.orchestrator import AgentOrchestrator  # noqa: E402
from app.agents.settings import AgentSettings  # noqa: E402
from app.api.v1 import chat as chat_api  # noqa: E402
from app.data_sources.ports import (  # noqa: E402
    ForecastReadKind,
    PortQueryResult,
    RealtimeReadKind,
    SqlEngine,
)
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


class ApiFakePorts:
    """In-memory DataSourcePorts double for HTTP/ASGI endpoint tests."""

    def __init__(
        self,
        *,
        fail_select: Exception | None = None,
        fail_hbase: Exception | None = None,
        fail_realtime: Exception | None = None,
        fail_forecast: Exception | None = None,
        delay_sec: float = 0.0,
    ) -> None:
        self.fail_select = fail_select
        self.fail_hbase = fail_hbase
        self.fail_realtime = fail_realtime
        self.fail_forecast = fail_forecast
        self.delay_sec = delay_sec

    async def select(
        self,
        engine: SqlEngine,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_s: int = 10,
        limit: int = 500,
    ) -> PortQueryResult:
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.fail_select is not None:
            raise self.fail_select

        sql_l = sql.lower()
        if "from `dim_pile_info`" in sql_l:
            return PortQueryResult(
                rows=[{"pile_count": 56708}],
                source="cpw_app.dim_pile_info",
                data_time=None,
                mode="real",
                elapsed_ms=1.1,
            )
        if "from `ads_district_supply`" in sql_l:
            if "avg_charge_load_kw" in sql_l or "energy_kwh / 24" in sql_l:
                return PortQueryResult(
                    rows=[{"district": "杨浦区", "avg_charge_load_kw": 7820.5}],
                    source="cpw_app.ads_district_supply",
                    data_time="2026-09-07",
                    mode="real",
                    elapsed_ms=1.5,
                )
            return PortQueryResult(
                rows=[
                    {"district": "浦东新区", "pile_count": 14200},
                    {"district": "闵行区", "pile_count": 7800},
                    {"district": "嘉定区", "pile_count": 5300},
                    {"district": "杨浦区", "pile_count": 4100},
                    {"district": "松江区", "pile_count": 3900},
                ],
                source="cpw_app.ads_district_supply",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=2.0,
            )
        if "from `dws_panel`" in sql_l:
            return PortQueryResult(
                rows=[{"charge_load_kw": 170906.0}],
                source="cpw_app.dws_panel",
                data_time="2026-09-07",
                mode="real",
                elapsed_ms=1.8,
            )
        return PortQueryResult(rows=[], source="cpw_app", data_time=None, mode="real", elapsed_ms=1.0)

    async def grid_get(self, grid_id: str) -> PortQueryResult:
        if self.fail_hbase is not None:
            raise self.fail_hbase
        return PortQueryResult(
            rows=[{"date": "2026-09-07", "grid_id": grid_id, "district": "杨浦区", "street": "长海路街道", "avg_charge_load_kw": 82.4}],
            source="HBase 未启用，回退 MySQL (cpw_app.ads_grid_heatmap)",
            data_time="2026-09-07",
            mode="real",
            elapsed_ms=2.0,
        )

    async def street_scan(
        self,
        district: str,
        street: str,
        date: str,
        *,
        daily: bool = False,
    ) -> PortQueryResult:
        if self.fail_hbase is not None:
            raise self.fail_hbase
        return PortQueryResult(
            rows=[{"date": date, "slot": 73, "charge_load_kw": 175.0}],
            source="HBase 未启用，回退 MySQL (cpw_app.dws_panel)",
            data_time=date,
            mode="real",
            elapsed_ms=2.0,
        )

    async def realtime_read(
        self,
        kind: RealtimeReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        if self.fail_realtime is not None:
            raise self.fail_realtime
        return PortQueryResult(rows=[], source="cpw_app.rt_grid_15min", data_time=None, mode="real", elapsed_ms=1.0)

    async def forecast_read(
        self,
        kind: ForecastReadKind,
        filters: dict[str, Any] | None = None,
    ) -> PortQueryResult:
        if self.fail_forecast is not None:
            raise self.fail_forecast
        return PortQueryResult(rows=[], source="cpw_app.ads_forecast", data_time=None, mode="real", elapsed_ms=1.0)


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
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
        "query_string": b"",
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

    def test_json_and_ndjson_content_negotiation_match_payload(self) -> None:
        orc = AgentOrchestrator(ports=ApiFakePorts(), settings=AgentSettings(llm_enabled=False))

        with patch("app.api.v1.chat.get_default_orchestrator", return_value=orc):
            json_resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "api-s1", "message": "充电桩最多的五个区是哪些？"},
                    headers={"Accept": "application/json", "X-Request-Id": "req_json_1"},
                )
            )
            ndjson_resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "api-s2", "message": "充电桩最多的五个区是哪些？"},
                    headers={"Accept": "application/x-ndjson", "X-Request-Id": "req_ndjson_1"},
                )
            )

        self.assertEqual(json_resp["status"], 200)
        self.assertEqual(json_resp["headers"].get("x-request-id"), "req_json_1")
        json_payload = json.loads(json_resp["raw_body"])
        self.assertIn("meta", json_payload)
        self.assertIn("data", json_payload)
        self.assertEqual(json_payload["meta"]["request_id"], "req_json_1")
        self.assertEqual(json_payload["data"]["status"], "answered")
        self.assertEqual(json_payload["data"]["chart_type"], "bar_horizontal")
        _assert_no_nan_or_inf(json_payload)

        self.assertEqual(ndjson_resp["status"], 200)
        self.assertTrue(ndjson_resp["headers"].get("content-type", "").startswith("application/x-ndjson"))
        self.assertEqual(ndjson_resp["headers"].get("cache-control"), "no-cache")
        self.assertEqual(ndjson_resp["headers"].get("x-accel-buffering"), "no")
        self.assertEqual(ndjson_resp["headers"].get("x-request-id"), "req_ndjson_1")

        lines = [line for line in ndjson_resp["raw_body"].splitlines() if line.strip()]
        events = [json.loads(line) for line in lines]
        ev_types = [ev["type"] for ev in events]

        self.assertEqual(ev_types[0], "start")
        self.assertEqual(events[0]["request_id"], "req_ndjson_1")
        self.assertIn("step", ev_types)
        self.assertIn("plan", ev_types)
        self.assertIn("trace", ev_types)
        self.assertIn("partial", ev_types)

        terminal_events = [ev for ev in events if ev["type"] in ("final", "error")]
        self.assertEqual(len(terminal_events), 1)
        self.assertEqual(terminal_events[0]["type"], "final")
        self.assertEqual(ev_types[-1], "final")

        final_ev = terminal_events[0]
        self.assertEqual(final_ev["meta"]["request_id"], "req_ndjson_1")
        for comparable_key in (
            "intent",
            "answer",
            "chart_type",
            "chart",
            "sources",
            "plan",
            "sql",
            "status",
            "table",
            "chart_spec",
            "semantic",
            "link",
        ):
            self.assertEqual(final_ev["data"][comparable_key], json_payload["data"][comparable_key])

        # Verify structured title & tags on live NDJSON step events match final & JSON payloads
        live_step_events = [ev for ev in events if ev["type"] == "step"]
        self.assertGreaterEqual(len(live_step_events), 5)
        live_by_stage: dict[str, dict[str, Any]] = {}
        for ev in live_step_events:
            self.assertIsInstance(ev.get("title"), str)
            self.assertTrue(ev["title"].strip(), ev)
            self.assertIsInstance(ev.get("tags"), list)
            live_by_stage[ev["stage"]] = ev

        final_steps = final_ev["data"]["steps"]
        json_steps = json_payload["data"]["steps"]
        self.assertEqual(
            [(s["stage"], s["status"], s["title"], s["tags"]) for s in final_steps],
            [(s["stage"], s["status"], s["title"], s["tags"]) for s in json_steps],
        )
        for st in final_steps:
            self.assertIn(st["stage"], live_by_stage)
            self.assertEqual(st["title"], live_by_stage[st["stage"]]["title"])
            self.assertEqual(st["tags"], live_by_stage[st["stage"]]["tags"])

    def test_with_heartbeat_keeps_anext_alive_and_emits_single_terminal_event(self) -> None:
        self.assertEqual(chat_api.DEFAULT_HEARTBEAT_SEC, 5.0)

        cancelled_flag = False
        closed_flag = False
        anext_runs = 0

        async def slow_events() -> AsyncIterator[dict[str, Any]]:
            nonlocal cancelled_flag, closed_flag, anext_runs
            try:
                yield {"type": "start", "request_id": "req_hb", "session_id": "s", "turn_id": "t", "mode": "strict"}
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
        orc = AgentOrchestrator(ports=ApiFakePorts(delay_sec=0.14), settings=AgentSettings(llm_enabled=False))
        with (
            patch("app.api.v1.chat.get_default_orchestrator", return_value=orc),
            patch.object(chat_api, "DEFAULT_HEARTBEAT_SEC", 0.04),
        ):
            resp = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "hb-api", "message": "18点全市充电负荷是多少？"},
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

    def test_clarify_and_resume_flow_over_http(self) -> None:
        orc = AgentOrchestrator(ports=ApiFakePorts(), settings=AgentSettings(llm_enabled=False))

        with patch("app.api.v1.chat.get_default_orchestrator", return_value=orc):
            step1 = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "http-clarify-1", "message": "杨浦区的负荷是多少？"},
                )
            )
            self.assertEqual(step1["status"], 200)
            p1 = json.loads(step1["raw_body"])
            self.assertEqual(p1["data"]["status"], "clarify")
            turn_id = p1["data"]["turn_id"]
            self.assertEqual(p1["data"]["clarify"]["slot"], "metric")

            step2 = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={
                        "session_id": "http-clarify-1",
                        "message": "日均充电负荷 (kW)",
                        "resume": {"turn_id": turn_id, "choice_id": "avg_charge_load_kw"},
                    },
                    headers={"Accept": "application/x-ndjson"},
                )
            )

        self.assertEqual(step2["status"], 200)
        events = [json.loads(line) for line in step2["raw_body"].splitlines() if line.strip()]
        terminal = [e for e in events if e["type"] in ("final", "error")]
        self.assertEqual(len(terminal), 1)
        self.assertEqual(terminal[0]["type"], "final")
        self.assertEqual(terminal[0]["data"]["status"], "answered")
        self.assertEqual(terminal[0]["data"]["turn_id"], turn_id)
        self.assertIn("7,820.5", terminal[0]["data"]["answer"])

    def test_error_envelopes_422_504_timeout_and_unavailable_mysql(self) -> None:
        # 1. 422 validation error envelope on invalid payload
        bad_req = asyncio.run(
            _call_asgi(
                self.app,
                "POST",
                "/api/v1/chat/turn",
                body_obj={"session_id": "val-s1", "message": ""},
                headers={"X-Request-Id": "req_val_422"},
            )
        )
        self.assertEqual(bad_req["status"], 422)
        bad_payload = json.loads(bad_req["raw_body"])
        self.assertEqual(bad_payload["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(bad_payload["error"]["request_id"], "req_val_422")
        self.assertFalse(bad_payload["error"]["retryable"])

        # 2. 504 QUERY_TIMEOUT in JSON mode and `error` terminal event in NDJSON mode
        slow_orc = AgentOrchestrator(
            ports=ApiFakePorts(delay_sec=0.25),
            settings=AgentSettings(llm_enabled=False, chat_turn_timeout_sec=1),
        )
        slow_orc.settings.chat_turn_timeout_sec = 0.05  # type: ignore[assignment]

        with patch("app.api.v1.chat.get_default_orchestrator", return_value=slow_orc):
            to_json = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "to-json", "message": "18点全市充电负荷是多少？"},
                    headers={"Accept": "application/json", "X-Request-Id": "req_to_json"},
                )
            )
            to_ndjson = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "to-ndjson", "message": "18点全市充电负荷是多少？"},
                    headers={"Accept": "application/x-ndjson", "X-Request-Id": "req_to_ndjson"},
                )
            )

        self.assertEqual(to_json["status"], 504)
        to_json_payload = json.loads(to_json["raw_body"])
        self.assertEqual(to_json_payload["error"]["code"], "QUERY_TIMEOUT")
        self.assertEqual(to_json_payload["error"]["request_id"], "req_to_json")
        self.assertTrue(to_json_payload["error"]["retryable"])

        self.assertEqual(to_ndjson["status"], 200)
        to_events = [json.loads(line) for line in to_ndjson["raw_body"].splitlines() if line.strip()]
        to_term = [e for e in to_events if e["type"] in ("final", "error")]
        self.assertEqual(len(to_term), 1)
        self.assertEqual(to_term[0]["type"], "error")
        self.assertEqual(to_term[0]["error"]["code"], "QUERY_TIMEOUT")
        self.assertEqual(to_term[0]["error"]["request_id"], "req_to_ndjson")
        self.assertTrue(to_term[0]["error"]["retryable"])

        # 3. Unavailable MySQL returns graceful `final` with meta.status="unavailable" and zero fabricated rows
        down_ports = ApiFakePorts(
            fail_select=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_hbase=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_realtime=DataSourceUnavailableError("MySQL 1045 Access denied"),
            fail_forecast=DataSourceUnavailableError("MySQL 1045 Access denied"),
        )
        down_orc = AgentOrchestrator(ports=down_ports, settings=AgentSettings(llm_enabled=False))

        with patch("app.api.v1.chat.get_default_orchestrator", return_value=down_orc):
            down_json = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "down-json", "message": "18点全市充电负荷是多少？"},
                )
            )
            down_ndjson = asyncio.run(
                _call_asgi(
                    self.app,
                    "POST",
                    "/api/v1/chat/turn",
                    body_obj={"session_id": "down-ndjson", "message": "18点全市充电负荷是多少？"},
                    headers={"Accept": "application/x-ndjson"},
                )
            )

        self.assertEqual(down_json["status"], 200)
        down_payload = json.loads(down_json["raw_body"])
        self.assertIn(down_payload["meta"]["status"], ("unavailable", "partial"))
        self.assertEqual(down_payload["data"]["status"], "answered")
        self.assertEqual(down_payload["data"]["table"]["rows"], [])
        self.assertEqual(down_payload["data"]["table"]["row_count"], 0)
        _assert_no_nan_or_inf(down_payload)

        down_events = [json.loads(line) for line in down_ndjson["raw_body"].splitlines() if line.strip()]
        down_term = [e for e in down_events if e["type"] in ("final", "error")]
        self.assertEqual(len(down_term), 1)
        self.assertEqual(down_term[0]["type"], "final")
        self.assertIn(down_term[0]["meta"]["status"], ("unavailable", "partial"))
        self.assertEqual(down_term[0]["data"]["table"]["rows"], [])
        _assert_no_nan_or_inf(down_term[0])


if __name__ == "__main__":
    unittest.main()
