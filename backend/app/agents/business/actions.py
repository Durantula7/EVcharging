"""Five bounded actions on the common authorized reader and deterministic operators."""
from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta

from pydantic import ValidationError

from app.agents.analysis.compute import compute_finding
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.query.conditions import OutsideCoverage, delegated_source
from app.agents.runtime.execution import new_id

from .contracts import MODELS, CurveAnalysis, FaultWindow, ForecastRisk, LoadComparison, SupplyGap
from .reader import Reader, Record

_OPERATORS = {
    "compare_realtime_load": "period_compare",
    "analyze_forecast_risk": "forecast_risk",
    "diagnose_fault_window": "fault_missing",
    "analyze_supply_gap": "supply_gap",
    "analyze_curve": "curve_diagnostics",
}


def _result(cfg: Record, op: str, evidence: Record, *, error: str = "", status: str = "insufficient",
            **params) -> Record:
    """Snapshot dependencies here. Later enrichment must not alter an earlier result."""
    evidence = dict(evidence)
    failed = next((ev for ev in evidence.values() if ev.get("status") != "ok"), None)
    if failed or error:
        failed = failed or {}
        finding = {
            "operator_id": op, "error": error or failed.get("error") or "当前条件下没有可用的业务数据。",
            "status": failed.get("status", status), "rows": [], "facts": {}, "certified": False,
            "evidence_ids": [ev["evidence_id"] for ev in evidence.values()],
        }
        # An empty read can answer a shortlist request, but cannot prove a comparison or risk.
        if finding["status"] == "empty" and op in {"period_compare", "forecast_risk", "fault_missing"}:
            finding["status"] = "insufficient"
            finding["error"] = error or {
                "period_compare": "缺少完整的同窗记录，无法核实同期变化。",
                "forecast_risk": "未取得同窗实测或已发布预测，无法判断风险。",
                "fault_missing": "缺少所需的窗口记录，无法完成诊断。",
            }[op]
    else:
        finding = compute_finding(op, evidence, params)
    title = {
        "multi_compare": "当前完整窗口实测",
        "period_compare": "固定共同网格同期比较" if params.get("common_only") else "每日有效网格同期比较",
        "forecast_risk": "已发布预测风险",
        "fault_missing": "故障窗口与缺测诊断",
        "supply_gap": {"gap": "供需缺口", "idle": "有桩闲置候选", "energy": "按电量初筛候选"}.get(
            params.get("method"), "供需评估"),
        "curve_diagnostics": "历史充电负荷曲线诊断",
    }[op]
    uid = cfg.get("next_id", new_id)()
    task = {
        "role": "analysis", "task_id": uid, "result_id": uid, "operator_id": op,
        "title": title, "params": params,
    }
    return {"task": task, "finding": finding, "evidence": evidence}


