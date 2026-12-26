"""Contract-compliant placeholder forecast generator (Role B / P4).

When `fusion.zip` weights are absent (`FORECAST_MODE=placeholder`), generates non-negative
479,872-row `ads_forecast` and 96-row `ads_forecast_series` records with explicit
`placeholder=True` metadata so P1/P4 panels and warning rules can be verified end-to-end.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlaceholderConfig:
    data_date: str = "2026-09-07"
    target_rows: int = 479872
    random_seed: int = 42
    placeholder_flag: bool = True


def generate_placeholder_forecasts(config: PlaceholderConfig | None = None) -> int:
    """Generate placeholder forecast tables in MySQL `cpw_app` (implement in Phase 4)."""
    cfg = config or PlaceholderConfig()
    raise NotImplementedError(
        f"Placeholder forecast generation is owned by Role B (target_rows={cfg.target_rows})."
    )
