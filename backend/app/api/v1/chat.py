"""Multi-turn intelligent QA endpoint: POST /api/v1/chat/turn (Owned by Role C, 1 op per v1.2 §10.6)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.schemas.chat import ChatTurnRequest

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post("/turn")
def post_chat_turn(payload: ChatTurnRequest) -> dict:
    raise HTTPException(
        status_code=501,
        detail=(
            f"POST /api/v1/chat/turn 尚未实现（归属 Role C，session={payload.session_id!r}，"
            "详见《开发与协作指南.md》v1.2 §10.6）"
        ),
    )