async def _compare(req: LoadComparison, reader: Reader) -> list[Record]:
    evidence = {}
    cfg = reader.cfg
    scope, metric, policy = req.scope, req.metric, req.sample_policy
    if "sample_policy" not in req.model_fields_set and ("baseline_days" in req.model_fields_set or req.check_coverage):
        policy = "daily"
    if scope.slot_window or scope.date_range:
        raise ValueError("同期比较以单一时段为准，跨段请先查询曲线。")
    if req.window_mode == "fixed" and not scope.slot and not reader.refs:
        raise ValueError("固定窗口需要指定历史时段或复用已有同窗结果。")
    if policy == "current":
        try:
            latest = await reader.anchor(metric)
        except ValueError as exc:
            # Preserve realtime window title and rt_grid_15min provenance when requested slot != latest window
            err_ev = {
                "kind": "latest", "evidence_id": f"{cfg['turn_id']}.{reader.next_id()}",
                "task_id": reader.next_id(), "status": "out_of_range", "error": str(exc),
                "expected_source": "realtime", "actual_source": "cpw_app.rt_grid_15min",
                "engine": "realtime", "scope": reader.scope, "window": {}, "rows": [],
            }
            return [_result(cfg, "multi_compare", {"latest": err_ev}, error=str(exc), status="out_of_range", mode="current", metric=metric)]
        return [_result(cfg, "multi_compare", {"latest": latest}, mode="current", metric=metric)]
    fresh = req.window_mode == "latest"
    previous = None if fresh else reader.reference("history", date=scope.date, slot=scope.slot)
    if previous and "baseline_days" not in req.model_fields_set:
        days = len(previous["rows"]) - 1
    else:
        days = req.baseline_days
    if not 1 <= days <= 6:
        raise ValueError("需要 1 至 6 天的历史汇总。")
    args = {"days": days, "metric": metric}
    op = "period_compare"
    if previous and req.window_mode != "latest":
        window = previous["window"]
        if latest := reader.reference("latest", date=window.get("date"), slot=window.get("slot")):
            evidence["latest"] = latest
    elif scope.slot and not fresh and (req.window_mode == "fixed" or not reader.refs):
        window = {"date": scope.date or VALID_DATE_MAX, "slot": scope.slot}
    else:
        latest = evidence["latest"] = await reader.anchor(metric)
        window = latest.get("window") or {}
        if latest.get("status") != "ok":
            return [_result(cfg, op, evidence, **args)]
    if window.get("stale") or not window.get("date") or not window.get("slot"):
        return [_result(cfg, op, evidence, error="缺少有效、未过期的同一业务窗口。", **args)]
    if any(ev.get("metric") != metric for ev in (previous, evidence.get("latest")) if ev):
        raise ValueError("引用的指标与本次同期比较不一致。")
    if not previous or len(previous["rows"]) != days + 1:
        previous = await reader.read("history", window=window, **args)
    evidence["history"] = previous
    daily = _result(cfg, op, evidence, **args, common_only=False)
    if policy == "daily" or daily["finding"]["status"] != "ok":
        return [daily]

    def missing(text: str, **extra) -> list[Record]:
        return [daily, _result(cfg, op, {**evidence, **extra}, error=text, common_only=True, **args)]

    anchor = {"date": window["date"], "slot": window["slot"]}
    details = None if fresh else reader.reference("details", **anchor)
    if details and (details.get("metric") != metric
                    or len({row["date"] for row in details["rows"]}) != days + 1):
        details = None
    if policy == "common_if_different":
        same = daily["finding"]["facts"]["same_keys"]
        if same is None and req.check_coverage and not details:
            try:
                proof = (None if fresh else reader.reference("coverage", **anchor)) or await reader.coverage_proof(previous, days)
            except (PermissionError, RuntimeError, ValueError, TimeoutError):
                return missing("无法核实有效网格集合，未读取网格明细。")
            verified = _result(cfg, op, {**evidence, "coverage": proof}, **args, common_only=False)
            if verified["finding"]["status"] != "ok":
                return [daily, verified]
            evidence["coverage"] = proof
            daily = verified
            same = daily["finding"]["facts"]["same_keys"]
        if same is True:
            return [daily]
        if same is None and not details:
            return missing("仅凭各日有效网格数量相同，无法证明集合一致。需授权核验覆盖。")
    counts = [row.get("grid_count") for row in previous["rows"]]
    if any(type(n) is not int or n <= 0 for n in counts):
        return missing("缺少各日网格总数，无法证明明细完整。")
    if sum(counts) > 500:
        return missing("固定样本需要的明细超过 500 行，请缩小地区或基准期。")
    if not details:
        try:
            details = await reader.read("details", window=window, **args)
        except ValueError as exc:
            return missing(str(exc))
    evidence["details"] = details
    if details.get("status") == "ok" and len(details["rows"]) != sum(counts):
        return missing("网格明细不完整，无法按固定样本复算。")
    common = _result(cfg, op, evidence, **args, common_only=True)
    if common["finding"]["status"] != "ok" or policy == "common_if_different":
        return [daily, common]
    return [common]


