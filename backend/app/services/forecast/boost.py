"""Grid-level load forecasting with a historical daily profile and causal updates."""
from __future__ import annotations

import warnings

import numpy as np

from .panel import LOAD, OCCUPIED, TRAFFIC, SLOTS


def predictors(history, static, extras=None):
    """Only complete earlier days are admissible. No label appears in its own features."""
    if not 1 <= len(history) <= 4:
        raise ValueError("需要 1–4 天的历史数据")
    samples = np.asarray(history, dtype=np.float32)
    n = len(static)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        avg = np.nanmean(samples, axis=0)
        load = samples[..., LOAD]
        med = np.nanmedian(load, axis=0)
        daily = np.nanmean(avg, axis=0)
        typ = np.nanmedian(avg[..., LOAD], axis=0)
        high = np.nanquantile(avg[..., LOAD], .90, axis=0)
        slot_mean = np.nanmean(avg[..., LOAD], axis=1, keepdims=True)
        power = avg[..., LOAD]
        occupied = avg[..., OCCUPIED]
        phase = 2 * np.pi * np.arange(SLOTS)[:, None] / SLOTS
        names = {
            "slot": np.arange(SLOTS)[:, None],
            "sin_time": np.sin(phase), "cos_time": np.cos(phase),
            "capacity": static[:, 0], "piles": static[:, 1],
            "grid_mean": daily[:, LOAD], "grid_median": typ, "grid_p90": high,
            "grid_traffic": daily[:, TRAFFIC], "grid_occupied": daily[:, OCCUPIED],
            "slot_mean": slot_mean, "mean": power, "median": med,
            "min": np.nanmin(load, axis=0), "max": np.nanmax(load, axis=0),
            "last_day": load[-1], "spread": np.nanstd(load, axis=0),
            "daily_spread": np.nanstd(power, axis=0),
            "available": np.isfinite(load).sum(axis=0),
            "traffic": avg[..., TRAFFIC], "occupied": occupied, "cars": avg[..., 1],
            "kw_per_pile": power / (.5 + occupied),
            "typical_kw_per_pile": daily[:, LOAD] / (.5 + daily[:, OCCUPIED]),
            "traffic_ratio": avg[..., TRAFFIC] / (1 + daily[:, TRAFFIC]),
            "relative_load": med / (1 + daily[:, LOAD]),
            "occupancy_rate": occupied / np.maximum(1, static[:, 1]),
            "city_x_grid": slot_mean * daily[:, LOAD],
        }
        if extras is not None:
            if len(extras) != len(history):
                raise ValueError("桩侧、网侧与车侧历史天数不匹配")
            context = np.nanmean(np.asarray(extras, dtype=np.float32), axis=0)
            names.update(ac_occupied=context[..., 0], other_occupied=occupied - context[..., 0],
                         pv_kw=context[..., 1], station_kw=context[..., 2],
                         mean_soc=context[..., 3], typical_soc=np.nanmean(context[..., 3], axis=0))
    features = np.empty((SLOTS, n, len(names)), dtype=np.float32)
    for i, col in enumerate(names.values()):
        features[:, :, i] = col
    return features.reshape(-1, len(names)), list(names)


def fit(days, static, extras=None):
    """Fit MAE (the numerator of WAPE) on Sep 2–4. Hold validation and test out."""
    import lightgbm as lgb

    if len(days) not in (3, 4):
        raise ValueError("只能使用 9 月 1–4 日内的数据拟合")
    rows = SLOTS * len(static)
    for i in range(1, len(days)):
        block, names = predictors(days[:i], static, extras[:i] if extras is not None else None)
        if i == 1:
            x = np.empty((rows * (len(days)-1), len(names)), dtype=np.float32)
            y = np.empty(len(x), dtype=np.float32)
        selection = slice(rows * (i - 1), rows * i)
        x[selection] = block
        y[selection] = days[i][..., LOAD].ravel()
    valid = np.isfinite(y)
    dataset = lgb.Dataset(x[valid], label=y[valid], feature_name=names)
    del x, y, block
    return lgb.train(dict(objective="regression_l1", learning_rate=.08, num_leaves=45,
                          min_data_in_leaf=180, feature_fraction=.85, max_bin=127,
                          num_threads=6, seed=42, deterministic=True, force_col_wise=True,
                          verbosity=-1), dataset, num_boost_round=160)


def forecast(model, history, static, extras=None):
    matrix, _ = predictors(history, static, extras)
    pred = model.predict(matrix, num_threads=6).reshape(SLOTS, len(static))
    return np.maximum(0., pred)


def reconcile(pred, history, strength):
    """Anchor the sum of conditional medians to a robust historical per-slot city profile."""
    measured = np.array([day[..., LOAD] for day in history])
    target = np.nanmedian(np.nanmean(measured, axis=2), axis=0)
    level = pred.mean(axis=1)
    ratio = np.divide(target, level, out=np.ones_like(level), where=(level > 0) & np.isfinite(target))
    return pred * (1 + strength * (ratio[:, None] - 1))


def rolling_load(frozen, observed, steps=4):
    """Adapt to day-wide shifts using only complete windows and matched grids."""
    result = np.empty((steps, *frozen.shape))
    ratios = []
    for issue in range(-steps, SLOTS - 1):
        if issue > 0:
            actual = observed[issue - 1, :, LOAD]
            valid = np.isfinite(actual)
            expected = frozen[issue - 1, valid].sum()
            ratio = actual[valid].sum() / expected if expected > 0 and valid.mean() >= .5 else np.nan
            ratios.append(ratio)
        usable = np.asarray(ratios[-4:])
        usable = usable[np.isfinite(usable)]
        # A single abnormal window must not drive the full city even during a data outage.
        correction = np.clip(np.median(usable), .7, 1.3) - 1 if len(usable) >= 2 else 0.
        for step in range(1, steps + 1):
            slot = issue + step
            if 0 <= slot < SLOTS:
                result[step - 1, slot] = frozen[slot] * (1 + correction * .85 ** step)
    return result
