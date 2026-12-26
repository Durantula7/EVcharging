"""Deterministic 6-intent parameterized SQL template primary path (Owned by Role C)."""

from __future__ import annotations

from typing import Literal

from app.agents.lexicon import extract_slots
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.parser import parse_rule_based

IntentType = Literal["aggregate", "ranking", "filter", "time", "compare", "navigate"]
INTENT_TYPES: tuple[IntentType, ...] = ("aggregate", "ranking", "filter", "time", "compare", "navigate")


def match_sql_template(question: str) -> tuple[str, tuple] | None:
    """Match high-frequency questions to parameterized SQL templates in <5ms (Role C)."""
    slots = extract_slots(question)
    spec, confidence = parse_rule_based(question, slots)
    if spec is None or confidence < 0.7:
        return None
    try:
        compiled = compile_queryspec(spec)
    except Exception:
        return None
    return compiled.sql, tuple(compiled.params.values())


__all__ = [
    "INTENT_TYPES",
    "IntentType",
    "match_sql_template",
]