async def _risk(req: ForecastRisk, reader: Reader) -> list[Record]:
    if req.scope.date_range or req.scope.slot_window:
        raise ValueError("请给出单一起报窗口和未来 1 至 4 段的跨度。")
    if req.scope.date and req.scope.date != VALID_DATE_MAX:
        raise OutsideCoverage(f"当前预测批次仅覆盖 {VALID_DATE_MAX}。")
    if req.method != "risk":
        if reader.refs or req.horizon != 1 or req.risk_type != "both" or req.slot_role == "origin":
            raise ValueError("静态预测查询不接受起报引用、未来跨度或风险筛选。")
        if req.method != "series" and (reader.scope or req.scope.slot):
            raise ValueError("评估指标与规则当前只提供全市数据。")
        if req.scope.grid_id and len(reader.scope) > 1:
            raise ValueError("网格预测不能同时指定未经核实的区或街道。")
        ev = await reader.read(
            "forecast", query=req.method, date=req.scope.date, slot=req.scope.slot,
            experiment=req.experiment,
        )
        goal = ev["kind"] = "forecast_" + req.method
        if ev.get("status") == "ok" and (ev.get("mode") == "placeholder" or "历史同段均值基线" in ev.get("actual_source", "")):
            ev.update(status="insufficient", error="当前仅有替代基线，无法核实指定的预测结果。", rows=[])
        exp_label = "整日盲测" if req.experiment == "blind" else "滚动预测"
        title = {
            "series": f"{exp_label}与实测负荷对比",
            "overview": f"全市{exp_label}评估指标",
            "rules": "预测告警规则",
        }
        task = dict(role="query", task_id=ev.get("task_id") or reader.next_id(), title=title[req.method], goal=goal)
        return [dict(task=task, finding=None, evidence={goal: ev})]
    op = "forecast_risk"
    params = {"horizon": req.horizon, "risk_type": req.risk_type, "experiment": req.experiment}
    if req.scope.slot and req.slot_role == "target":
        if reader.refs:
            raise ValueError("请在指定目标时段与引用起报窗口之间选择一种。")
        if req.scope.slot + req.horizon - 1 > 96:
            raise OutsideCoverage("目标时段与未来跨度超过本批次预测覆盖范围。")
        forecast = await reader.read(
            "forecast", query="published", date=req.scope.date or VALID_DATE_MAX,
            from_slot=req.scope.slot, horizon=req.horizon, experiment=req.experiment,
        )
        return [_result(reader.cfg, op, {"forecast": forecast}, **params)]
    if req.experiment == "blind":
        raise ValueError("整日盲测风险需要指定目标时段，无法从实时窗口起报。")
    if req.scope.slot and req.scope.slot + req.horizon > 96:
        raise OutsideCoverage("起报时段与未来跨度超过本批次预测覆盖范围。")
    ev = {"latest": await reader.anchor("charge_load_kw")}
    cfg, latest = reader.cfg, ev["latest"]
    if latest["status"] != "ok":
        return [_result(cfg, op, ev, **params)]
    window = latest["window"]
    count = (latest.get("coverage") or {}).get("grid_count")
    if window.get("stale") or not window.get("completed") or not window.get("window_end"):
        return [_result(cfg, op, ev, error="起报窗口未完成、已过期或缺少完成时间。", **params)]
    if type(count) is not int or count <= 0 or count * req.horizon > 500:
        return [_result(cfg, op, ev, error="预测覆盖无法核实或超过 500 行，请缩小范围或预测跨度。", **params)]
    forecast = reader.reference("forecast", origin_date=window["date"], origin_slot=window["slot"],
                                horizon=req.horizon)
    ev["forecast"] = forecast or await reader.read("forecast", window=window, query="published",
                                                   horizon=req.horizon, experiment=req.experiment)
    return [_result(cfg, op, ev, **params)]


async def _fault(req: FaultWindow, reader: Reader) -> list[Record]:
    scope = req.scope
    if reader.scope or scope.date_range or scope.slot or reader.refs:
        raise ValueError("故障窗口仅支持全市指定日期与时段范围，局部异常请查询对应负荷曲线。")
    target = date.fromisoformat(scope.date or VALID_DATE_MAX)
    if req.baseline_start or req.baseline_end:
        if not req.baseline_start or not req.baseline_end or "baseline_days" in req.model_fields_set:
            raise ValueError("请给出完整的基准期起止日期或比较天数。")
        start, end = date.fromisoformat(req.baseline_start), date.fromisoformat(req.baseline_end)
    else:
        avail_days = (target - date.fromisoformat(VALID_DATE_MIN)).days
        eff_days = (
            req.baseline_days
            if "baseline_days" in req.model_fields_set
            else min(req.baseline_days, max(1, avail_days))
        )
        start, end = target - timedelta(days=eff_days), target - timedelta(days=1)
    if not date.fromisoformat(VALID_DATE_MIN) <= start <= end < target <= date.fromisoformat(VALID_DATE_MAX):
        raise OutsideCoverage("基准期须早于目标日，且完整落在历史覆盖范围内。")
    bounds = scope.slot_window or [69, 80]
    query = dict(date=target.isoformat(), baseline_start=start.isoformat(), baseline_end=end.isoformat(),
                 slot_window=bounds)
    names = {"actual": "目标日实测", "baseline": "同期基准", "slots": "分时缺测", "districts": "分区缺测"}
    values = await asyncio.gather(*(reader.read("fault_" + name, **query) for name in names))
    receipts = dict(zip(names, values))
    valid = {k: v for k, v in receipts.items() if v["status"] == "ok"}
    failed = {k: v for k, v in receipts.items() if k not in valid}
    params = dict(fault_slot_from=bounds[0], fault_slot_to=bounds[1])
    results = []
    if valid:
        results.append(_result(reader.cfg, "fault_missing", valid, **params))
    if failed:
        labels = "、".join(names[k] for k in failed)
        reason = "超时" if any(e.get("status") == "timeout" for e in failed.values()) else "不可用"
        results.append(_result(reader.cfg, "fault_missing", failed, error=f"{labels}{reason}，未据此推断。", **params))
    return results


