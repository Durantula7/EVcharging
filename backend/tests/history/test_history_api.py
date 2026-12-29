"""Integration tests for B's history endpoints (v1.2 §10.3). Require live MySQL + ETL."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402

from app.data_sources.mysql_repo import MySQLRepository  # noqa: E402
from app.main import create_app  # noqa: E402


def _mysql_ready() -> bool:
    try:
        return MySQLRepository(readonly=False).ping()
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_mysql_ready(), "MySQL not ready; start docker compose mysql and run ETL")
class HistoryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._ctx = TestClient(create_app())
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._ctx.__exit__(None, None, None)

    def _get(self, path: str, params: dict | None = None):
        resp = self.client.get(path, params=params)
        self.assertEqual(resp.status_code, 200, f"{path}: {resp.text}")
        body = resp.json()
        self.assertIn("meta", body)
        self.assertEqual(body["meta"]["mode"], "real")
        return body["data"]

    def test_overview_kpis(self) -> None:
        d = self._get("/api/v1/history/overview", {"date": "2026-09-07"})
        k = {i["key"]: i for i in d["kpis"]}
        self.assertEqual(k["grid_count"]["value"], 28110)
        self.assertEqual(k["grid_with_pile_count"]["value"], 5000)
        self.assertEqual(k["pile_count"]["value"], 56708)
        self.assertEqual(k["capacity_kw"]["value"], 7176144.0)
        self.assertAlmostEqual(k["energy_kwh"]["value"], 2465487.45, places=2)
        self.assertAlmostEqual(k["peak_load_kw"]["value"], 204550.6, places=1)
        self.assertEqual(k["peak_slot"]["value"], 72)
        self.assertAlmostEqual(k["load_ratio"]["value"], 0.0143153, places=6)
        self.assertAlmostEqual(k["peak_load_ratio"]["value"], 0.028504, places=5)
        self.assertAlmostEqual(k["outage_missing_rate_all"]["value"], 0.0311840, places=6)
        self.assertAlmostEqual(k["outage_missing_rate_piled"]["value"], 0.1753167, places=6)
        self.assertAlmostEqual(k["outage_missing_rate_all_observed"]["value"], 0.1686173, places=6)
        self.assertEqual(d["district_count"], 16)
        self.assertEqual(d["street_count"], 226)
        self.assertEqual(d["grids_with_pile"], 5000)

    def test_overview_slot_metrics(self) -> None:
        d = self._get("/api/v1/history/overview", {"date": "2026-09-07", "slot": 73})
        sm = d["slot_metrics"]
        self.assertAlmostEqual(sm["charge_load_kw"]["value"], 170906.0, places=1)
        self.assertEqual(sm["charge_load_kw"]["quality"], "partial")  # fault-window missing grids

    def test_heatmap_full_and_slot(self) -> None:
        d0 = self._get("/api/v1/history/heatmap", {"date": "2026-09-07", "slot": 0, "metric": "energy_kwh"})
        self.assertEqual(d0["total_count"], 28110)
        self.assertEqual(len(d0["points"]), 28110)
        self.assertEqual(d0["color_domain"]["method"], "p99_sqrt")
        d73 = self._get(
            "/api/v1/history/heatmap",
            {"date": "2026-09-07", "slot": 73, "metric": "charge_load_kw"},
        )
        self.assertEqual(d73["total_count"], 5000)
        pts = {p["grid_id"]: p for p in d73["points"]}
        self.assertAlmostEqual(pts["125_120"]["value"], 138.8, places=1)
        self.assertEqual(pts["125_120"]["quality"], "ok")
        # fault window missing points remain present with null/missing
        d69 = self._get(
            "/api/v1/history/heatmap",
            {"date": "2026-09-07", "slot": 69, "metric": "charge_load_kw"},
        )
        missing = [p for p in d69["points"] if p["quality"] == "missing"]
        self.assertEqual(len(missing), 892)
        self.assertIsNone(missing[0]["value"])
        dd = self._get(
            "/api/v1/history/heatmap",
            {"date": "2026-09-07", "slot": 73, "metric": "charge_load_kw", "mode": "district"},
        )
        self.assertEqual(dd["aggregation"], "district")
        self.assertEqual(len(dd["points"]), 16)
        self.assertEqual(set(dd["points"][0].keys()), {"district", "count", "value", "unit", "quality"})

    def test_heatmap_range_aggregation(self) -> None:
        days = [f"2026-09-0{i}" for i in range(1, 8)]
        daily_by_day = {}
        for day in days:
            d = self._get(
                "/api/v1/history/heatmap",
                {"date": day, "slot": 0, "metric": "energy_kwh", "mode": "district"},
            )
            daily_by_day[day] = {p["district"]: p["value"] for p in d["points"]}
        expected = {name: sum(day[name] for day in daily_by_day.values()) for name in daily_by_day[days[0]]}
        rd = self._get(
            "/api/v1/history/heatmap",
            {
                "date": "2026-09-07", "from_date": "2026-09-01", "to_date": "2026-09-07",
                "slot": 0, "metric": "energy_kwh", "mode": "district",
            },
        )
        self.assertEqual(rd["date_range"], ["2026-09-01", "2026-09-07"])
        self.assertEqual(rd["date"], "2026-09-07")
        range_vals = {p["district"]: p["value"] for p in rd["points"]}
        for name, total in expected.items():
            self.assertAlmostEqual(range_vals[name], total, places=1)
        dg = self._get(
            "/api/v1/history/heatmap",
            {
                "date": "2026-09-07", "from_date": "2026-09-01", "to_date": "2026-09-07",
                "slot": 0, "metric": "energy_kwh",
            },
        )
        self.assertEqual(dg["date_range"], ["2026-09-01", "2026-09-07"])
        self.assertEqual(dg["total_count"], 28110)
        self.assertEqual(len(dg["points"]), 28110)
        self.assertTrue(any((p["value"] or 0) > 0 for p in dg["points"]))
        # One-sided or slot-level range heatmap requests are rejected.
        bad = self.client.get(
            "/api/v1/history/heatmap",
            params={"date": "2026-09-07", "from_date": "2026-09-01", "metric": "energy_kwh"},
        )
        self.assertEqual(bad.status_code, 422)
        bad_slot = self.client.get(
            "/api/v1/history/heatmap",
            params={
                "date": "2026-09-07", "from_date": "2026-09-01", "to_date": "2026-09-07",
                "slot": 73, "metric": "charge_load_kw",
            },
        )
        self.assertEqual(bad_slot.status_code, 422)

    def test_timeseries_grid_and_city(self) -> None:
        d = self._get(
            "/api/v1/history/timeseries",
            {"date": "2026-09-07", "scope": "grid", "id": "125_120", "metric": "charge_load_kw"},
        )
        pts = {p["slot"]: p for p in d["points"]}
        self.assertEqual(len(pts), 96)
        self.assertAlmostEqual(pts[73]["value"], 138.8, places=1)
        self.assertEqual(pts[73]["quality"], "ok")
        self.assertEqual(pts[73]["time_label"], "18:00")
        # 125_120 is not missing in slot 69; verify missing handling via a grid that is missing
        d69 = self._get(
            "/api/v1/history/heatmap",
            {"date": "2026-09-07", "slot": 69, "metric": "charge_load_kw"},
        )
        missing_ids = [p["grid_id"] for p in d69["points"] if p["quality"] == "missing"]
        self.assertTrue(missing_ids)
        miss = self._get(
            "/api/v1/history/timeseries",
            {"date": "2026-09-07", "scope": "grid", "id": missing_ids[0], "metric": "charge_load_kw"},
        )
        mpts = {p["slot"]: p for p in miss["points"]}
        self.assertIsNone(mpts[69]["value"])
        self.assertEqual(mpts[69]["quality"], "missing")
        city = self._get(
            "/api/v1/history/timeseries",
            {"date": "2026-09-07", "scope": "city", "metric": "charge_load_kw"},
        )
        cpts = {p["slot"]: p for p in city["points"]}
        self.assertAlmostEqual(cpts[69]["value"], 174246.0, places=1)
        self.assertAlmostEqual(cpts[72]["value"], 204550.6, places=1)
        self.assertEqual(cpts[69]["quality"], "partial")

    def test_rankings_structure_supply(self) -> None:
        r = self._get("/api/v1/history/rankings", {"date": "2026-09-07", "kind": "district"})
        self.assertEqual(len(r["items"]), 16)
        self.assertEqual(r["items"][0]["rank"], 1)
        rs = self._get(
            "/api/v1/history/rankings", {"date": "2026-09-07", "kind": "street", "district": "杨浦区"}
        )
        self.assertLessEqual(len(rs["items"]), 10)
        self.assertTrue(all(i["district"] == "杨浦区" for i in rs["items"]))
        ps = self._get("/api/v1/history/pile-structure", {"date": "2026-09-07"})
        groups = {g["group_key"]: g for g in ps["groups"]}
        self.assertEqual(set(groups), {"ac", "dc", "v2g", "unlimited"})
        self.assertEqual(groups["ac"]["pile_count"], 23772)
        self.assertAlmostEqual(groups["ac"]["count_share"], 0.4192, places=4)
        self.assertAlmostEqual(groups["ac"]["capacity_share"], 0.02319, places=4)
        gap = self._get("/api/v1/history/supply", {"date": "2026-09-07", "kind": "gap"})
        self.assertEqual(len(gap["items"]), 50)
        scores = [i["score"] for i in gap["items"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertIn("无桩", gap["scope_note"])
        idle = self._get("/api/v1/history/supply", {"date": "2026-09-07", "kind": "idle"})
        self.assertEqual(len(idle["items"]), 50)
        self.assertTrue(all(i["pile_count"] > 0 for i in idle["items"]))

    def test_grid_detail_and_quality(self) -> None:
        g = self._get("/api/v1/history/grid/125_120", {"date": "2026-09-07", "slot": 73})
        self.assertEqual(g["grid"]["district"], "杨浦区")
        self.assertEqual(g["grid"]["street"], "长海路街道")
        self.assertEqual(len(g["metrics"]), 8)
        m = {i["key"]: i for i in g["metrics"]}
        self.assertIsNotNone(m["energy_kwh"]["value"])
        self.assertIsNotNone(m["vehicle_pile_ratio"]["value"])
        self.assertAlmostEqual(g["slot_metrics"]["charge_load_kw"]["value"], 138.8, places=1)
        q = self._get("/api/v1/history/quality", {"date": "2026-09-07"})
        qi = {i["key"]: i for i in q["items"]}
        self.assertEqual(qi["outage_missing_rate_piled"]["numerator"], 10519)
        self.assertEqual(qi["outage_missing_rate_piled"]["denominator"], 60000)
        self.assertAlmostEqual(qi["outage_missing_rate_piled"]["value"], 0.17531666666666668, places=10)
        self.assertAlmostEqual(qi["outage_missing_rate_all"]["value"], 0.031184038894817977, places=10)
        self.assertAlmostEqual(qi["outage_missing_rate_all_observed"]["value"], 0.16861733665362266, places=10)
        self.assertEqual(q["pending_verification"], [])

    def test_daily_trend(self) -> None:
        d = self._get(
            "/api/v1/history/daily-trend", {"from_date": "2026-09-01", "to_date": "2026-09-07"}
        )
        self.assertEqual(len(d["points"]), 7)
        pts = {p["date"]: p for p in d["points"]}
        self.assertAlmostEqual(pts["2026-09-07"]["energy_kwh"], 2465487.45, places=2)
        self.assertAlmostEqual(pts["2026-09-07"]["peak_load_kw"], 204550.6, places=1)


if __name__ == "__main__":
    unittest.main()
