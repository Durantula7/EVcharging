"""18-table whitelist metadata & lightweight schema retrieval context (Owned by Role C)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TableMeta:
    name: str
    chinese_label: str
    key_columns: tuple[str, ...]
    metric_notes: str


def retrieve_relevant_tables(question: str, top_k: int = 5) -> list[TableMeta]:
    """Retrieve the 4-6 most relevant whitelisted table schemas with metric caveats (Role C)."""
    raise NotImplementedError(
        f"Schema context retrieval is owned by Role C (question={question!r}, top_k={top_k})."
    )
