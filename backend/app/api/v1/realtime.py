"""P3 realtime stream overview, alerts, rules, and SSE routes (Shared Base).

Contract reference: docs/api-contract.md
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/realtime", tags=["realtime"])


def _not_implemented(endpoint: str) -> None:
    raise HTTPException(
        status_code=501,
        detail=f"{endpoint} is a Shared Base skeleton endpoint; implement in Phase 3 per docs/api-contract.md.",
    )


@router.get("/overview")
def get_realtime_overview() -> dict:
    _not_implemented("GET /api/realtime/overview")


@router.get("/heatmap")
def get_realtime_heatmap() -> dict:
    _not_implemented("GET /api/realtime/heatmap")


@router.get("/alerts")
def get_realtime_alerts() -> dict:
    _not_implemented("GET /api/realtime/alerts")


@router.post("/alerts/{alert_id}/ack")
def ack_realtime_alert(alert_id: str) -> dict:
    _not_implemented(f"POST /api/realtime/alerts/{alert_id}/ack")


@router.get("/rules")
def get_realtime_rules() -> dict:
    _not_implemented("GET /api/realtime/rules")


@router.put("/rules/{rule_id}")
def update_realtime_rule(rule_id: str) -> dict:
    _not_implemented(f"PUT /api/realtime/rules/{rule_id}")


@router.get("/state")
def get_realtime_state() -> dict:
    _not_implemented("GET /api/realtime/state")


@router.get("/stream")
def stream_realtime_events() -> dict:
    _not_implemented("GET /api/realtime/stream (SSE)")
