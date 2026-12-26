"""Hive integration tests (optional; run when local Docker Hive is enabled and reachable)."""

from __future__ import annotations

import asyncio
import socket
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _hive_ready() -> bool:
    try:
        from app.config import get_settings

        s = get_settings()
        if not s.hive_enabled:
            return False
        with socket.create_connection((s.hive_host, int(s.hive_port)), timeout=1.5):
            return True
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_hive_ready(), "Hive disabled or HiveServer2 unreachable (start docker compose --profile hive up -d hive)")
class HivePortsTests(unittest.TestCase):
    def test_select_hive_ads_kpi(self) -> None:
        from app.data_sources.ports import get_default_ports

        async def run():
            return await get_default_ports().select(
                "hive",
                "SELECT `date`, energy_kwh, peak_load_kw, peak_slot FROM cpw_app.ads_kpi "
                "WHERE `date`='2026-09-07'",
            )

        res = asyncio.run(run())
        self.assertEqual(res["mode"], "real")
        self.assertTrue(res["source"].startswith("hive."))
        self.assertEqual(len(res["rows"]), 1)
        row = res["rows"][0]
        self.assertEqual(row["date"], "2026-09-07")
        self.assertAlmostEqual(float(row["energy_kwh"]), 2465487.45, places=2)
        self.assertAlmostEqual(float(row["peak_load_kw"]), 204550.6, places=1)
        self.assertEqual(int(row["peak_slot"]), 72)

    def test_select_hive_dim_grid(self) -> None:
        from app.data_sources.ports import get_default_ports

        async def run():
            return await get_default_ports().select(
                "hive", "SELECT COUNT(*) AS n FROM cpw_app.dim_grid WHERE district='杨浦区'"
            )

        res = asyncio.run(run())
        self.assertEqual(int(res["rows"][0]["n"]), 238)

    def test_health_reports_hive_connected(self) -> None:
        from fastapi.testclient import TestClient

        from app.main import create_app

        with TestClient(create_app()) as client:
            body = client.get("/api/v1/health").json()
        hive = next(s for s in body["data"]["sources"] if s["name"] == "hive")
        self.assertTrue(hive["connected"])
        self.assertEqual(hive["mode"], "real")


if __name__ == "__main__":
    unittest.main()
