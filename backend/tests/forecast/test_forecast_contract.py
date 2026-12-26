"""Role C Forecast contract tests aligned with 开发与协作指南.md v1.2 §8.3, §10.5, §11.6."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class RoleCForecastContractTests(unittest.TestCase):
    def test_forecast_metrics_and_nan_safe_warning(self) -> None:
        from app.services.forecast import (
            ForecastService,
            WarningThreshold,
            compute_metrics,
            evaluate_grid_warning,
        )

        metrics = compute_metrics([100.0, 200.0], [110.0, 180.0])
        self.assertAlmostEqual(metrics["wape"], 30.0 / 300.0, places=6)
        self.assertAlmostEqual(metrics["mae"], 15.0, places=6)
        self.assertAlmostEqual(metrics["rmse"], (500.0 / 2.0) ** 0.5, places=6)

        svc = ForecastService()
        self.assertEqual(svc.thresholds.overload_ratio, 0.9)
        self.assertEqual(evaluate_grid_warning(498.0, 520.0, 10.0, 50), "overload")
        self.assertEqual(evaluate_grid_warning(100.0, 520.0, 46.0, 50), "queue")
        self.assertEqual(evaluate_grid_warning(100.0, 520.0, 10.0, 50), "normal")
        self.assertEqual(evaluate_grid_warning(None, 520.0, 10.0, 50), "missing")
        self.assertEqual(evaluate_grid_warning(float("nan"), 520.0, 10.0, 50), "missing")
        self.assertEqual(evaluate_grid_warning(float("inf"), 520.0, 10.0, 50), "missing")
        self.assertEqual(
            evaluate_grid_warning(100.0, 520.0, 10.0, 50, WarningThreshold(overload_ratio=0.15)),
            "overload",
        )

    def test_forecast_grid_detail_schema(self) -> None:
        from app.schemas.forecast import ForecastGridDetailData

        item = ForecastGridDetailData(
            grid_id="125_120",
            lng=121.516325,
            lat=31.324477,
            district="杨浦区",
            street="长海路街道",
            date="2026-09-07",
            target_slot=73,
            issued_at="2026-09-07T17:45:00+08:00",
            model_name="grid_slot_mean",
            placeholder=False,
            predicted_charge_load_kw=130.0,
            capacity_kw=100.0,
            predicted_charging_veh_count=5.0,
            pile_count=10,
            overload_threshold=0.9,
            queue_threshold=0.8,
            risk="overload",
            quality="ok",
        )
        self.assertEqual(item.target_slot, 73)
        self.assertEqual(item.risk, "overload")


if __name__ == "__main__":
    unittest.main()
