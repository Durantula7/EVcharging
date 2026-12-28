"""The window query agent binds approved scope to one of the four registered tools."""
from __future__ import annotations

import asyncio
import math
import time
from datetime import date, datetime, timedelta

from langchain_core.runnables import RunnableConfig

from app.agents.graph.planning import GOALS
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN
from app.agents.playbooks.realtime_risk import compute_next_windows
from app.schemas.common import SHANGHAI_TZ

ENGINES = {"realtime_stats": "realtime", "forecast_lookup": "forecast",
           "hive_query": "hive", "hbase_lookup": "hbase"}


def _history_sql(scope, window, days, details):
    # Aggregate in the warehouse. An actual zero is not a missing measurement.
    valid = "p.missing_power = 0 AND p.charge_load_kw IS NOT NULL"
    columns = ("p.grid_id, p.charge_load_kw, p.missing_power" if details else
               f"SUM(CASE WHEN {valid} THEN p.charge_load_kw END) AS charge_load_kw, "
               f"SUM(CASE WHEN {valid} THEN 1 ELSE 0 END) AS observed_count, "
               "COUNT(DISTINCT p.grid_id) AS grid_count, COUNT(*) AS record_count")
    sql = (f"SELECT p.`date`, p.slot, {columns} FROM dws_panel AS p "
           "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
           "WHERE p.`date` BETWEEN :start_date AND :end_date AND p.slot = :slot")
    params = dict(start_date=(date.fromisoformat(window["date"]) - timedelta(days=days)).isoformat(),
                  end_date=window["date"], slot=window["slot"])
    for key in ("district", "street", "grid_id"):
        if key in scope:
            sql += f" AND g.{key} = :{key}"
            params[key] = scope[key]
    if not details:
        sql += " GROUP BY p.`date`, p.slot"
    sql += " ORDER BY p.`date`" + (", p.grid_id" if details else "")
    return dict(sql=sql + " LIMIT 500", params=params, limit=500, engine="hive", method="template")


def prepare_read(state):
    task = state["query_task"]
    goal, args = task["goal"], task["inputs"]
    if GOALS[goal][0] != task["tool"] or task["tool"] not in ENGINES:
        raise ValueError("未获准的工具")
    scope = args["scope"]
    window = dict(args.get("window", {}))
    error = ""
    if goal == "latest":
        params = dict(query="completed", **scope, date=args.get("date"))
    elif goal in ("history", "details"):
        params = _history_sql(scope, window, args["days"], goal == "details")
        if params["params"]["start_date"] < VALID_DATE_MIN:
            error = f"历史同期需要 {params['params']['start_date']} 起的数据，超出历史覆盖范围。"
    elif goal == "forecast":
        valid, outside = compute_next_windows(window["date"], window["slot"], args["horizon"])
        dates = valid + outside
        day, slot = dates[0]
        window = dict(date=day, slot=slot, target_date=day, target_slots=[s for _, s in dates],
                      horizon=args["horizon"], origin_date=window["date"], origin_slot=window["slot"],
                      issued_before=window["window_end"])
        if day != VALID_DATE_MAX or outside or len({d for d, _ in valid}) > 1:
            error = f"目标时段 {outside[0][0] if outside else day} 第 {(outside or dates)[0][1]} 段超出本批次覆盖范围。"
        params = dict(query="published", **scope, date=day, from_slot=slot, horizon=args["horizon"],
                      issued_before=window["issued_before"])
    elif goal == "curve":
        window = {"date": args["date"]}
        params = dict(lookup_type="street_15min", **scope, date=args["date"], require_hbase=True)
    else:
        raise ValueError("未注册的查询目标")
    return dict(route="window", query_meta=dict(params=params, window=window, error=error))


