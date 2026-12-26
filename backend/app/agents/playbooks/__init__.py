"""Registry and matcher for L3/L4 multi-step analysis playbooks (Owned by Role C)."""

from __future__ import annotations

from typing import Any

from app.agents.lexicon import ExtractedSlots, extract_slots
from app.agents.playbooks.base import BasePlaybook, PlaybookResult
from app.agents.playbooks.data_quality import DataQualityPlaybook
from app.agents.playbooks.fault_window import FaultWindowPlaybook
from app.agents.playbooks.realtime_risk import RealtimeRiskPlaybook
from app.agents.playbooks.supply_gap import SupplyGapPlaybook

PLAYBOOKS: tuple[BasePlaybook, ...] = (
    FaultWindowPlaybook(),
    DataQualityPlaybook(),
    SupplyGapPlaybook(),
    RealtimeRiskPlaybook(),
)

PLAYBOOK_REGISTRY: dict[str, BasePlaybook] = {pb.playbook_id: pb for pb in PLAYBOOKS}


def get_playbook(playbook_id: str) -> BasePlaybook | None:
    """Look up a registered playbook by `playbook_id`."""
    return PLAYBOOK_REGISTRY.get(playbook_id)


def list_playbooks() -> list[dict[str, Any]]:
    """Return metadata for all 4 registered playbooks."""
    return [
        {
            "playbook_id": pb.playbook_id,
            "title": pb.title,
            "description": pb.description,
            "trigger_examples": list(pb.trigger_examples),
        }
        for pb in PLAYBOOKS
    ]


def match_playbook(
    question: str,
    slots: ExtractedSlots | None = None,
    context: dict[str, Any] | None = None,
    *,
    min_score: float = 0.6,
) -> BasePlaybook | None:
    """Select the highest-scoring analysis playbook matching `(question, slots, context)`."""
    q = (question or "").strip()
    if not q:
        return None
    eff_slots = slots if slots is not None else extract_slots(q)

    best_pb: BasePlaybook | None = None
    best_score = 0.0
    for pb in PLAYBOOKS:
        score = pb.matches(q, eff_slots, context)
        if score > best_score:
            best_score = score
            best_pb = pb

    if best_pb is not None and best_score >= min_score:
        return best_pb
    return None


__all__ = [
    "BasePlaybook",
    "DataQualityPlaybook",
    "FaultWindowPlaybook",
    "PLAYBOOKS",
    "PLAYBOOK_REGISTRY",
    "PlaybookResult",
    "RealtimeRiskPlaybook",
    "SupplyGapPlaybook",
    "get_playbook",
    "list_playbooks",
    "match_playbook",
]
