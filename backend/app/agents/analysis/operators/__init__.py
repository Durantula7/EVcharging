"""Built-in deterministic analysis operators for the isolated Analysis Sub-Agent."""
from __future__ import annotations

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
)


def register_builtin_operators() -> None:
    """Idempotently register all 5 built-in operators into `OPERATOR_REGISTRY`."""
    for operator in BUILTIN_OPERATORS:
        if operator.op_id not in OPERATOR_REGISTRY:
            register_operator(operator)


register_builtin_operators()

__all__ = [
    "BUILTIN_OPERATORS",
    "FaultMissingOperator",
    "ForecastRiskOperator",
    "MultiCompareOperator",
    "PeriodCompareOperator",
    "SupplyGapOperator",
    "register_builtin_operators",
]