async def execute_read(state, config: RunnableConfig):
    task, meta = state["query_task"], state["query_meta"]
    cfg = config["configurable"]
    if meta["error"]:
        return {"task_result": {"status": "out_of_range", "error": meta["error"]}}
    remaining = min(10, cfg["deadline"] - time.monotonic())
    if remaining <= 0:
        raise TimeoutError
    params = dict(meta["params"], mode=state["mode"])
    if task["tool"] == "hive_query":
        params["timeout_s"] = max(1, int(remaining))
    started = time.monotonic()
    try:
        async with asyncio.timeout(remaining):
            result = await cfg["tools"][task["tool"]].aexecute(params)
    except TimeoutError:
        result = dict(status="timeout", error=f"{task['summary']}超时。")
    except (ValueError, OSError, RuntimeError):
        result = dict(status="unavailable", error=f"{task['summary']}失败，请检查数据来源和参数。")
    engine = ENGINES[task["tool"]]
    ports = cfg.get("ports")
    if getattr(ports, "mode", "") == "mock" or engine in getattr(ports, "sources", ()):
        result["mode"] = "mock"
        if result.get("status") not in ("ok", "empty"):
            result["source"] = "mock." + engine
    return {"task_result": {**result, "elapsed_ms": round((time.monotonic() - started) * 1000, 2)}}


def _latest(row, inputs):
    if not row.get("completed"):
        raise ValueError("当前窗口尚未完成，无法固定同期与预测时段。")
    day, slot = str(row["date"])[:10], int(row["slot"])
    if not VALID_DATE_MIN <= day <= VALID_DATE_MAX or not 1 <= slot <= 96:
        raise ValueError("实时窗口超出业务时间范围。")
    if inputs.get("date") and day != inputs["date"]:
        raise ValueError("实时窗口与指定日期不符。")
    if inputs.get("slot") and slot != inputs["slot"]:
        raise ValueError("最新已完成窗口与指定时段不符，未执行后续查询。")
    expected = datetime.fromisoformat(day).replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=(slot - 1) * 15)
    end = expected + timedelta(minutes=15)
    if (datetime.fromisoformat(row["window_start"]) != expected or
            datetime.fromisoformat(row["window_end"]) != end):
        raise ValueError("实时窗口的起止时间与上海业务时段不一致。")
    if (row.get("unit") != "kW" or row.get("charge_load_kw") is None
            or not math.isfinite(row["charge_load_kw"]) or row["charge_load_kw"] < 0):
        raise ValueError("最新窗口缺少有效的 kW 实测值。")
    if not 0 < row["observed_count"] <= row["grid_count"]:
        raise ValueError("无法确认已观测的网格数量。")
    return dict(date=day, slot=slot, window_start=expected.isoformat(), window_end=end.isoformat(),
                timezone="Asia/Shanghai", completed=True, stale=bool(row.get("stale")))


