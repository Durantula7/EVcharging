"""Built-in deterministic analysis operators for evidence-only calculations."""
from __future__ import annotations

from app.agents.analysis.operators.curve_diagnostics import CurveDiagnosticsOperator
from app.agents.analysis.operators.fault_missing import FaultMissingOperator
from app.agents.analysis.operators.forecast_risk import ForecastRiskOperator
from app.agents.analysis.operators.multi_compare import MultiCompareOperator
from app.agents.analysis.operators.period_compare import PeriodCompareOperator
from app.agents.analysis.operators.supply_gap import SupplyGapOperator
from app.agents.analysis.registry import OPERATOR_REGISTRY, register_operator

BUILTIN_OPERATORS = (
    PeriodCompareOperator(),
    ForecastRiskOperator(),
    FaultMissingOperator(),
    SupplyGapOperator(),
    MultiCompareOperator(),
    CurveDiagnosticsOperator(),
)


def register_builtin_operators() -> None:
    """Idempotently register the built-in operators."""
    for operator in BUILTIN_OPERATORS:
        if operator.op_id not in OPERATOR_REGISTRY:
            register_operator(operator)


register_builtin_operators()

__all__ = [
    "BUILTIN_OPERATORS",
    "CurveDiagnosticsOperator",
    "FaultMissingOperator",
    "ForecastRiskOperator",
    "MultiCompareOperator",
    "PeriodCompareOperator",
    "SupplyGapOperator",
    "register_builtin_operators",
]
