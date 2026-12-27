"""Unit tests for API alert/rule events (Role B: cpw-alert publishing contract)."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import HTTPException  # noqa: E402

from app.services.realtime import RealtimeService  # noqa: E402


class _AlertRepo:
    def __init__(self, alert: dict) -> None:
        self.alert = dict(alert)

    def fetch_one(self, sql: str, params=None):
        if "FROM rt_alert" in sql and "WHERE alert_id" in sql:
            return dict(self.alert) if params and params[0] == self.alert["alert_id"] else None
        return None

    def fetch_all(self, sql: str, params=None):
        return []

    def execute(self, sql: str, params=None):
        if sql.startswith("UPDATE rt_alert SET state='acknowledged'"):
            by, at, _aid = params
            self.alert.update(state="acknowledged", acknowledged_by=by, acknowledged_at=at)
        return 1

    def execute_many(self, *args, **kwargs):
        return 0


class _RuleRepo:
    def __init__(self) -> None:
        self.rule = {
            "rule_id": "R-UTIL-LOW", "level": "p2", "enabled": 0, "threshold": 0.0143,
            "unit": "ratio", "comparison": ">", "description": "低负载提示", "adjustable": 1,
        }
        self.updates = 0

    def fetch_one(self, sql: str, params=None):
        if "FROM rt_rule_config" in sql and params:
            return dict(self.rule) if params[0] == self.rule["rule_id"] else None
        return None  # no completed window -> recompute skipped

    def fetch_all(self, sql: str, params=None):
        return []

    def execute(self, sql: str, params=None):
        if sql.startswith("UPDATE rt_rule_config"):
            threshold, enabled, _ts, _rid = params
            self.rule["threshold"] = threshold
            self.rule["enabled"] = enabled
            self.updates += 1
        return 1

    def execute_many(self, *args, **kwargs):
        return 0


class AlertEventTests(unittest.TestCase):
    def _alert_row(self) -> dict:
        return {
            "alert_id": "R-OVERLOAD:202609071945:100_128", "rule_id": "R-OVERLOAD", "level": "p0",
            "title": "单网格过载", "message": "m", "grid_id": "100_128", "district": "普陀区",
            "street": "桃浦镇", "window_start": datetime(2026, 9, 7, 19, 45),
            "window_end": datetime(2026, 9, 7, 20, 0), "value": 0.36, "threshold": 0.05,
            "unit": "ratio", "state": "open", "created_at": datetime(2026, 9, 7, 20, 0),
        }

    def test_ack_emits_acknowledged_event_once(self) -> None:
        repo = _AlertRepo(self._alert_row())
        events: list[dict] = []
        svc = RealtimeService(repo=repo, alert_sink=events.extend)
        aid = repo.alert["alert_id"]
        out = svc.ack_alert(aid, "alice")
        self.assertEqual(out["state"], "acknowledged")
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["event"], "acknowledged")
        self.assertEqual(ev["alert_id"], aid)
        self.assertEqual(ev["rule_id"], "R-OVERLOAD")
        self.assertEqual(ev["state"], "acknowledged")
        self.assertEqual(ev["acknowledged_by"], "alice")
        self.assertEqual(ev["window_start"], "2026-09-07T19:45:00+08:00")
        self.assertEqual(ev["window_end"], "2026-09-07T20:00:00+08:00")
        self.assertEqual(ev["value"], 0.36)
        self.assertEqual(ev["threshold"], 0.05)
        self.assertTrue(ev["acknowledged_at"].endswith("+08:00"))
        self.assertTrue(ev["published_at"].endswith("+08:00"))
        # Idempotent repeat ack does not re-publish.
        svc.ack_alert(aid, "bob")
        self.assertEqual(len(events), 1)
        # Unknown alert -> 404 and no event.
        with self.assertRaises(HTTPException) as ctx:
            svc.ack_alert("not-exist", "x")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(events), 1)

    def test_ack_sink_failure_does_not_break_mysql_ack(self) -> None:
        repo = _AlertRepo(self._alert_row())

        def boom(_events):
            raise RuntimeError("kafka down")

        svc = RealtimeService(repo=repo, alert_sink=boom)
        out = svc.ack_alert(repo.alert["alert_id"], "alice")
        self.assertEqual(out["state"], "acknowledged")
        self.assertEqual(repo.alert["state"], "acknowledged")

    def test_rule_update_emits_rule_updated_only_on_change(self) -> None:
        repo = _RuleRepo()
        events: list[dict] = []
        svc = RealtimeService(repo=repo, alert_sink=events.extend)
        out = svc.update_rule("R-UTIL-LOW", 0.02, True)
        self.assertEqual(out["threshold"], 0.02)
        self.assertTrue(out["enabled"])
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["event"], "rule_updated")
        self.assertEqual(ev["rule_id"], "R-UTIL-LOW")
        self.assertEqual(ev["threshold"], 0.02)
        self.assertEqual(ev["previous_threshold"], 0.0143)
        self.assertTrue(ev["enabled"])
        self.assertFalse(ev["previous_enabled"])
        self.assertIsNone(ev["window_start"])
        self.assertTrue(ev["published_at"].endswith("+08:00"))
        # Same values again -> no duplicate event.
        svc.update_rule("R-UTIL-LOW", 0.02, True)
        self.assertEqual(len(events), 1)
        # p0 rule stays immutable and emits nothing.
        with self.assertRaises(HTTPException) as ctx:
            svc.update_rule("R-OVERLOAD", 0.1, False)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(len(events), 1)


if __name__ == "__main__":
    unittest.main()
