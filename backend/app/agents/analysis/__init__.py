"""Deterministic calculations never receive database ports, tools, credentials, or SQL."""
from __future__ import annotations

from app.agents.analysis.registry import (
    OPERATOR_REGISTRY,
    AnalysisOperator,
    BaseAnalysisOperator,
    get_operator,
    list_operators,
    register_operator,
)
from app.agents.analysis.operators import (
    BUILTIN_OPERATORS,
    CurveDiagnosticsOperator,
    FaultMissingOperator,
    ForecastRiskOperator,
    MultiCompareOperator,
    PeriodCompareOperator,
    SupplyGapOperator,
    register_builtin_operators,
)

register_builtin_operators()

__all__ = [
    "AnalysisOperator",
    "BUILTIN_OPERATORS",
    "CurveDiagnosticsOperator",
    "BaseAnalysisOperator",
    "FaultMissingOperator",
    "ForecastRiskOperator",
    "MultiCompareOperator",
    "OPERATOR_REGISTRY",
    "PeriodCompareOperator",
    "SupplyGapOperator",
    "get_operator",
    "list_operators",
    "register_builtin_operators",
    "register_operator",
]
