"""Regression tests for causality, paired evaluation and four-step publication."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.forecast import WarningThreshold, evaluate_grid_warning
from app.services.forecast.evaluation import curve, evaluate, interval
from app.services.forecast.model import predict_blind, predict_rolling, profile, train
from app.services.forecast.service import ForecastQuery, target


def test_future_labels_cannot_affect_published_predictions():
    rng = np.random.default_rng(17)
    raw = rng.uniform(0, 10, (7, 96, 5, 4))
    static = rng.uniform(1, 50, (5, 2))
    history = raw[:4].reshape(-1, 5, 4)
    model = train(history, static)
    with pytest.raises(ValueError):
        train(raw.reshape(-1, 5, 4), static)
    template = profile(history, 4)
    frozen = predict_blind(model[0], template, static)
    initial = predict_rolling(model, template, static, raw[5], raw[6])
    # Corrupt all windows starting at and after 12:00. At 12:00 the latest
    # available reading is still the 11:45-12:00 window (index 47).
    raw[6, 48:] += 400
    replay = predict_rolling(model, template, static, raw[5], raw[6])
    for h in range(1, 5):
        np.testing.assert_array_equal(initial[h-1, :49+h], replay[h-1, :49+h])
        assert not np.array_equal(initial[h-1, 49+h:], replay[h-1, 49+h:])
    np.testing.assert_array_equal(frozen, predict_blind(model[0], profile(history, 4), static))
    assert (initial >= 0).all()


def test_pairing_drops_missing_but_keeps_zero_and_partial_totals():
    actual = np.array([[0., 12., np.nan], [np.nan, np.nan, np.nan]])
    pred = np.array([[5., 10., 100.], [3., 5., 20.]])
    base = np.array([[1., 18., 70.], [4., 6., 23.]])
    scores = evaluate(actual, pred, base)
    assert scores["valid_count"] == 2 and scores["wape"] == pytest.approx(7/12)
    assert scores["baseline_wape"] == scores["wape"]
    p, missing = curve(actual, pred, base, (-20, 5, 1))
    assert (p["forecast_total_kw"], p["predicted_kw"], p["actual_kw"], p["error_kw"]) == (115, 15, 12, 3)
    assert p["lower_kw"] == 0
    assert missing["predicted_kw"] == 28 and missing["actual_kw"] is None and missing["error_kw"] is None
    assert evaluate(actual[:, :1], pred[:, :1], base[:, :1])["wape"] is None


def test_band_is_computed_on_aggregate_before_quantile():
    assert interval(np.array([[100, -100], [-50, 50]])) == (0., 0., 2)
    assert interval(np.full((96, 3), np.nan)) == (None, None, 0)


def test_risk_uses_strict_thresholds_and_distinguishes_incomplete_data():
    assert evaluate_grid_warning(90, 100, 8, 10) == "normal"
    assert evaluate_grid_warning(91, 100, None, 10) == "overload"
    assert evaluate_grid_warning(91, 100, 9, 10, WarningThreshold(overload_enabled=False)) == "queue"
    assert evaluate_grid_warning(None, 100, 9, 10) == "queue"
    assert evaluate_grid_warning(80, 100, None, 10) == "missing"


def test_no_reuse_of_earlier_day_at_midnight():
    assert target("2026-09-06", 97) == ("2026-09-07", 1)
    assert target("2026-09-07", 100) == ("2026-09-08", 4)
    with ForecastQuery() as query:
        query.metrics = {"evaluation_scope": "city", "valid_count": 123}
        assert all(w["risk"] == "missing" for w in query.overview("2026-09-07", 96)["warnings"])


def test_boosted_rollout_never_reads_a_still_open_window():
    from app.services.forecast.boost import rolling_load, predictors
    from app.services.forecast.quality import inflated

    frozen = np.full((96, 4), 10.)
    observed = np.full((96, 4, 4), 10.)
    original = rolling_load(frozen, observed)
    observed[48:] = 40.
    changed = rolling_load(frozen, observed)
    for h in range(1, 5):
        np.testing.assert_array_equal(original[h-1, :49+h], changed[h-1, :49+h])
        assert changed[h-1, -1].mean() > original[h-1, -1].mean()
    with pytest.raises(ValueError):
        predictors([observed] * 5, np.ones((4, 2)))
    assert inflated(53, 1, 7)
    assert not inflated(53, 8, 7)
    assert not inflated(0, 0, 7)


def test_full_forecast_and_paired_errors_are_separate():
    from app.services.forecast.evaluation import summary
    actual = np.array([[1., 3., np.nan], [np.nan, np.nan, np.nan]])
    pred = np.array([[2., 2., 10.], [5., 6., 7.]])
    stats = summary(actual, pred, np.isfinite(actual))
    assert stats["wape"] == .5 and stats["city_wape"] == 0
    partly, empty = curve(actual, pred, pred, (-1, 1))
    assert partly["prediction_only_kw"] == 10 and partly["forecast_total_kw"] == 14
    assert empty["prediction_only_kw"] == empty["predicted_kw"] == 18
    for field in ("actual_kw", "baseline_kw", "paired_predicted_kw", "error_kw", "relative_error", "absolute_error_kw"):
        assert empty[field] is None
