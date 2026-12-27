"""Forecast evaluation metrics (WAPE / MAE / RMSE) owned by Role C."""

from __future__ import annotations

import math
from typing import Sequence


def compute_metrics(y_true: Sequence[float], y_pred: Sequence[float]) -> dict[str, float | None]:
    """Compute WAPE, MAE, and RMSE over aligned non-empty numeric sequences."""
    if len(y_true) != len(y_pred):
        raise ValueError(f"Length mismatch: y_true={len(y_true)}, y_pred={len(y_pred)}")
    if len(y_true) == 0:
        raise ValueError("Cannot compute forecast metrics on empty sequences")

    n = len(y_true)
    abs_err_sum = sum(abs(p - t) for t, p in zip(y_true, y_pred))
    sq_err_sum = sum((p - t) ** 2 for t, p in zip(y_true, y_pred))
    actual_sum = sum(abs(t) for t in y_true)

    mae = abs_err_sum / n
    rmse = math.sqrt(sq_err_sum / n)
    wape = (abs_err_sum / actual_sum) if actual_sum > 0 else None
    return {"wape": wape, "mae": mae, "rmse": rmse}
