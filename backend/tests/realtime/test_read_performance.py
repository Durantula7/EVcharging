"""Read-path performance and safety tests: pooling, TTL cache, fresh stale flags, GZip."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402

from app.cache import app_cache  # noqa: E402
from app.main import create_app  # noqa: E402


class _FakeRealtimeService:
    """Deterministic service double for cache/stale behavior without a live DB."""

    def __init__(self) -> None:
        self.overview_calls = 0
        self.heatmap_calls = 0
        self.connection_calls = 0
        self.phase = "final"
        self.connection = {
            "state": "running",
            "last_update": "2026-09-07T18:00:05+08:00",
            "stale_seconds": 1.0,
            "message": "流处理正常",
        }

    def _window(self, date: str | None, slot: int | None) -> dict:
        return {
            "start": f"{date or '2026-09-07'}T18:00:00+08:00",
            "end": f"{date or '2026-09-07'}T18:15:00+08:00",
            "slot": int(slot or 73),
            "phase": self.phase,
        }

    def get_overview(self, date=None, slot=None, scope="city", id=None) -> dict:
        self.overview_calls += 1
        return {
            "date": date or "2026-09-07",
            "window": self._window(date, slot),
            "connection": dict(self.connection),
            "metrics": {},
            "comparison": [],
        }

    def get_heatmap(self, date=None, slot=None, metric="charge_load_kw", mode="grid", zoom=None, bbox=None, limit=28110) -> dict:
        self.heatmap_calls += 1
        return {
            "date": date or "2026-09-07",
            "slot": int(slot or 73),
            "metric": metric,
            "mode": mode,
            "unit": "kW",
            "points": [{"grid_id": "125_120", "value": 1.0}],
            "window": self._window(date, slot),
            "connection": dict(self.connection),
        }

    def get_connection_state(self):
        self.connection_calls += 1
        return dict(self.connection), self.connection["state"]

    def ack_alert(self, alert_id: str, acknowledged_by: str) -> dict:
        return {"alert_id": alert_id, "state": "acknowledged", "acknowledged_by": acknowledged_by}

    def update_rule(self, rule_id: str, threshold: float, enabled=None, date=None, slot=None) -> dict:
        return {"rule_id": rule_id, "threshold": threshold, "enabled": bool(enabled)}


class ReadPerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        app_cache.clear()
        # No `with TestClient(...)` here: lifespan DB probes are unnecessary because every
        # service call below is patched; this keeps the tests deterministic without MySQL.
        self.client = TestClient(create_app())

    def tearDown(self) -> None:
        app_cache.clear()

    def test_history_reads_are_cached_per_query_and_surface_in_health_counter(self) -> None:
        with patch("app.api.v1.history.HistoryService") as service_cls:
            service = service_cls.return_value
            service.get_overview.return_value = {
                "date": "2026-09-07",
                "slot": 0,
                "district": None,
                "kpis": [],
            }
            first = self.client.get("/api/v1/history/overview", params={"date": "2026-09-07"})
            second = self.client.get("/api/v1/history/overview", params={"date": "2026-09-07"})
            other = self.client.get(
                "/api/v1/history/overview", params={"date": "2026-09-07", "slot": 73}
            )
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual(service.get_overview.call_count, 2)
            self.assertEqual(service_cls.call_count, 2)
            self.assertGreaterEqual(app_cache.size, 2)

    def test_completed_realtime_window_is_cached_but_stale_metadata_stays_fresh(self) -> None:
        fake = _FakeRealtimeService()
        params = {"date": "2026-09-07", "slot": 69}
        with patch("app.api.v1.realtime.RealtimeService", return_value=fake):
            r1 = self.client.get("/api/v1/realtime/overview", params=params)
            self.assertEqual(r1.status_code, 200, r1.text)
            self.assertEqual(fake.overview_calls, 1)
            self.assertEqual(fake.connection_calls, 0)
            self.assertFalse(r1.json()["meta"]["stale"])
            self.assertEqual(r1.json()["meta"]["mode"], "replay")

            # Stream heartbeat becomes stale; cached window data is reused, but the
            # connection/state shown to the client must be freshly computed.
            fake.connection = {
                "state": "stale",
                "last_update": "2026-09-07T18:00:05+08:00",
                "stale_seconds": 12.0,
                "message": "断流",
            }
            r2 = self.client.get("/api/v1/realtime/overview", params=params)
            self.assertEqual(r2.status_code, 200, r2.text)
            body = r2.json()
            self.assertEqual(fake.overview_calls, 1)
            self.assertEqual(fake.connection_calls, 1)
            self.assertTrue(body["meta"]["stale"])
            self.assertEqual(body["meta"]["status"], "stale")
            self.assertEqual(body["data"]["connection"]["state"], "stale")
            self.assertEqual(body["data"]["window"]["slot"], 69)

            # Heatmap cache behaves the same way.
            r3 = self.client.get(
                "/api/v1/realtime/heatmap",
                params={**params, "metric": "charge_load_kw", "mode": "grid"},
            )
            r4 = self.client.get(
                "/api/v1/realtime/heatmap",
                params={**params, "metric": "charge_load_kw", "mode": "grid"},
            )
            self.assertEqual(r3.status_code, 200, r3.text)
            self.assertEqual(r4.status_code, 200, r4.text)
            self.assertEqual(fake.heatmap_calls, 1)
            self.assertEqual(fake.connection_calls, 2)
            self.assertTrue(r4.json()["meta"]["stale"])

            # The cached payload itself is not mutated when a fresh connection is overlaid.
            key = app_cache.make_key(
                "realtime:overview", date="2026-09-07", slot=69, scope="city", id=None
            )
            self.assertEqual(app_cache.get(key)["connection"]["state"], "running")

            # Different scope is a different cache entry.
            r5 = self.client.get(
                "/api/v1/realtime/overview",
                params={**params, "scope": "district", "id": "杨浦区"},
            )
            self.assertEqual(r5.status_code, 200, r5.text)
            self.assertEqual(fake.overview_calls, 2)

    def test_latest_and_provisional_windows_are_never_cached(self) -> None:
        fake = _FakeRealtimeService()
        with patch("app.api.v1.realtime.RealtimeService", return_value=fake):
            self.client.get("/api/v1/realtime/overview")
            self.client.get("/api/v1/realtime/overview")
            self.assertEqual(fake.overview_calls, 2)
            self.assertEqual(fake.connection_calls, 0)

            fake.phase = "provisional"
            params = {"date": "2026-09-07", "slot": 70}
            self.client.get("/api/v1/realtime/overview", params=params)
            self.client.get("/api/v1/realtime/overview", params=params)
            self.assertEqual(fake.overview_calls, 4)
            self.assertEqual(fake.connection_calls, 0)

    def test_ack_and_rule_update_invalidate_realtime_cache_namespace(self) -> None:
        fake = _FakeRealtimeService()
        writes = Mock()
        writes.ack_alert.return_value = {"alert_id": "a1", "state": "acknowledged"}
        writes.update_rule.return_value = {"rule_id": "R-MISSING", "threshold": 0.25}
        params = {"date": "2026-09-07", "slot": 69}
        with (
            patch("app.api.v1.realtime.RealtimeService", return_value=fake),
            patch("app.api.v1.realtime._write_service", return_value=writes),
        ):
            self.client.get("/api/v1/realtime/overview", params=params)
            key = app_cache.make_key(
                "realtime:overview", date="2026-09-07", slot=69, scope="city", id=None
            )
            self.assertIsNotNone(app_cache.get(key))

            ack = self.client.post(
                "/api/v1/realtime/alerts/a1/ack", json={"acknowledged_by": "tester"}
            )
            self.assertEqual(ack.status_code, 200, ack.text)
            self.assertIsNone(app_cache.get(key))

            self.client.get("/api/v1/realtime/overview", params=params)
            self.assertIsNotNone(app_cache.get(key))
            rule = self.client.put(
                "/api/v1/realtime/rules/R-MISSING",
                params=params,
                json={"threshold": 0.25, "enabled": True},
            )
            self.assertEqual(rule.status_code, 200, rule.text)
            self.assertIsNone(app_cache.get(key))

    def test_large_json_responses_are_gzip_compressed(self) -> None:
        big = {
            "date": "2026-09-07",
            "slot": 0,
            "metric": "energy_kwh",
            "unit": "kWh",
            "mode": "grid",
            "aggregation": "grid_center",
            "color_domain": {"min": 0, "max": 100, "method": "p99_sqrt"},
            "points": [
                {
                    "grid_id": f"grid_{i}",
                    "lng": 121.4,
                    "lat": 31.2,
                    "district": "杨浦区",
                    "street": "长海路街道",
                    "value": float(i),
                    "unit": "kWh",
                    "quality": "ok",
                }
                for i in range(200)
            ],
            "returned_count": 200,
            "total_count": 200,
        }
        with patch("app.api.v1.history.HistoryService") as service_cls:
            service_cls.return_value.get_heatmap.return_value = big
            response = self.client.get(
                "/api/v1/history/heatmap",
                params={"date": "2026-09-07", "slot": 0, "metric": "energy_kwh"},
                headers={"Accept-Encoding": "gzip"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertEqual(response.json()["data"]["total_count"], 200)
        # Headers injected by the request-timing middleware must survive compression.
        self.assertIn("x-request-id", response.headers)
        self.assertIn("x-elapsed-ms", response.headers)


class ConnectionPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        from app.data_sources.mysql_repo import close_mysql_pools

        close_mysql_pools()

    def tearDown(self) -> None:
        from app.data_sources.mysql_repo import close_mysql_pools

        close_mysql_pools()

    def test_repository_queries_reuse_one_pooled_connection(self) -> None:
        from app.data_sources.mysql_repo import MySQLRepository

        class FakeCursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=()):
                return 1

            def fetchall(self):
                return [{"ok": 1}]

            def fetchone(self):
                return {"ok": 1}

            def close(self):
                return None

        class FakeConnection:
            created = 0

            def __init__(self) -> None:
                FakeConnection.created += 1
                self.pings = 0
                self.closed = False

            def ping(self, reconnect=False):
                self.pings += 1
                return None

            def cursor(self):
                return FakeCursor()

            def close(self):
                self.closed = True

        with patch(
            "app.data_sources.mysql_repo._open_connection",
            side_effect=lambda *args, **kwargs: FakeConnection(),
        ):
            repo = MySQLRepository(readonly=True)
            self.assertEqual(repo.fetch_one("SELECT 1"), {"ok": 1})
            self.assertEqual(repo.fetch_one("SELECT 2"), {"ok": 1})
            repo.close()
            self.assertEqual(FakeConnection.created, 1)

            from app.data_sources.mysql_repo import close_mysql_pools

            close_mysql_pools()
            self.assertEqual(FakeConnection.created, 1)

    def test_cache_delete_prefix_invalidates_only_that_namespace(self) -> None:
        app_cache.clear()
        app_cache.set(app_cache.make_key("history:overview", date="2026-09-07"), {"a": 1}, 30)
        app_cache.set(app_cache.make_key("realtime:overview", date="2026-09-07"), {"b": 2}, 30)
        app_cache.set(app_cache.make_key("realtime:heatmap", date="2026-09-07"), {"c": 3}, 30)
        self.assertEqual(app_cache.delete_prefix("realtime:"), 2)
        self.assertIsNone(app_cache.get(app_cache.make_key("realtime:heatmap", date="2026-09-07")))
        self.assertEqual(
            app_cache.get(app_cache.make_key("history:overview", date="2026-09-07")), {"a": 1}
        )
        app_cache.clear()


if __name__ == "__main__":
    unittest.main()
