"""Minimal server-side PendingOffer state machine for deterministic 0-LLM follow-ups."""
from __future__ import annotations

import re
import time
from typing import Any, Literal

from pydantic import Field, ValidationError

from app.agents.runtime.execution import ClosedInput

_REJECT_RE = re.compile(
    r"^(?:不用了?|不需要了?|算了|取消|暂不|先不用|不必了?|不了|不要了?)[。！!~～]*$"
)
_AFFIRM_RE = re.compile(
    r"^(?:需要|好的?|可以|行|继续|嗯|是的?|对|帮我查|查一下|复算|按共同网格(?:复算)?|可以的|好呀|好啊)[。！!~～]*$"
)


class PendingOffer(ClosedInput):
    kind: Literal["common_grid_recompute"]
    tool: Literal["compare_realtime_load"]
    arguments: dict[str, Any] = Field(default_factory=dict)
    prompt: str = Field(default="", max_length=200)
    expires: float


def normalize_short_reply(text: str) -> str:
    cleaned = re.sub(r"\s+", "", (text or "").strip())
    return cleaned if cleaned and len(cleaned) <= 20 else ""


def is_short_reject(text: str) -> bool:
    short = normalize_short_reply(text)
    return bool(short and _REJECT_RE.fullmatch(short))


def is_short_affirm(text: str) -> bool:
    short = normalize_short_reply(text)
    return bool(short and _AFFIRM_RE.fullmatch(short))


def valid_offer(raw: Any) -> PendingOffer | None:
    if not isinstance(raw, dict):
        return None
    try:
        offer = PendingOffer.model_validate(raw)
    except ValidationError:
        return None
    return offer if offer.expires > time.time() else None


def build_common_grid_offer(
    card: dict[str, Any],
    conditions: dict[str, Any],
    ttl_sec: int,
) -> dict[str, Any] | None:
    """Offer a 0-LLM common-grid recomputation when daily observed coverage diverges."""
    if card.get("status") != "ok":
        return None
    facts = card.get("facts") or {}
    if facts.get("common_only") or not isinstance(facts.get("days"), int):
        return None
    observed_counts = facts.get("observed_counts") or []
    diverged = facts.get("same_keys") is False or len(set(observed_counts)) > 1
    if not diverged:
        return None
    scope = {
        k: conditions[k]
        for k in ("district", "street", "grid_id")
        if conditions.get(k)
    }
    args: dict[str, Any] = {
        "objective": "按固定共同网格复算同期变化",
        "sample_policy": "common",
        "references": [{"result_id": card["result_id"], "use": "window"}],
    }
    if scope:
        args["scope"] = scope
    if conditions.get("metric") in ("charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"):
        args["metric"] = conditions["metric"]
    if conditions.get("source"):
        args["source"] = conditions["source"]
    if isinstance(facts.get("days"), int) and 1 <= facts["days"] <= 6:
        args["baseline_days"] = facts["days"]
    return PendingOffer(
        kind="common_grid_recompute",
        tool="compare_realtime_load",
        arguments=args,
        prompt="各日有效网格存在差异，是否按固定共同网格复算？",
        expires=time.time() + max(60, int(ttl_sec)),
    ).model_dump()