def _check(task, rows, window, res, coverage):
    goal, inputs = task["goal"], task["inputs"]
    scope = inputs["scope"]
    if res.get("truncated") or len(rows) > 500:
        raise ValueError("数据被截断，不能用前 500 行推断总体。请缩小地区范围。")
    for row in rows:
        if any(row.get(k) != value for k, value in scope.items()
               if goal in ("latest", "forecast", "curve") or k in row):
            raise ValueError("数据返回的地区或网格与用户选择不一致。")
    if goal == "latest":
        if len(rows) != 1:
            raise ValueError("未取得唯一的最新已完成窗口。")
        window.update(_latest(rows[0], inputs))
        coverage.update({k: rows[0].get(k) for k in ("grid_count", "observed_count", "missing_count")})
    elif goal in ("history", "details"):
        end = date.fromisoformat(window["date"])
        days = {(end - timedelta(days=d)).isoformat() for d in range(inputs["days"] + 1)}
        if {str(r["date"]) for r in rows} != days or any(r["slot"] != window["slot"] for r in rows):
            raise ValueError("历史日期不全或时段错位，无法按指定天数比较。")
        if goal == "details":
            if len({(r["date"], r["grid_id"]) for r in rows}) != len(rows):
                raise ValueError("同一日期与网格出现重复观测。")
            if any(not r["grid_id"] or r.get("missing_power") not in (0, 1) for r in rows):
                raise ValueError("网格编号或缺测标记不完整。")
        else:
            if len(rows) != len(days) or any(r["record_count"] != r["grid_count"] for r in rows):
                raise ValueError("同期汇总包含重复记录。")
            if any(not 0 < r["observed_count"] <= r["grid_count"] or r.get("charge_load_kw") is None for r in rows):
                raise ValueError("存在整段缺测，不能以零代替缺测。")
            coverage.update(observed_by_day={r["date"]: r["observed_count"] for r in rows})
        coverage.update(start_date=min(days), end_date=max(days), days=len(days))
    elif goal == "forecast":
        if res.get("placeholder") or res.get("baseline_note") or res.get("mode") == "placeholder":
            raise ValueError("当前仅有替代基线，无法据此判定已发布的过载风险。")
        targets = set(window["target_slots"])
        if any(r.get("target_date") != window["date"] or r.get("target_slot") not in targets for r in rows):
            raise ValueError("预测时段与目标窗口错位。")
        if {r["target_slot"] for r in rows} != targets:
            raise ValueError("预测未覆盖全部目标时段。")
        if len({(r["grid_id"], r["target_slot"]) for r in rows}) != len(rows):
            raise ValueError("同一预测时段和网格存在重复记录。")
        batches = {(r.get("model_name"), r.get("issued_at"), r.get("batch_id")) for r in rows}
        if len(batches) != 1 or not all(next(iter(batches))):
            raise ValueError("预测缺少可核实的模型或批次，或混入多个发布批次。")
        model, issued, batch = next(iter(batches))
        if any(r.get("horizon") != window["target_slots"].index(r["target_slot"]) + 1 for r in rows):
            raise ValueError("发布步长与请求的预测范围不匹配。")
        end = datetime.fromisoformat(window["issued_before"])
        if not end - timedelta(minutes=15) <= datetime.fromisoformat(issued) <= end:
            raise ValueError("预测发布时间与滚动预测的起算窗口不一致。")
        coverage.update(model=model, issued_at=issued, batch_id=batch, grid_count=len({r["grid_id"] for r in rows}))
    elif goal == "curve":
        if len(rows) != 96 or {r["slot"] for r in rows} != set(range(1, 97)) or any(
                r["date"] != window["date"] for r in rows):
            raise ValueError("街道曲线存在缺段、重复或日期错位。")


def inspect_read(state):
    task, meta, res = state["query_task"], state["query_meta"], state["task_result"]
    rows, window = res.get("rows", []), dict(meta["window"])
    coverage = {"rows": len(rows)}
    status = res.get("status", "unavailable")
    error = res.get("error") or ""
    if status == "ok" and rows:
        try:
            _check(task, rows, window, res, coverage)
        except (TypeError, KeyError, ValueError, OverflowError) as exc:
            status = "insufficient"
            error = str(exc) if isinstance(exc, ValueError) and str(exc)[:1] >= "\u4e00" else "数据字段或时间格式不完整，无法核验。"
    elif status in ("empty", "ok"):
        status = "empty"
        error = {"forecast": "目标时段尚未发布预测，无法判断过载。",
                 "latest": "没有已完成的实时窗口，未推测时段。",
                 "history": "历史同期没有返回观测记录。", "details": "没有可复核的网格明细。"}.get(
                     task["goal"], "该范围没有返回记录。")
    elif status != "out_of_range":
        error = f"{task['summary']}超时。" if status == "timeout" else error or "数据源暂不可用。"
        status = "unavailable"
    params = meta["params"]
    engine = ENGINES[task["tool"]]
    source = res.get("source") or "未执行"
    trace = dict(step=task["step"], task_id=task["task_id"], role="query", attempt=task["attempt"],
                 tool=task["tool"], engine=engine if source != "未执行" else None,
                 source=source, sql=res.get("sql") or params.get("sql"), params=params.get("params", params),
                 strategy="template" if "sql" in params else "lookup", row_count=len(rows),
                 elapsed_ms=res.get("elapsed_ms", 0), summary=error or f"{task['summary']}，取得 {len(rows)} 行",
                 status="skipped" if meta["error"] else status if status in ("ok", "empty") else "failed")
    record = dict(task_id=task["task_id"], evidence_id=f"{state['turn_id']}.{task['task_id']}",
                  expected_source=engine, actual_source=source, mode=res.get("mode", "real"),
                  scope=task["inputs"]["scope"], window=window, coverage=coverage, unit="kW",
                  rows_ref=f"snapshot.window_evidence.{task['goal']}.rows", error=error, trace=trace,
                  status=status, rows=rows if status == "ok" else [], data_time=res.get("data_time"))
    return {"task_result": record}
