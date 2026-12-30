"""Opt-in transactional check of the local P4 database. No persistent rule/ack edits."""
import os
from contextlib import nullcontext
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.forecast.service import DATE, ForecastQuery


@pytest.mark.skipif(os.getenv("TEST_FORECAST_DB") != "1", reason="requires a published course backtest")
@pytest.mark.parametrize("mode", ["blind", "rolling"])
def test_published_batch(mode):
    with ForecastQuery(mode) as query:
        result = query.overview(DATE, 72)
        series = query.series(DATE)
        assert len(series["points"]) == 96
        assert sum(p["valid_count"] for p in series["points"]) == result["metrics"]["valid_count"]
        stats = result["metrics"]
        assert stats["prediction_only_count"] + stats["valid_count"] == 480000
        assert stats["city_wape"] == pytest.approx(
            sum(p["absolute_error_kw"] for p in series["points"]) / sum(p["actual_kw"] for p in series["points"]))
        assert len({row["valid_count"] for row in stats["benchmarks"]}) == 1
        candidates = query.heatmap(DATE, 73, 1, "predicted_charge_load_kw", "grid", None, 5000)["points"]
        missing = [p for p in candidates if p["prediction_only"]]
        assert len(missing) == series["points"][72]["prediction_only_count"]
        assert all(p["actual_kw"] is None and p["value"] is not None for p in missing)
        observed = [p for p in candidates if not p["prediction_only"]]
        assert sum(p["actual_kw"] for p in observed) == pytest.approx(series["points"][72]["actual_kw"])
        assert sum(p["value"] for p in observed) == pytest.approx(series["points"][72]["predicted_kw"])
        example = query.series(DATE, "grid", missing[0]["grid_id"], 73, 73)["points"][0]
        assert example["predicted_kw"] == missing[0]["value"] and example["error_kw"] is None
        assert not result["placeholder"]
        assert query.heatmap(DATE, 73, 1, "predicted_charge_load_kw", "grid", None, 5000)["total_count"] == 5000
        assert len(query.series(DATE, "grid", "125_120")["points"]) == 96
        assert len(query.series(DATE, "district", "杨浦区")["points"]) == 96
        assert len({next(query.cells(DATE, 72+h, h, "grid", "125_120"))["issued_at"]
                    for h in range(1, 5)}) == 1


@pytest.mark.parametrize("mode", ["blind", "rolling"])
def test_isolated_rules_and_ack(mode, monkeypatch):
    """Only a dedicated test schema may be mutated. Pin every repo call to one transaction."""
    database = os.getenv("TEST_FORECAST_WRITE_DATABASE", "")
    if not database.startswith("test_") or not database.isidentifier():
        pytest.skip("requires an isolated published test_* database")
    with ForecastQuery(mode, write=True) as query:
        if query.db.settings.mysql_database.casefold() == database.casefold():
            pytest.fail("write tests must never use the application database")
        query.db.settings = query.db.settings.model_copy(update={"mysql_database": database})
        with query.db._connect() as connection:
            monkeypatch.setattr(query.db, "_connect", lambda: nullcontext(connection))
            assert query.db.fetch_one("SELECT DATABASE() AS db")["db"] == database
            connection.begin()
            try:
                query.update_rule("F-OVERLOAD", 0.9, True)
                before = query.overview(DATE, 72)["warnings"][0]["overload_count"]
                query.update_rule("F-OVERLOAD", 0.1, True)
                after = query.overview(DATE, 72)["warnings"][0]["overload_count"]
                assert after > before
                selected = query.alerts(DATE, 73, 4, "city", None, "open", 10, selected=74)
                assert selected["total"] > 0 and all(r["target_slot"] == 74 for r in selected["items"])
                alert_id = selected["items"][0]["alert_id"]
                first = query.acknowledge(alert_id, "local-regression-test")
                again = query.acknowledge(alert_id, "second-operator")
                assert first["state"] == "acknowledged" and first["acknowledged_by"] == again["acknowledged_by"]
                assert query.alerts(DATE, 73, 4, "city", None, "open", 10, selected=74)["total"] == selected["total"] - 1
            finally:
                connection.rollback()
