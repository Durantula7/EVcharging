"""Closed business actions. Only the host can resolve references or grant reads."""
from typing import Literal

from pydantic import Field

from app.agents.runtime.execution import DataRequest


class LoadComparison(DataRequest):
    metric: Literal["charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"] = "charge_load_kw"
    window_mode: Literal["auto", "latest", "fixed"] = "auto"
    baseline_days: int = Field(5, ge=1, le=6)
    sample_policy: Literal["daily", "common", "common_if_different", "current"] = "daily"
    check_coverage: bool = False


class ForecastRisk(DataRequest):
    method: Literal["risk", "series", "overview", "rules"] = "risk"
    experiment: Literal["rolling", "blind"] = "rolling"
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

BUSINESS_GUIDE = """专用业务工具同样需要 objective，可给 scope、source、references、requirements。
scope 含 district、street、grid_id、date、slot 或 slot_window 两端时段号。全市留空，每日 96 段，18:00 是第 73 段。
compare_realtime_load 查询最新完整窗口或给出 date 和 slot 的历史同期。metric 默认 charge_load_kw。
若用户要求最新窗口且指定了时段，传 window_mode=latest 核实时段，固定历史时段用 fixed。
baseline_days 默认前 5 天，可取 1 至 6。sample_policy 可选 current 仅当前，daily 仅汇总，
common 固定共同网格，common_if_different 先汇总，仅在证明覆盖不同后补查复算。
仅用户授权检查键集合时启用 check_coverage。复用原窗及已有汇总请引用原结果，use 为 window。
analyze_forecast_risk 以最新完整窗口或引用的 window 起报，horizon 为未来 1 至 4 段，默认 1。
risk_type 可选 both、overload、queue。预测和同期请求共享同一窗口。
仅查询预测与实测的历史对比用 method=series，可指定网格、区、街道、日期或时段；问整日盲测/前一日盲测/日前预测时传 experiment=blind，滚动预测默认 experiment=rolling。
全市 WAPE、MAE、RMSE 预测评估用 overview（可传 experiment=blind 或 rolling），预警阈值及启用状态用 rules。这三种方法不读实时。
diagnose_fault_window 仅支持全市，scope 给 date 和 slot_window，默认 69 到 80 段。
基准选 baseline_days 或明确给 baseline_start 和 baseline_end。
analyze_supply_gap 接受日期、区和街镇。method 用 gap 查缺口、idle 查有桩闲置、energy 按电量初筛，top_n 为 1 至 20。
analyze_curve 仅读取 use 为 curve 的已授权结果，不查库。缺少曲线请先用 query_data 取得。
method 可选 overview、changes、same_slot、auto，比较日放在 baseline_dates 列表中。"""
