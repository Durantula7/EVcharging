"""Extensible operator protocol and registry for the isolated Analysis Sub-Agent.

Physical isolation contract: this module and all registered operators MUST ONLY
operate on sanitized in-memory evidence dicts and parameters. They MUST NEVER
import database ports, tool registries, SQL builders/executors, or credentials.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class AnalysisOperator(Protocol):
    """Protocol implemented by every deterministic analysis operator."""

    op_id: str
    title: str

    def check_requirements(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return a structured `need_data` request if required detail evidence is missing, else None."""
        ...

    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Run deterministic computation over sanitized evidence and return finding payload."""
        ...

    def verify(
        self,
        finding: dict[str, Any],
        evidence_map: dict[str, Any],
    ) -> bool:
        """Independently recompute and verify a finding against raw/sanitized evidence."""
        ...


class BaseAnalysisOperator(ABC):
    """Abstract base class convenience wrapper satisfying `AnalysisOperator`."""

    op_id: str = ""
    title: str = ""
    description: str = ""

    def check_requirements(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        return None

    @abstractmethod
    def compute(
        self,
        evidence_map: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def verify(
        self,
        finding: dict[str, Any],
        evidence_map: dict[str, Any],
    ) -> bool:
        raise NotImplementedError


OPERATOR_REGISTRY: dict[str, AnalysisOperator] = {}


def register_operator(
    operator: AnalysisOperator,
    *,
    overwrite: bool = False,
) -> AnalysisOperator:
    """Register an `AnalysisOperator` instance into `OPERATOR_REGISTRY`."""
    if not isinstance(operator, AnalysisOperator):
        raise TypeError("operator must satisfy the AnalysisOperator protocol")
    op_id = str(getattr(operator, "op_id", "") or "").strip()
    if not op_id:
        raise ValueError("operator.op_id must be a non-empty string")
    if op_id in OPERATOR_REGISTRY and not overwrite:
        if OPERATOR_REGISTRY[op_id] is operator:
            return operator
        raise ValueError(f"Duplicate operator registration for op_id={op_id!r}")
    OPERATOR_REGISTRY[op_id] = operator
    return operator


def get_operator(op_id: str) -> AnalysisOperator | None:
    """Look up a registered operator by `op_id`."""
    return OPERATOR_REGISTRY.get(str(op_id or "").strip())


def list_operators() -> list[dict[str, str]]:
    """Return metadata dicts for all registered analysis operators."""
    return [
        {
            "op_id": op.op_id,
            "title": op.title,
            "description": str(getattr(op, "description", "") or ""),
        }
        for op in OPERATOR_REGISTRY.values()
    ]


__all__ = [
    "AnalysisOperator",
    "BaseAnalysisOperator",
    "OPERATOR_REGISTRY",
    "get_operator",
    "list_operators",
    "register_operator",
]
