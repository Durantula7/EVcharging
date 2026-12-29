"""Whole-repo framework & v1.2 contract smoke tests (aligned with 开发与协作指南.md v1.2)."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


async def _call_asgi(
    app,
    method: str,
    path: str,
    query_string: str = "",
    body_obj: dict | None = None,
) -> dict:
    body_bytes = json.dumps(body_obj).encode("utf-8") if body_obj is not None else b""
    headers = [(b"content-type", b"application/json")] if body_obj is not None else []
    sent_body = False

    async def receive() -> dict:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    msgs: list[dict] = []

    async def send(msg: dict) -> None:
        msgs.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("utf-8"),
        "headers": headers,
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
        "payload": json.loads(raw_body.decode("utf-8")),
    }


class SharedBaseFrameworkTests(unittest.TestCase):
    """Named to stay directly compatible with 开发与协作指南.md v1.2 §12.2 verification command."""

    def test_resolve_all_ods_and_dim_files(self) -> None:
        from app.data_sources.path_resolver import (
            DEFAULT_DATES,
            ODS_DOMAINS,
            list_all_ods_files,
            resolve_dim_files,
        )

        data_dir = REPO_ROOT / "01-数据"
        dim_files = resolve_dim_files(data_dir)
        self.assertEqual(
            set(dim_files.keys()),
            {"sh_grid_500m", "pile_info", "station_info", "grid_pile_profile"},
        )
        for name, path in dim_files.items():
            self.assertTrue(path.is_file(), f"Missing DIM file {name}: {path}")

        ods_files = list_all_ods_files(data_dir)
        self.assertEqual(set(ods_files.keys()), set(ODS_DOMAINS))
        total_files = 0
        for domain in ODS_DOMAINS:
            self.assertEqual(set(ods_files[domain].keys()), set(DEFAULT_DATES))
            for dt, path in ods_files[domain].items():
                self.assertTrue(path.is_file(), f"Missing ODS file {domain}/{dt}: {path}")
                total_files += 1
        self.assertEqual(total_files, 21)

        # Explicitly confirm 20260907 double-nested vehicle path resolved
        veh_0907 = ods_files["vehicle"]["20260907"]
        self.assertEqual(veh_0907.name, "vehicle_15min.csv")
        self.assertEqual(veh_0907.parent.name, "dt=20260907")
        self.assertEqual(veh_0907.parent.parent.name, "dt=20260907")

    def test_resolve_invalid_domain_or_date_raises(self) -> None:
        from app.data_sources.path_resolver import resolve_ods_file

        data_dir = REPO_ROOT / "01-数据"
        with self.assertRaises(ValueError):
            resolve_ods_file(data_dir, "unknown_domain", "20260907")
        with self.assertRaises(FileNotFoundError):
            resolve_ods_file(data_dir, "vehicle", "20991231")

    def test_ttl_cache_isolation_and_expiry(self) -> None:
        from app.cache import TTLCache

        cache = TTLCache()
        k1 = cache.make_key("overview", date="2026-09-07", district="杨浦区")
        k2 = cache.make_key("overview", date="2026-09-07", district="浦东新区")
        self.assertNotEqual(k1, k2)

        cache.set(k1, {"pile_count": 100}, ttl_sec=0.05)
        cache.set(k2, {"pile_count": 200}, ttl_sec=1.0)
        self.assertEqual(cache.get(k1), {"pile_count": 100})
        self.assertEqual(cache.get(k2), {"pile_count": 200})

        time.sleep(0.08)
        self.assertIsNone(cache.get(k1))
        self.assertEqual(cache.get(k2), {"pile_count": 200})

    def test_data_source_ports_protocol_signatures(self) -> None:
        from app.data_sources.ports import DataSourcePorts

        for method_name in ("select", "grid_get", "street_scan", "realtime_read", "forecast_read"):
            fn = getattr(DataSourcePorts, method_name, None)
            self.assertIsNotNone(fn, f"Missing DataSourcePorts.{method_name}")
            self.assertTrue(inspect.iscoroutinefunction(fn), f"{method_name} must be async")


class V12ContractT01Tests(unittest.TestCase):
    """T01 verification against all 27 operations and Section 10.2/10.3/10.4/10.5 rules."""

    def test_exact_27_v12_operations_registered(self) -> None:
        from app.main import create_app

        app = create_app()
        openapi_paths = app.openapi()["paths"]
        actual_ops: set[tuple[str, str]] = set()
        for path, methods in openapi_paths.items():
            for method in methods:
                if method.lower() in ("get", "post", "put", "delete", "patch"):
                    actual_ops.add((method.upper(), path))

        expected_ops: set[tuple[str, str]] = {
            # B (18)
            ("GET", "/api/v1/health"),
            ("GET", "/api/v1/meta/metrics"),
            ("GET", "/api/v1/history/overview"),
            ("GET", "/api/v1/history/heatmap"),
            ("GET", "/api/v1/history/rankings"),
            ("GET", "/api/v1/history/daily-trend"),
            ("GET", "/api/v1/history/pile-structure"),
            ("GET", "/api/v1/history/supply"),
            ("GET", "/api/v1/history/timeseries"),
            ("GET", "/api/v1/history/grid/{grid_id}"),
            ("GET", "/api/v1/history/quality"),
            ("GET", "/api/v1/realtime/overview"),
            ("GET", "/api/v1/realtime/heatmap"),
            ("GET", "/api/v1/realtime/timeseries"),
            ("GET", "/api/v1/realtime/alerts"),
            ("POST", "/api/v1/realtime/alerts/{alert_id}/ack"),
            ("GET", "/api/v1/realtime/rules"),
            ("PUT", "/api/v1/realtime/rules/{rule_id}"),
            # C (9)
            ("GET", "/api/v1/forecast/overview"),
            ("GET", "/api/v1/forecast/series"),
            ("GET", "/api/v1/forecast/heatmap"),
            ("GET", "/api/v1/forecast/grid/{grid_id}"),
            ("GET", "/api/v1/forecast/alerts"),
            ("POST", "/api/v1/forecast/alerts/{alert_id}/ack"),
            ("GET", "/api/v1/forecast/rules"),
            ("PUT", "/api/v1/forecast/rules/{rule_id}"),
            ("POST", "/api/v1/chat/turn"),
        }
        self.assertEqual(len(expected_ops), 27)
        self.assertEqual(
            actual_ops,
            expected_ops,
            f"Missing={sorted(expected_ops - actual_ops)} Extra={sorted(actual_ops - expected_ops)}",
        )

    def test_health_meta_metrics_and_error_envelopes_with_lifespan(self) -> None:
        from app.main import create_app

        app = create_app()

        async def run() -> dict[str, dict]:
            startup_done = asyncio.Event()
            shutdown_trigger = asyncio.Event()
            shutdown_done = asyncio.Event()

            async def l_recv() -> dict:
                if not startup_done.is_set():
                    return {"type": "lifespan.startup"}
                await shutdown_trigger.wait()
                return {"type": "lifespan.shutdown"}

            async def l_send(msg: dict) -> None:
                if msg["type"] == "lifespan.startup.complete":
                    startup_done.set()
                elif msg["type"] == "lifespan.shutdown.complete":
                    shutdown_done.set()

            ltask = asyncio.create_task(
                app({"type": "lifespan", "asgi": {"version": "3.0"}}, l_recv, l_send)
            )
            await asyncio.wait_for(startup_done.wait(), timeout=2.0)

            results = {
                "health": await _call_asgi(app, "GET", "/api/v1/health"),
                "metrics": await _call_asgi(app, "GET", "/api/v1/meta/metrics"),
                "bad_slot": await _call_asgi(app, "GET", "/api/v1/history/overview", "date=2026-09-07&slot=999"),
                "not_found": await _call_asgi(app, "GET", "/api/v1/does-not-exist"),
                "p0_rule": await _call_asgi(
                    app, "PUT", "/api/v1/realtime/rules/R-OVERLOAD", body_obj={"threshold": 0.2, "enabled": False}
                ),
                "bad_f_rule": await _call_asgi(
                    app, "PUT", "/api/v1/forecast/rules/F-OVERLOAD", body_obj={"threshold": 1.5}
                ),
            }

            shutdown_trigger.set()
            await asyncio.wait_for(shutdown_done.wait(), timeout=2.0)
            await ltask
            return results

        res = asyncio.run(run())

        # Health always returns 200; with live Docker MySQL it is ok/ok, otherwise partial/degraded.
        h = res["health"]
        self.assertEqual(h["status"], 200)
        self.assertIn("x-request-id", h["headers"])
        self.assertIn("x-elapsed-ms", h["headers"])
        data_status = h["payload"]["data"]["status"]
        self.assertIn(data_status, ("ok", "degraded"))
        self.assertEqual(h["payload"]["meta"]["status"], "ok" if data_status == "ok" else "partial")
        self.assertEqual(h["payload"]["data"]["version"], "1.2.0")
        self.assertIsInstance(h["payload"]["data"]["sources"], list)
        self.assertGreaterEqual(len(h["payload"]["data"]["sources"]), 5)
        mysql_src = next(s for s in h["payload"]["data"]["sources"] if s["name"] == "mysql")
        self.assertIn("connected", mysql_src)

        # GET /api/v1/meta/metrics returns exact fixed enums
        m = res["metrics"]
        self.assertEqual(m["status"], 200)
        self.assertEqual(len(m["payload"]["data"]["history_daily"]), 6)
        self.assertEqual(len(m["payload"]["data"]["history_slot"]), 6)
        self.assertEqual(len(m["payload"]["data"]["realtime"]), 5)
        self.assertEqual(len(m["payload"]["data"]["forecast"]), 3)

        # 422 / 404 / rule guards return unified {"error": {code, message, request_id, retryable}}
        for key, expected_status in (("bad_slot", 422), ("not_found", 404), ("p0_rule", 422), ("bad_f_rule", 422)):
            r = res[key]
            self.assertEqual(r["status"], expected_status, f"{key}: {r}")
            self.assertIn("error", r["payload"], f"{key} missing error envelope: {r['payload']}")
            err = r["payload"]["error"]
            for field in ("code", "message", "request_id", "retryable"):
                self.assertIn(field, err)


class RepoV12StructureTests(unittest.TestCase):
    """Verify exact v1.2 directory layout, zero stale folders, and 01-数据 git-ignore."""

    def test_legacy_paths_removed(self) -> None:
        for legacy in (
            "data_pipeline",
            "forecast",
            "training",
            "backend/app/routers",
            "backend/app/nl2sql",
            "docs/api-contract.md",
            "docs/metric-definitions.md",
            "docs/TASK_BREAKDOWN.md",
            "frontend/src/views",
            "sql/mysql",
            "sql/hive",
            "sql/hbase",
        ):
            self.assertFalse((REPO_ROOT / legacy).exists(), f"Stale artifact still exists: {legacy}")

    def test_v12_layout_files_exist(self) -> None:
        required = (
            "任务书.md",
            "开发与协作指南.md",
            "README.md",
            "docs/decisions.md",
            "infra/flink/window.sql",
            "realtime/gen_10s_stream.py",
            "realtime/rt_rule_config.csv",
            "sql/warehouse/.gitkeep",
            "sql/serving/.gitkeep",
            "sql/realtime/.gitkeep",
            "sql/forecast/.gitkeep",
            "scripts/forecast/.gitkeep",
            "backend/app/data_sources/ports.py",
            "backend/app/api/v1/meta.py",
            "backend/app/schemas/history.py",
            "backend/app/schemas/realtime.py",
            "backend/app/schemas/forecast.py",
            "backend/app/schemas/chat.py",
            "backend/app/agents/conversation/__init__.py",
            "backend/app/agents/hive/__init__.py",
            "backend/app/agents/data_agent/__init__.py",
            "backend/app/agents/business/__init__.py",
            "backend/app/agents/runtime/__init__.py",
            "backend/tests/common/__init__.py",
            "backend/tests/history/__init__.py",
            "backend/tests/realtime/__init__.py",
            "backend/tests/agents/test_agents_contract.py",
            "backend/tests/forecast/test_forecast_contract.py",
            "frontend/src/components/layout/NavBar.vue",
            "frontend/src/components/map/.gitkeep",
            "frontend/src/components/charts/.gitkeep",
            "frontend/src/pages/history/HistoryPage.vue",
            "frontend/src/pages/realtime/RealtimePage.vue",
            "frontend/src/pages/forecast/ForecastPage.vue",
            "frontend/src/pages/chat/ChatPage.vue",
            "frontend/tests/.gitkeep",
        )
        for rel in required:
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing required v1.2 file: {rel}")

    def test_raw_data_junction_ignored_by_git(self) -> None:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", "01-数据"],
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, "01-数据 must be ignored by .gitignore")


if __name__ == "__main__":
    unittest.main()
