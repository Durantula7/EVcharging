"""Baseline forecasting metrics & reference models (Role B / P4).

Reference baselines on 2026-09-07 test set (5,000 piled grids x 96 slots):
- grid_slot_mean: WAPE ~56.95%
- lag96:          WAPE ~62.35% (55.3% excluding outage window)
- global_mean:    WAPE ~126.9%
"""

from __future__ import annotations

import math
from typing import Literal, Sequence

BaselineModelName = Literal["grid_slot_mean", "lag96", "global_mean"]


def compute_metrics(y_true: Sequence[float], y_pred: Sequence[float]) -> dict[str, float]:
    """Compute WAPE, MAE, and RMSE over aligned non-empty numeric sequences."""
    if len(y_true) != len(y_pred):
        raise ValueError(f"Length mismatch: y_true={len(y_true)}, y_pred={len(y_pred)}")
    if not y_true:
        raise ValueError("Cannot compute forecast metrics on empty sequences")

    n = len(y_true)
    abs_err_sum = sum(abs(p - t) for t, p in zip(y_true, y_pred))
    sq_err_sum = sum((p - t) ** 2 for t, p in zip(y_true, y_pred))
    actual_sum = sum(abs(t) for t in y_true)

    mae = abs_err_sum / n
    rmse = math.sqrt(sq_err_sum / n)
    wape = (abs_err_sum / actual_sum) if actual_sum > 0 else 0.0
    return {"wape": wape, "mae": mae, "rmse": rmse}


def run_baseline_recompute(model: BaselineModelName = "grid_slot_mean") -> dict[str, float]:
    """Skeleton entry point to recompute baseline metrics from MySQL `dws_panel` (Phase 4)."""
    raise NotImplementedError(
        f"Baseline recompute for {model!r} is owned by Role B (implement in Phase 4)."
    )
