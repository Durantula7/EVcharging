"""Scores on identical grid/time pairs, and calibrated, scope-specific curves."""

import numpy as np

BAND = "9 月 5–6 日同范围实测−预测残差 P05–P95"


def evaluate(actual, predicted, baseline):
    # Validity and denominator are shared by the two models.
    keep = np.isfinite(actual) & np.isfinite(predicted) & np.isfinite(baseline)
    err = predicted[keep] - actual[keep]
    total = float(actual[keep].sum())
    wape = float(abs(err).sum() / total) if total else None
    base = float(abs(baseline[keep] - actual[keep]).sum() / total) if total else None
    keep[68:80] = False
    clean = actual[keep].sum()
    return dict(
        valid_count=int(err.size), wape=wape, baseline_wape=base,
        mae_kw=float(abs(err).mean()) if err.size else None,
        rmse_kw=float(np.sqrt(np.mean(err**2))) if err.size else None,
        relative_improvement=(base - wape) / base if base else None,
        no_gap_count=int(keep.sum()),
        no_gap_wape=float(abs(predicted[keep] - actual[keep]).sum() / clean) if clean else None,
    )


def interval(residuals):
    # Aggregate each validation slot BEFORE taking quantiles across slots.
    valid = np.isfinite(residuals).any(axis=1)
    if not valid.any():
        return None, None, 0
    totals = np.nansum(residuals[valid], axis=1)
    lo, hi = np.quantile(totals, [0.05, 0.95])
    return float(lo), float(hi), int(valid.sum())


def point(slot, actual_kw, predicted_kw, baseline_kw, forecast_total_kw, valid_count, expected_count, lo, hi):
    paired = bool(valid_count and actual_kw is not None and predicted_kw is not None)
    pred = predicted_kw if paired else forecast_total_kw
    if not paired:
        actual_kw = baseline_kw = None
    diff = pred - actual_kw if paired else None
    unmatched = None if forecast_total_kw is None else max(0., forecast_total_kw - (pred if paired else 0.))
    return dict(
        slot=slot, actual_kw=actual_kw, predicted_kw=pred, baseline_kw=baseline_kw,
        lower_kw=max(0, pred + lo) if lo is not None and pred is not None else None,
        upper_kw=max(0, pred + hi) if hi is not None and pred is not None else None,
        forecast_total_kw=forecast_total_kw, valid_count=valid_count, expected_count=expected_count,
        prediction_only_kw=unmatched, prediction_only_count=expected_count-valid_count,
        paired_predicted_kw=pred if paired else None,
        error_kw=diff, absolute_error_kw=abs(diff) if diff is not None else None,
        relative_error=abs(diff) / actual_kw if actual_kw and diff is not None else None,
        quality="ok" if paired and valid_count == expected_count else ("partial" if paired else "missing"),
    )


def curve(actual, predicted, baseline, band):
    mask = np.isfinite(actual) & np.isfinite(predicted)
    for index, valid in enumerate(mask):
        sums = [float(x[index, valid].sum()) if valid.any() else None
                for x in (actual, predicted, baseline)]
        if not np.isfinite(baseline[index, valid]).all():
            sums[2] = None
        yield point(index + 1, *sums, float(predicted[index].sum()), int(valid.sum()),
                    len(valid), *band[:2])


def summary(actual, predicted, selection):
    """Per-grid and aggregate errors for precisely the same observed grid slots."""
    y = actual[selection]
    err = np.where(selection, predicted - actual, 0.0)
    count = int(y.size)
    total = float(y.sum())
    return dict(valid_count=count,
                wape=float(np.abs(err).sum() / total) if total else None,
                city_wape=float(np.abs(err.sum(axis=1)).sum() / total) if total else None,
                mae_kw=float(np.abs(err).sum() / count) if count else None,
                rmse_kw=float(np.sqrt(np.square(err).sum() / count)) if count else None)


def diagnostics(actual, prediction, baseline, previous, global_mean, ridge, raw):
    valid = np.isfinite(actual) & np.isfinite(prediction)
    pairs = valid & np.isfinite(baseline)
    lag = pairs & np.isfinite(previous)
    slots = np.arange(1, len(actual) + 1)[:, None]
    periods = [("全日", np.ones_like(slots, bool)), ("剔除故障窗口", (slots < 69) | (slots > 80)),
               ("早高峰 07–10 时", (slots >= 29) & (slots <= 40)),
               ("故障窗口 17–20 时", (slots >= 69) & (slots <= 80))]
    comparisons = [("本次模型", prediction), ("同段均值", baseline), ("前一天同段", previous),
                   ("全局均值", global_mean), ("岭回归", ridge)]
    return dict(city_wape=summary(actual, prediction, valid)["city_wape"],
                candidate_count=int(actual.size), prediction_only_count=int((~valid).sum()),
                missing_or_dirty_count=int((~np.isfinite(raw)).sum()),
                inflated_count=int((np.isfinite(raw) & ~np.isfinite(actual)).sum()),
                ridge_wape=summary(actual, ridge, pairs)["wape"],
                periods=[dict(label=label, **summary(actual, prediction, pairs & select))
                         for label, select in periods],
                benchmarks=[dict(label=label, **summary(actual, p, lag)) for label, p in comparisons])
