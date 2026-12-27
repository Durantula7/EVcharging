"""Direct, time-causal ridge models for 15/30/45/60 minutes and a frozen day ahead."""

import numpy as np

from .panel import LOAD, SLOTS

ROLLING = "lightgbm_rolling"
BLIND = "lightgbm_day_ahead"
STEPS = (0, 1, 2, 3, 4)  # zero denotes the frozen profile, not a zero-minute forecast


def mean_valid(values, axis=0):
    n = np.isfinite(values).sum(axis=axis)
    return np.divide(np.nansum(values, axis=axis), n, out=np.full(n.shape, np.nan), where=n > 0)


def profile(history, day):
    """Earlier workdays only. Keep 4 slots embargoed for pre-midnight issue times."""
    end = min(day, 4) * SLOTS
    samples = history[:end].copy().reshape(-1, SLOTS, *history.shape[1:])
    if day <= 4:
        samples[-1, -4:] = np.nan
    typical = mean_valid(samples)
    return typical, mean_valid(typical)


def features(template, slot, static, past=None):
    # slot is zero-based here. No current-day measurements enter the day-ahead model.
    angle = 2 * np.pi * slot / SLOTS
    typical_day, day_mean = template
    neighborhood = mean_valid(typical_day[max(0, slot - 3):slot + 4])
    local = np.where(np.isfinite(neighborhood), neighborhood, day_mean)
    typical = np.where(np.isfinite(typical_day[slot]), typical_day[slot], local)
    cols = [np.ones(len(static)), *static.T, *day_mean.T, *local.T, *typical.T]
    for wave in (np.sin(angle), np.cos(angle), np.sin(2 * angle), np.cos(2 * angle)):
        cols.extend([np.full(len(static), wave), day_mean[:, LOAD] * wave, day_mean[:, 1] * wave])
    if past is not None:
        # past ends STRICTLY before the start of the issue slot. A 15-min average
        # for the issue slot itself won't be known until after publication.
        recent = mean_valid(past[-4:])
        recent = np.where(np.isfinite(recent), recent, local)
        last = np.where(np.isfinite(past[-1]), past[-1], recent)
        cols.extend([*last.T, *recent.T, *mean_valid(past[-12:]).T,
                     *np.isnan(past[-1]).T, np.sqrt(last[:, LOAD]), np.sqrt(last[:, 1])])
    return np.nan_to_num(np.column_stack(cols), nan=0.0)


def solve(gram, xy, ridge=0.001):
    # Penalise standardized slopes, leave intercept unpenalized.
    if not gram[0, 0]:
        raise ValueError("训练集内没有有效标签")
    variance = np.maximum(0, np.diag(gram) - gram[0] ** 2 / gram[0, 0])
    penalty = np.maximum(variance, 1.0) * ridge
    penalty[0] = 0
    return np.linalg.solve(gram + np.diag(penalty), xy)


def train(history, static):
    """Accumulate sufficient statistics without materializing 1.44 M feature rows."""
    if len(history) != 4 * SLOTS:
        raise ValueError("只允许 09-01 到 09-04 进入训练流程")
    stats = {}
    for day in (1, 2, 3):
        template = profile(history, day)
        for slot in range(SLOTS):
            t = day * SLOTS + slot
            for step in STEPS:
                x = features(template, slot, static, history[:t - step] if step else None)
                for channel in (0, 1):
                    y = history[t, :, channel]
                    keep = np.isfinite(y)
                    batch = x[keep]
                    key = step, channel
                    gram, xy = stats.get(key, (0, 0))
                    stats[key] = gram + batch.T @ batch, xy + batch.T @ y[keep]
    return {step: np.column_stack([solve(*stats[step, c]) for c in (0, 1)]) for step in STEPS}


def predict_blind(weights, template, static):
    return np.maximum(0, np.stack([features(template, s, static) @ weights for s in range(SLOTS)]))


def predict_rolling(models, template, static, history, observed, steps=(1, 2, 3, 4)):
    """Replay: at each issue time reveal just the latest fully closed window."""
    out = np.empty((max(steps), SLOTS, len(static), 2))
    buffer = np.empty((16 + SLOTS, *history.shape[1:]))
    buffer[:16] = history[-16:]
    for issue in range(-max(steps), SLOTS - 1):
        if issue > 0:
            buffer[16 + issue - 1] = observed[issue - 1]
        for step in steps:
            slot = issue + step
            if 0 <= slot < SLOTS:
                x = features(template, slot, static, buffer[:16 + issue])
                out[step - 1, slot] = np.maximum(0, x @ models[step])
    return out
