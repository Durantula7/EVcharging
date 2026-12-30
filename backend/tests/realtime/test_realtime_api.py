"""Integration tests for B's realtime endpoints (v1.2 §10.4). Require MySQL + processed slot 69."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402

from app.data_sources.mysql_repo import MySQLRepository  # noqa: E402
from app.main import create_app  # noqa: E402


def _ready() -> bool:
    try:
        repo = MySQLRepository(readonly=False)
        # These contract tests assert on slot 69's final window; a default real-1x replay
        # starting at 00:00 may only have early windows for hours, so skip until slot 69 exists.
        row = repo.fetch_one(
            "SELECT COUNT(*) AS n FROM rt_grid_15min WHERE window_start='2026-09-07 17:00:00'"
        )
        repo.close()
        return bool(row and row["n"] >= 5000)
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_ready(), "realtime slot 69 not processed yet; run generator + consumer first")
class RealtimeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Do not publish test ack/rule events to the real cpw-alert topic; capture them instead.
        cls._publish_patch = patch("app.api.v1.realtime.publish_api_events")
        cls.publish_mock = cls._publish_patch.start()
        cls._ctx = TestClient(create_app())
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._ctx.__exit__(None, None, None)
        cls._publish_patch.stop()

    def setUp(self):
        # A test runner can reach a real replay through localhost. Only the two
        # mutation tests may write, and only inside a disposable schema.
        if self._testMethodName not in {"test_alerts_ack_idempotent", "test_rules_threshold_recompute"}:
            return
        from app.services.realtime import RealtimeService
        database = os.getenv("TEST_REALTIME_WRITE_DATABASE", "")
        if not database.startswith("test_") or not database.isidentifier():
            self.skipTest("requires a dedicated test_* real-time snapshot")
        base = MySQLRepository(readonly=False)
        self.assertNotEqual(base.settings.mysql_database.casefold(), database.casefold())
        base.settings = base.settings.model_copy(update={"mysql_database":database})
        self.assertEqual(base.fetch_one("SELECT DATABASE() AS db")["db"], database)
        self.addCleanup(base.close)
        connection = self.enterContext(base._connect())
        connection.begin()
        self.addCleanup(connection.rollback)
        base._transaction_connection = connection
        factory = patch("app.api.v1.realtime.RealtimeService",
                        side_effect=lambda **kw: RealtimeService(repo=base, **kw))
        factory.start()
        self.addCleanup(factory.stop)

    def _get(self, path: str, params: dict | None = None):
        r = self.client.get(path, params=params)
        self.assertEqual(r.status_code, 200, f"{path}: {r.text}")
        return r.json()

    def test_overview_and_offline_compare(self) -> None:
        body = self._get("/api/v1/realtime/overview", {"date": "2026-09-07", "slot": 69})
        d = body["data"]
        self.assertEqual(d["window"]["slot"], 69)
        self.assertEqual(d["window"]["phase"], "final")
        m = d["metrics"]
        self.assertAlmostEqual(m["charge_load_kw"]["value"], 174246.0, places=1)
        self.assertAlmostEqual(m["veh_count"]["value"], 362296.0, places=1)
        self.assertAlmostEqual(m["charging_veh_count"]["value"], 14495.0, places=1)
        # §6.2 aggregation metric: charge_ratio = chg_veh / veh
        self.assertEqual(m["charge_ratio"]["unit"], "ratio")
        self.assertAlmostEqual(m["charge_ratio"]["value"], 14495.0 / 362296.0, places=6)
        op = m["online_pile_count"]
        self.assertIn(op["quality"], ("ok", "partial", "missing"))
        if op["quality"] == "missing":
            self.assertIsNone(op["value"])
        else:
            self.assertIsNotNone(op["value"])
        self.assertGreaterEqual(m["alert_count"]["value"], 1)
        comp = {c["metric"]: c for c in d["comparison"]}
        self.assertAlmostEqual(comp["charge_load_kw"]["difference"], 0.0, places=1)
        self.assertAlmostEqual(comp["veh_count"]["difference"], 0.0, places=1)
        self.assertAlmostEqual(comp["charging_veh_count"]["difference"], 0.0, places=1)
        # Viewing an earlier fixed slot after the replay advanced/finished is a review view.
        self.assertIn(d["connection"]["state"], ("running", "stale", "review", "completed"))
        self.assertIn(d["connection"].get("live_state", d["connection"]["state"]), ("running", "stale", "completed"))

    def test_provisional_window_contract(self) -> None:
        repo = MySQLRepository(readonly=False)
        try:
            p = repo.fetch_one("SELECT COUNT(*) AS n FROM rt_grid_15min_partial")
            latest = repo.fetch_one("SELECT MAX(window_start) AS ws FROM rt_grid_15min_partial")
        finally:
            repo.close()
        if not p or int(p["n"]) == 0 or not latest or latest.get("ws") is None:
            self.skipTest("no provisional partial rows in rt_grid_15min_partial")
        ws = latest["ws"]
        expected_slot = ws.hour * 4 + ws.minute // 15 + 1
        expected_start = ws.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        expected_end = (ws + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
        # default overview follows the newest (open/provisional) window
        body = self._get("/api/v1/realtime/overview")
        d = body["data"]
        self.assertEqual(d["window"]["phase"], "provisional")
        self.assertEqual(d["window"]["slot"], expected_slot)
        self.assertEqual(d["window"]["start"], expected_start)
        self.assertEqual(d["window"]["end"], expected_end)
        self.assertEqual(d["metrics"]["charge_load_kw"]["quality"], "partial")
        self.assertIsNotNone(d["metrics"]["charge_load_kw"]["value"])
        self.assertTrue(all(c["difference"] is None for c in d["comparison"]))
        self.assertEqual(d.get("comparison_note"), "窗口未结束")
        # provisional map follows same window, points marked partial, no final missing judgment
        hb = self._get("/api/v1/realtime/heatmap")
        hd = hb["data"]
        self.assertEqual(hd["window"]["phase"], "provisional")
        self.assertEqual(hd["window"]["slot"], expected_slot)
        self.assertTrue(hd["points"])
        self.assertTrue(all(p["quality"] == "partial" for p in hd["points"] if p["value"] is not None))
        # completed timeseries only exposes final windows
        ts = self._get("/api/v1/realtime/timeseries", {"limit": 12})
        self.assertTrue(all(p["phase"] == "final" for p in ts["data"]["points"]))
        self.assertTrue(ts["data"]["points"])

    def test_heatmap_and_timeseries(self) -> None:
        body = self._get(
            "/api/v1/realtime/heatmap",
            {"date": "2026-09-07", "slot": 69, "metric": "charge_load_kw"},
        )
        d = body["data"]
        self.assertEqual(d["total_count"], 5000)
        self.assertEqual(len(d["points"]), 5000)
        pts = {p["grid_id"]: p for p in d["points"]}
        self.assertAlmostEqual(pts["125_120"]["value"], 250.7, places=1)
        missing = [p for p in d["points"] if p["quality"] == "missing"]
        self.assertEqual(len(missing), 892)
        ts = self._get("/api/v1/realtime/timeseries", {"metric": "charge_load_kw", "limit": 12})
        points = ts["data"]["points"]
        self.assertGreaterEqual(len(points), 1)
        # The live generator may advance final windows; compare against the current latest final window in DB.
        by_slot = {p["slot"]: p for p in points}
        if 69 in by_slot:
            self.assertEqual(by_slot[69]["phase"], "final")
            self.assertAlmostEqual(by_slot[69]["value"], 174246.0, places=1)
            self.assertEqual(by_slot[69]["quality"], "partial")
        repo = MySQLRepository(readonly=True)
        try:
            latest = repo.fetch_one("SELECT MAX(window_start) AS ws FROM rt_grid_15min")
            agg = repo.fetch_one(
                "SELECT SUM(charge_load_kw) AS v, SUM(missing_power) AS miss"
                " FROM rt_grid_15min WHERE window_start=%s",
                (latest["ws"],),
            )
        finally:
            repo.close()
        last = points[-1]
        ws = latest["ws"]
        self.assertEqual(last["phase"], "final")
        self.assertEqual(last["slot"], ws.hour * 4 + ws.minute // 15 + 1)
        self.assertAlmostEqual(last["value"], float(agg["v"]), places=1)
        self.assertEqual(last["quality"], "partial" if int(agg["miss"] or 0) > 0 else "ok")

    def test_alerts_ack_idempotent(self) -> None:
        body = self._get("/api/v1/realtime/alerts", {"state": "open", "limit": 200})
        items = [i for i in body["data"]["items"] if i["rule_id"] == "R-OVERLOAD"]
        self.assertTrue(items)
        item = items[0]
        for key in ("alert_id", "rule_id", "level", "value", "threshold", "unit", "state"):
            self.assertIn(key, item)
        aid = item["alert_id"]
        r1 = self.client.post(f"/api/v1/realtime/alerts/{aid}/ack", json={"acknowledged_by": "tester"})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["data"]["state"], "acknowledged")
        self.assertEqual(r1.json()["data"]["acknowledged_by"], "tester")
        ack_events = [
            ev for call in self.publish_mock.call_args_list for ev in call.args[0]
            if ev.get("event") == "acknowledged" and ev.get("alert_id") == aid
        ]
        self.assertEqual(len(ack_events), 1)
        self.assertEqual(ack_events[0]["acknowledged_by"], "tester")
        r2 = self.client.post(f"/api/v1/realtime/alerts/{aid}/ack", json={"acknowledged_by": "tester2"})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["data"]["state"], "acknowledged")
        # 404 for unknown alert
        r3 = self.client.post("/api/v1/realtime/alerts/not-exist/ack", json={"acknowledged_by": "x"})
        self.assertEqual(r3.status_code, 404)
        self.assertIn("error", r3.json())

    def test_rules_threshold_recompute(self) -> None:
        rules = self._get("/api/v1/realtime/rules")["data"]["rules"]
        self.assertEqual(len(rules), 4)
        by_id = {r["rule_id"]: r for r in rules}
        self.assertEqual(by_id["R-OVERLOAD"]["level"], "p0")
        self.assertFalse(by_id["R-OVERLOAD"]["adjustable"])
        # p0 cannot be modified
        r = self.client.put(
            "/api/v1/realtime/rules/R-OVERLOAD",
            params={"date": "2026-09-07", "slot": 69},
            json={"threshold": 0.2, "enabled": False},
        )
        self.assertEqual(r.status_code, 422)
        self.assertIn("error", r.json())
        # invalid R-MISSING threshold
        r = self.client.put(
            "/api/v1/realtime/rules/R-MISSING",
            params={"date": "2026-09-07", "slot": 69},
            json={"threshold": 1.5},
        )
        self.assertEqual(r.status_code, 422)
        # adjust missing ratio 0.05 -> 0.25: R-MISSING no longer open
        r = self.client.put(
            "/api/v1/realtime/rules/R-MISSING",
            params={"date": "2026-09-07", "slot": 69},
            json={"threshold": 0.25, "enabled": True},
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["threshold"], 0.25)
        open_rules = {
            a["rule_id"]
            for a in self._get(
                "/api/v1/realtime/alerts",
                {"date": "2026-09-07", "slot": 69, "state": "open", "limit": 200},
            )["data"]["items"]
        }
        self.assertNotIn("R-MISSING", open_rules)
        # restore 0.05 -> R-MISSING open again
        r = self.client.put(
            "/api/v1/realtime/rules/R-MISSING",
            params={"date": "2026-09-07", "slot": 69},
            json={"threshold": 0.05, "enabled": True},
        )
        self.assertEqual(r.status_code, 200, r.text)
        open_rules = {
            a["rule_id"]
            for a in self._get(
                "/api/v1/realtime/alerts",
                {"date": "2026-09-07", "slot": 69, "state": "open", "limit": 200},
            )["data"]["items"]
        }
        self.assertIn("R-MISSING", open_rules)
        # city peak invalid threshold
        r = self.client.put(
            "/api/v1/realtime/rules/R-CITY-PEAK",
            params={"date": "2026-09-07", "slot": 69},
            json={"threshold": 0},
        )
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
