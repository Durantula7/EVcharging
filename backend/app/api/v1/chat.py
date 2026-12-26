"""P2 intelligent QA / Agent orchestration endpoints (Owned by Role C).

Contract reference: docs/api-contract.md
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.agents.guard import WHITELIST_TABLES
from app.agents.orchestrator import ChatRequest
from app.config import get_settings
from app.schemas.common import ApiResponse, Meta

router = APIRouter(prefix="/chat", tags=["chat"])


@router.get("/health", response_model=ApiResponse[dict])
def get_chat_health() -> ApiResponse[dict]:
    """Report NL2SQL / Agent readiness, LLM mode, and whitelist table count."""
    settings = get_settings()
    return ApiResponse(
        meta=Meta(source="agents.health", placeholder=False),
        data={
            "status": "ok",
            "llm_enabled": settings.llm_enabled,
            "llm_model": settings.llm_model if settings.llm_enabled else "rule-template-only",
            "whitelist_tables": len(WHITELIST_TABLES),
            "max_rows": settings.nl2sql_max_rows,
        },
    )


@router.post("")
def ask_question(payload: ChatRequest) -> dict:
    raise HTTPException(
        status_code=501,
        detail=(
            f"POST /api/chat is owned by Role C (Agent Orchestration); "
            f"received question={payload.question!r}. Implement per docs/api-contract.md."
        ),
    )
