"""Closed business actions. Only the host can resolve references or grant reads."""
from typing import Literal

from pydantic import Field

from app.agents.runtime.execution import DataRequest


class LoadComparison(DataRequest):
    metric: Literal["charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"] = "charge_load_kw"
    window_mode: Literal["auto", "latest", "fixed"] = "auto"
    baseline_days: int = Field(5, ge=1, le=6)
    sample_policy: Literal["daily", "common", "common_if_different", "current"] = Field(
        "current", description="只读实时窗口用 current，明确要求同比或同期才用 daily、common 或 common_if_different。"
    )
    check_coverage: bool = False


class ForecastRisk(DataRequest):
    method: Literal["risk", "series", "overview", "rules"] = "risk"
    experiment: Literal["rolling", "blind"] = "rolling"
    slot_role: Literal["target", "origin"] = "target"
    horizon: int = Field(1, ge=1, le=4)
    risk_type: Literal["both", "overload", "queue"] = "both"


class FaultWindow(DataRequest):
    baseline_days: int = Field(5, ge=1, le=6)
    baseline_start: str | None = Field(None, min_length=10, max_length=10)
    baseline_end: str | None = Field(None, min_length=10, max_length=10)


class SupplyGap(DataRequest):
    method: Literal["gap", "idle", "energy"] = "gap"
    top_n: int = Field(10, ge=1, le=20)


class CurveAnalysis(DataRequest):
    method: Literal["overview", "changes", "same_slot", "auto"] = "auto"
    checks: list[Literal["extrema", "changes", "same_slot"]] | None = Field(None, max_length=3)
    baseline_dates: list[str] | None = Field(None, max_length=6)


MODELS = {
    "compare_realtime_load": LoadComparison,
    "analyze_forecast_risk": ForecastRisk,
    "diagnose_fault_window": FaultWindow,
    "analyze_supply_gap": SupplyGap,
    "analyze_curve": CurveAnalysis,
}
BUSINESS_SCHEMAS = {name: model.model_json_schema() for name, model in MODELS.items()}

BUSINESS_GUIDE = """compare_realtime_load 实时单查用 sample_policy=current，前 N 天同期比较用 daily、baseline_days=N。指定时点用 window_mode=fixed、scope.slot（1 到 96），最新完整窗用 latest。
固定共同网格复算用 common，复用同一窗口的汇总用 references 的 use=window。未指定口径时先报每日有效网格结果，覆盖不同时可提示复算。
analyze_forecast_risk 预测值和曲线用 method=series，全市评估用 overview，规则用 rules。整日盲测 experiment=blind，滚动 rolling。
风险用 method=risk，scope.slot 默认是目标时段，指定从该窗起报用 slot_role=origin。未给目标时从最新完整窗口或 window 引用起报，预测未来 horizon 段。
diagnose_fault_window 用于负荷异常归因，scope 保留原地区（全市/区/街道/网格）、date 和 slot_window，默认 69 到 80 段；有地区条件时仅统计该范围内的面板网格与全量网格。
仅在用户明确指定其他基准时传 baseline_days 或一对 baseline_start 和 baseline_end。
analyze_supply_gap 返回候选网格。method 用 gap 查缺口、idle 查有桩闲置、energy 按电量初筛扩容网格，top_n 为 1 至 20。
analyze_curve 仅读取 use 为 curve 的已授权结果，不查库。缺少曲线请先用 query_data 取得。
method 可选 overview、changes、same_slot、auto，比较日放在 baseline_dates 列表中。"""
