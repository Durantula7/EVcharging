"""Deterministic 6-intent parameterized SQL template primary path (Owned by Role C)."""

from __future__ import annotations

from typing import Literal

IntentType = Literal["aggregate", "ranking", "filter", "time", "compare", "navigate"]
INTENT_TYPES: tuple[IntentType, ...] = ("aggregate", "ranking", "filter", "time", "compare", "navigate")


def match_sql_template(question: str) -> tuple[str, tuple] | None:
    """Match high-frequency questions to parameterized SQL templates in <5ms (Role C)."""
    raise NotImplementedError(
        f"Template matcher is owned by Role C (question={question!r})."
    )
