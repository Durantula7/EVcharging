"""Framework smoke tests (compatible with both `python -m unittest` and `pytest`)."""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class SharedBaseFrameworkTests(unittest.TestCase):
    """Task 2: Shared backend base, path resolver, TTL cache, and offline healthz."""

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

        # Confirm double-nested vehicle paths for 20260903..20260907 are resolved cleanly
        veh_0907 = ods_files["vehicle"]["20260907"]
        self.assertEqual(veh_0907.name, "vehicle_15min.csv")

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
        k1 = cache.make_key("overview", dt="2026-09-07", district="杨浦区")
        k2 = cache.make_key("overview", dt="2026-09-07", district="浦东新区")
        self.assertNotEqual(k1, k2)

        cache.set(k1, {"pile_cnt": 100}, ttl_sec=0.05)
        cache.set(k2, {"pile_cnt": 200}, ttl_sec=1.0)
        self.assertEqual(cache.get(k1), {"pile_cnt": 100})
        self.assertEqual(cache.get(k2), {"pile_cnt": 200})

        time.sleep(0.08)
        self.assertIsNone(cache.get(k1))
        self.assertEqual(cache.get(k2), {"pile_cnt": 200})

    def test_fastapi_healthz_without_db(self) -> None:
        from app.main import create_app

        app = create_app()
        # Invoke ASGI directly without requiring httpx or live MySQL
        messages: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg: dict) -> None:
            messages.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/healthz",
            "raw_path": b"/api/healthz",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        asyncio.run(app(scope, receive, send))

        start = next(m for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in start["headers"]}

        self.assertEqual(start["status"], 200)
        self.assertIn("x-request-id", headers)
        self.assertIn("x-elapsed-ms", headers)

        import json

        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["data"]["status"], "ok")
        self.assertIn("meta", payload)
        self.assertIn("source", payload["meta"])


class RoleBAndRoleCSkeletonTests(unittest.TestCase):
    """Task 3: Role B (training + forecast) & Role C (agents + chat) contracts."""

    def test_training_metrics_and_warning_rules(self) -> None:
        from training.baseline import compute_metrics
        from training.swin_moe_model import SwinMoEConfig
        from training.warning_engine import WarningThreshold, evaluate_grid_warning

        cfg = SwinMoEConfig()
        self.assertEqual(cfg.in_channels, 82)
        self.assertEqual(cfg.depth, 24)
        self.assertEqual(cfg.moe_layers, (5, 11, 17, 23))

        metrics = compute_metrics([100.0, 200.0], [110.0, 180.0])
        self.assertAlmostEqual(metrics["wape"], 30.0 / 300.0, places=6)
        self.assertAlmostEqual(metrics["mae"], 15.0, places=6)
        self.assertAlmostEqual(metrics["rmse"], (500.0 / 2.0) ** 0.5, places=6)

        default_t = WarningThreshold()
        self.assertEqual(
            evaluate_grid_warning(498.0, 520.0, 10.0, 50, default_t),
            "overload",
        )
        self.assertEqual(
            evaluate_grid_warning(100.0, 520.0, 46.0, 50, default_t),
            "queue",
        )
        self.assertEqual(
            evaluate_grid_warning(100.0, 520.0, 10.0, 50, default_t),
            "normal",
        )
        self.assertEqual(
            evaluate_grid_warning(None, 520.0, 10.0, 50, default_t),
            "missing",
        )

        # Threshold adjustability verification
        strict_t = WarningThreshold(overload_ratio=0.15, queue_ratio=0.8)
        self.assertEqual(
            evaluate_grid_warning(100.0, 520.0, 10.0, 50, strict_t),
            "overload",
        )

    def test_agent_lexicon_and_whitelist(self) -> None:
        from app.agents.guard import WHITELIST_TABLES, validate_sql_ast
        from app.agents.lexicon import hour_to_slot, percent_to_ratio

        self.assertEqual(hour_to_slot(18), 72)
        self.assertEqual(hour_to_slot(17, 45), 72)
        self.assertAlmostEqual(percent_to_ratio(1.0), 0.01, places=6)
        self.assertEqual(len(WHITELIST_TABLES), 18)

        bad = validate_sql_ast("SELECT * FROM ads_kpi; DROP TABLE ads_kpi;")
        self.assertFalse(bad.allowed)
        self.assertTrue(len(bad.reason) > 0)

    def test_openapi_routes_registered(self) -> None:
        from app.main import create_app

        app = create_app()
        paths = set(app.openapi()["paths"].keys())
        expected = {
            "/api/healthz",
            "/api/overview",
            "/api/heatmap",
            "/api/realtime/overview",
            "/api/forecast",
            "/api/forecast/metrics",
            "/api/forecast/heatmap",
            "/api/chat",
            "/api/chat/health",
        }
        self.assertTrue(expected.issubset(paths), f"Missing routes: {expected - paths}")


class RepoStructureIntegrityTests(unittest.TestCase):
    """Task 5: Verify 3-role directory layout, docs, cleanup of legacy dirs, and git-ignore."""

    def test_legacy_directories_removed(self) -> None:
        for legacy in (
            "data_pipeline",
            "forecast",
            "backend/app/routers",
            "backend/app/nl2sql",
        ):
            self.assertFalse(
                (REPO_ROOT / legacy).exists(),
                f"Legacy directory should have been removed: {legacy}",
            )

    def test_required_docs_and_role_directories_exist(self) -> None:
        required_files = (
            "任务书.md",
            "开发与协作指南.md",
            "README.md",
            "docs/api-contract.md",
            "docs/metric-definitions.md",
            "docs/decisions.md",
            "docs/TASK_BREAKDOWN.md",
            "realtime/gen_10s_stream.py",
            "realtime/flink_10s_aggregation.sql",
            "realtime/rt_rule_config.csv",
            "realtime/simulator.py",
            "training/README.md",
            "frontend/index.html",
            "frontend/src/main.ts",
            "frontend/src/views/DashboardView.vue",
            "frontend/src/views/ChatView.vue",
            "infra/__init__.py",
            "sql/mysql/.gitkeep",
            "sql/hive/.gitkeep",
            "sql/hbase/.gitkeep",
        )
        for rel in required_files:
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing required file: {rel}")

    def test_raw_data_junction_ignored_by_git(self) -> None:
        import subprocess

        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", "01-数据"],
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, "01-数据/ must be ignored by .gitignore")


if __name__ == "__main__":
    unittest.main()
