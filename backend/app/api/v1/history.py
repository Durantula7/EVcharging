"""P1 historical overview, geo heatmap, supply gap, and data quality routes (Shared Base).

Contract reference: docs/api-contract.md
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["history"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} is a Shared Base skeleton endpoint; implement in Phase 2 per docs/api-contract.md.",
    )


@router.get("/overview")
def get_overview(data_date: str = Query(default="2026-09-07")) -> dict:
    _not_implemented(f"GET /api/overview (data_date={data_date})")


@router.get("/timeseries")
def get_timeseries(
    data_date: str = Query(default="2026-09-07"),
    district: str | None = Query(default=None),
    street: str | None = Query(default=None),
) -> dict:
    _not_implemented(f"GET /api/timeseries (data_date={data_date}, district={district}, street={street})")


@router.get("/pile/structure")
def get_pile_structure() -> dict:
    _not_implemented("GET /api/pile/structure")


@router.get("/heatmap")
def get_heatmap(
    slot: int = Query(default=0, ge=0, le=96),
    metric: str = Query(default="charge_load"),
    mode: str = Query(default="grid"),
) -> dict:
    _not_implemented(f"GET /api/heatmap (slot={slot}, metric={metric}, mode={mode})")


@router.get("/grid/{grid_id}")
def get_grid_detail(grid_id: str) -> dict:
    _not_implemented(f"GET /api/grid/{grid_id}")


@router.get("/streets")
def get_streets(district: str | None = Query(default=None), top_n: int = Query(default=10, ge=1, le=50)) -> dict:
    _not_implemented(f"GET /api/streets (district={district}, top_n={top_n})")


@router.get("/street/{district}/{street}")
def get_street_detail(district: str, street: str) -> dict:
    _not_implemented(f"GET /api/street/{district}/{street}")


@router.get("/supply/gap")
def get_supply_gap() -> dict:
    _not_implemented("GET /api/supply/gap")


@router.get("/quality")
def get_data_quality() -> dict:
    _not_implemented("GET /api/quality")