async def _supply(req: SupplyGap, reader: Reader) -> list[Record]:
    scope = req.scope
    if scope.grid_id or scope.date_range or scope.slot or scope.slot_window or reader.refs:
        raise ValueError("候选排名仅支持指定日期、区和街镇，请核实查询范围。")
    goal = {"gap": "gap_top", "idle": "gap_idle", "energy": "gap_energy"}[req.method]
    ev = await reader.read(goal, date=scope.date or VALID_DATE_MAX, top_n=req.top_n)
    return [_result(reader.cfg, "supply_gap", {req.method: ev}, method=req.method,
                    top_n=req.top_n, idle_top_n=req.top_n)]


async def _curve(req: CurveAnalysis, reader: Reader) -> list[Record]:
    if req.scope.date_range:
        raise ValueError("请指定目标日期和基准日期，或使用所引用曲线的日期。")
    params = req.scope.model_dump(include={"date", "slot", "slot_window"}, exclude_none=True)
    params.update(req.model_dump(include={"method", "checks", "baseline_dates"}, exclude_none=True))
    evidence = {f"curve_{i}": ev for i, ev in enumerate(reader.refs)}
    return [_result(reader.cfg, "curve_diagnostics", evidence, **params)]


_ACTIONS = {
    "compare_realtime_load": _compare, "analyze_forecast_risk": _risk,
    "diagnose_fault_window": _fault, "analyze_supply_gap": _supply, "analyze_curve": _curve,
}


async def run_business(name: str, args: Record, cfg: Record) -> list[Record]:
    """Arguments have already passed the host's reference lookup and access checks."""
    if name not in MODELS:
        raise ValueError("未登记的业务工具。")
    trusted = {"original_question", "context", "resolved_refs"}
    try:
        inputs = {k: v for k, v in args.items() if k not in trusted}
        if name == "compare_realtime_load" and "sample_policy" not in inputs:
            # Older tool calls omitted the comparison policy. Only an explicit comparison
            # in the host-provided question authorizes the extra historical read.
            question = str(args.get("original_question") or "")
            if re.search(r"同期|前\s*[1-6一二两三四五六]\s*天", question):
                inputs["sample_policy"] = "daily"
        request = MODELS[name].model_validate(inputs)
        original = str(args.get("original_question") or request.objective)
        request.source = delegated_source(original, request.source, cfg.get("bound_source"))
        use = {"analyze_curve": "curve", "compare_realtime_load": "window", "analyze_forecast_risk": "window"}
        if any(ref.use != use.get(name) for ref in request.references):
            raise ValueError("引用用途与所选业务动作不匹配，请指定业务窗口或原始曲线。")
        reader = Reader(request, args.get("resolved_refs") or [], cfg)
        return await _ACTIONS[name](request, reader)
    except ValidationError:
        error = "业务参数不完整、越界或存在冲突，请核实请求范围与方法。"
    except OutsideCoverage as exc:
        return [_result(cfg, _OPERATORS[name], {}, error=str(exc), status="out_of_range")]
    except ValueError as exc:
        error = str(exc)
    return [_result(cfg, _OPERATORS[name], {}, error=error)]
