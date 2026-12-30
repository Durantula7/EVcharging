"""Offline control for the same 30 questions as panel.py (no provider or shared database).
Run with the project interpreter, -B, and optionally --write to regenerate gold.json.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from copy import deepcopy
from math import isclose
import json
import os
from pathlib import Path
import sys
from statistics import mean

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
os.environ.update(LLM_ENABLED="false", CHAT_HISTORY_DB_PATH=":memory:")
from panel import CASES, PARENT, prefix
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.schemas.chat import ChatTurnRequest

DAY = "2026-09-07"
WEEK = {"date_range": ["2026-09-01", DAY]}
TODAY = {"date": DAY}
YP = {"district": "杨浦区"}
ST = {**YP, "street": "长海路街道"}
TIME = {**TODAY, "slot": 73}
LOAD, ENERGY, FLOW, CHARGING = "charge_load_kw", "energy_kwh", "veh_count", "charging_veh_count"
# Only #30 uses the preexisting open-query fixture (test_data_query_agent.py:171-181).
YEAR_SQL = ("SELECT build_year, SUM(rated_power_kw) AS capacity_kw FROM dim_pile_info "
            "WHERE build_year > 0 GROUP BY build_year ORDER BY capacity_kw DESC LIMIT 1")


def inputs(n, q, parent):
    """Pre-register choices before seeing query results. No SQL shortcuts for standard metrics."""
    def business(name, **kw):
        return {"tool": name, "arguments": {"objective": q, **kw}}, None

    def metric(key, **kw):
        return {"tool": "query_standard_metric", "arguments": {"metric": key, **kw}}

    def rank(key, dims, count=1, order="DESC"):
        return metric(key, intent="ranking", group_by=dims, top_n=count, direction=order)

    def query(scope, *calls, source=None, goals=()):
        args = {"objective": q, "scope": scope}
        if source:
            args["source"] = source
        if goals:
            args["requirements"] = []
            for j, (call, goal) in enumerate(zip(calls, goals, strict=True), 1):
                args["requirements"].append({"id": f"g{j}", "text": goal})
                spec = call["arguments"]
                kind = "ranking" if spec.get("intent") == "ranking" else "metric"
                call["checks"] = [{"id": f"g{j}", "kind": kind, "field": spec["metric"]}]
        plan = calls[0] if len(calls) == 1 else {"calls": list(calls)}
        return {"tool": "query_data", "arguments": args}, plan

    if n in (1, 2):
        dims = ["date", "slot"] if n == 1 else ["slot"]
        return query(WEEK if n == 1 else TODAY, metric(FLOW, intent="aggregate"), rank(FLOW, dims),
                     rank(FLOW, dims, order="ASC"), goals=["全市车流量合计", "车流量最高时段", "车流量最低时段"])
    if n in (3, 4, 5):
        return query(WEEK, metric({3: "pile_count", 4: "capacity_kw", 5: "avg_charge_load_kw"}[n],
                                  intent="aggregate"))
    if n == 6:
        return query({**TODAY, **YP}, metric("peak_load_kw", intent="aggregate"))
    if n in (7, 8, 9):
        key, threshold = {7: (FLOW, 1000), 8: (ENERGY, 5000), 9: ("load_ratio", .01)}[n]
        scope = TODAY if n == 7 else WEEK
        return query({**scope, **YP}, metric(key, intent="filter", count_of="grid_id", op=">", threshold=threshold))
    if n == 10:
        return query({**TIME, **YP}, metric(LOAD))
    if n == 11:
        return query(TIME, metric(FLOW), metric(CHARGING), goals=["车流量", "充电车辆数"])
    if n in (12, 13):
        scope = TODAY if n == 12 else {**TODAY, "district": "浦东新区"}
        return query(scope, rank(ENERGY, ["district", "street"], count=3))
    if n in (14, 15, 16, 17):
        return business("compare_realtime_load", scope={**TIME, **ST} if n < 16 else ST,
                        window_mode="fixed" if n < 16 else "latest",
                        metric=ENERGY if n == 14 else LOAD, baseline_days=3 if n == 14 else 5,
                        sample_policy="common_if_different" if n == 17 else "daily", check_coverage=n == 17)
    if n == 18:
        return query(TODAY, metric(ENERGY), source={"exclude": ["hive"]})
    if n == 19:
        return query(TODAY, metric(FLOW), source={"required": "hive"})
    if n == 20:
        lookup = {"tool": "lookup_hbase", "arguments": {"lookup_type": "street_15min", "metric": LOAD}}
        return query({**TODAY, **ST}, lookup, source={"required": "hbase"})
    if n == 21:
        return business("analyze_curve", method="auto", references=[{"result_id": parent, "use": "curve"}])
    if n == 22:
        return business("diagnose_fault_window", scope={**TODAY, "slot_window": [69, 80]}, baseline_days=5)
    if n == 23:
        return business("compare_realtime_load", scope=TIME, window_mode="fixed", metric=FLOW, sample_policy="current")
    if n in (24, 25, 26, 27):
        return business("analyze_forecast_risk", scope=ST if n == 27 else {**TIME, **ST},
                        method="series" if n < 26 else "risk", experiment="blind" if n in (24, 26) else "rolling",
                        risk_type="overload" if n == 27 else "both", horizon=1)
    if n == 28:
        return business("analyze_supply_gap", scope=TODAY, method="gap", top_n=3)
    if n == 29:
        return query({}, metric(LOAD, **TIME, **YP), metric(ENERGY, date="2026-09-06"),
                     goals=["9月7日18时杨浦区负荷", "9月6日全市充电量"])
    if n == 30:
        return query({}, {"tool": "submit_read_query", "arguments": {
            "metric": "capacity_kw", "group_by": ["build_year"], "top_n": 1, "direction": "DESC"}})
    raise ValueError(n)


async def ask(n, ports, previous, control=None):
    q, rubric = CASES[n - 1]
    parent = previous[PARENT[n]].primary_result_id if n in PARENT else None
    call, plan = inputs(n, q, parent)
    if control == "rank_slot":
        plan["arguments"] = dict(metric=LOAD, intent="ranking", group_by=["slot"], top_n=1, direction="DESC")
    elif control == "implicit_source":
        call["arguments"].pop("source")
    elif control == "auto_window":
        call["arguments"]["window_mode"] = "auto"
    stages, drafts = [], []

    async def decide(system, payload, purpose):
        stages.append(purpose)
        if purpose == "data_plan":
            assert plan
            return deepcopy(plan)
        if n == 30 and purpose == "sql":
            return {"sql": YEAR_SQL}
        assert purpose == "main", purpose
        seen = payload["observations"]
        if not seen:
            return {"action": "call", "calls": [deepcopy(call)]}
        ok = [c for c in seen if c["status"] in ("ok", "partial")]
        text = "\n".join(c["answer"] for c in (ok or seen))
        if n == 28 and ok:
            text += "候选排名只适合作为初筛依据，需结合站址、变压器余量及现场核实。"
        drafts.append(text)
        return {"action": "answer", "answer": text, "refs": [c["result_id"] for c in ok]}

    ports.calls.clear()
    a = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(),
                          settings=AgentSettings(_env_file=None, llm_enabled=False))
    sid = f"gold-{(prefix(n) or [n])[0]}"
    if control:
        sid += "-" + control
    d = (await a.handle_turn(ChatTurnRequest(contract_version=2, session_id=sid, message=q))).data
    previous[n] = d
    reads = [{k: v for k, v in r.items() if k != "at"} for r in ports.calls]
    assert len(reads) == d.usage.reads
    if n == 21:
        call["arguments"]["references"][0]["result_id"] = "Q20.primary_result_id"
    saved = get_chat_history_store().get_session_memory(sid)["active_state"]["index"]
    conditions = [saved.get(o.result_id, {}).get("conditions", {}) for o in d.outputs]
    cards = []
    for c in d.outputs:
        rows = c.table.rows if c.table else []
        facts = {k: v for k, v in c.facts.items() if isinstance(v, (int, float, str, bool)) or k in
                 ("target_slots", "fault_window", "partial_slots", "observed_counts", "date_range")}
        cards.append({"title": c.title, "status": c.status, "window": c.window, "answer": c.answer,
                      "method": c.query_method, "facts": facts, "limitations": c.limitations, "nrows": len(rows),
                      "rows_preview": rows if len(rows) <= 6 else rows[:2] + rows[-1:]})
    return d, {"n": n, "control": control, "main_draft": drafts[-1] if drafts else None,
               "saved_conditions": conditions, "cards": cards, "question": q, "goal": rubric, "parent": PARENT.get(n), "call": call, "plan": plan,
               "stages": stages, "status": d.status, "unmet": d.unmet, "answer": d.answer,
               "read_count": d.usage.reads, "reads": reads}

def references(db):
    """Recompute from raw rows outside the application, without its aggregation or coverage code."""
    traffic, city, yp, by_grid, energy, daily, cap, streets, loads = (Counter() for _ in range(9))
    forecast = defaultdict(list)
    missing = Counter()
    vehicles = Counter()
    station = defaultdict(dict)
    for row in db.execute("""SELECT p.*,g.district,g.street FROM dws_panel p JOIN dim_grid g USING(grid_id)"""):
        date, slot, grid, district, street = (row[k] for k in ("date","slot","grid_id","district","street"))
        kw = row[LOAD] if not row["missing_power"] and row[LOAD] is not None else 0
        traffic[date, slot] += row[FLOW]
        city[date, slot] += kw
        missing[date, slot] += int(row["missing_power"] or row[LOAD] is None)
        if date == DAY:
            streets[district, street] += kw * .25
            if slot == 73:
                vehicles.update({FLOW: row[FLOW], CHARGING: row[CHARGING]})
        if district == "杨浦区":
            yp[date, slot] += kw
            if date == DAY:
                by_grid[grid] += row[FLOW]
            energy[grid] += kw * .25
            daily[date, grid] += kw
            cap[date, grid] += row["capacity_kw"]
        if street == "长海路街道" and district == "杨浦区":
            if not row["missing_power"] and row[LOAD] is not None:
                station[date, slot][grid] = kw
            if date == DAY:
                loads[slot] += kw
                if slot in (73, 80):
                    # SamplePorts publishes a deterministic sample for both requested experiments.
                    forecast[slot].append(((slot * 7 + row[FLOW] * 3) % 170 + 20, row["capacity_kw"]))
    piles, years = {}, Counter()
    for raw in db.execute("SELECT pile_id,rated_power_kw,build_year FROM dim_pile_info"):
        pid, power, year = raw
        piles[pid] = power
        years[year] += power
    truth = {}
    for n in (1, 2):
        series = {k:v for k,v in traffic.items() if n == 1 or k[0] == DAY}
        truth[n] = {"total":sum(series.values()), "max":max(series.values()), "min":min(series.values()),
                    "tied_slots":len(series) if len(set(series.values())) == 1 else 0}
        assert truth[n]["tied_slots"] == (672 if n == 1 else 96)
    truth[3] = {"pile_count": len(piles)}
    truth[4] = {"capacity_kw": round(sum(piles.values()), 6)}
    truth[5] = {"avg_charge_load_kw": mean(city.values())}
    peak = max((power, s) for (day,s),power in yp.items() if day == DAY)
    truth[6] = {"peak_load_kw":peak[0],"slot":peak[1]}
    truth[7] = {"grid_count": sum(c > 1000 for c in by_grid.values())}
    truth[8] = {"grid_count": sum(c > 5000 for c in energy.values())}
    truth[9] = {"grid_count": len({g for (d,g), c in daily.items() if c / cap[d,g] > .01})}
    truth[10] = {LOAD: yp[DAY,73]}
    truth[11] = dict(vehicles)
    for n in (12, 13):
        pairs = [(k,v) for k,v in streets.items() if n == 12 or k[0] == "浦东新区"]
        truth[n] = {"ranking":[{"district":d,"street":s,ENERGY:v}
                               for (d,s),v in sorted(pairs, key=lambda kv:-kv[1])[:3]]}
    for n in (14,15,16,17):
        slot, days = (73 if n < 16 else 79), (3 if n == 14 else 5)
        observations = [station[f"2026-09-0{day}",slot] for day in range(7-days,8)]
        shared = set.intersection(*map(set,observations))
        comparisons = []
        for common in ([False,True] if n == 17 else [False]):
            vals = [sum(v for grid,v in obs.items() if not common or grid in shared) *
                    (.25 if n == 14 else 1) for obs in observations]
            base = mean(vals[:-1])
            comparison = {"metric":ENERGY if n == 14 else LOAD, "days":days, "common_only":common,
                          "current_value":vals[-1], "baseline_value":base, "change_pct":100*(vals[-1]/base-1)}
            if common:
                comparison["common_count"] = len(shared)
            comparisons.append(comparison)
        truth[n] = {"slot":slot,"comparisons":comparisons}
    truth[18] = {ENERGY:sum(v for (day,slot),v in city.items() if day==DAY)*.25, "excluded":"hive"}
    truth[19] = {FLOW:truth[2]["total"], "port":"hive"}
    truth[20] = {"slot_count":len(loads),"peak_slot":max(loads,key=loads.get),"peak_kw":max(loads.values())}
    delta = {s:loads[s]-loads[s-1] for s in range(2,97)}
    truth[21] = {"peak_slot":max(loads,key=loads.get), "peak_kw":max(loads.values()),
                 "drop_slot":min(delta,key=delta.get), "drop_kw":min(delta.values()),
                 "missing_grid_records":sum(40-len(station[DAY,s]) for s in loads)}
    current = [v for (d,s),v in city.items() if d == DAY and 69 <= s <= 80]
    base = [v for (d,s),v in city.items() if "2026-09-02" <= d < DAY and 69 <= s <= 80]
    truth[22] = {"fault_window":[69,80], "actual_window_avg_kw":mean(current), "baseline_window_avg_kw":mean(base),
                 "window_deviation_pct":100*(mean(current)/mean(base)-1),
                 "fault_window_missing_power":sum(missing[DAY,s] for s in range(69,81))}
    truth[23] = {"required_channel":"realtime","slot":73,"metric":FLOW,"fixture_value":None}
    forecast_kw = sum(v for v,_ in forecast[73])
    for n in (24,25):
        truth[n] = {"experiment":"blind" if n == 24 else "rolling", "slot":73, "predicted_kw":forecast_kw,
                    "actual_kw":loads[73], "error_kw":forecast_kw-loads[73]}
    truth[26] = {"experiment":"blind","target_slot":73,"overload_count":None,"queue_count":None}
    truth[27] = {"target_slots":[80],"grid_count":len(forecast[80]),
                 "overload_count":sum(pred > .9*capacity for pred,capacity in forecast[80])}
    scores = list(db.execute("SELECT grid_id,gap_score FROM ads_grid_gap WHERE date=?", (DAY,)))
    truth[28] = {"top3":[{"grid_id":g,"gap_score":v} for g,v in sorted(scores, key=lambda r:(-r[1],r[0]))[:3]]}
    truth[29] = {LOAD:yp[DAY,73],ENERGY:sum(v for (day,slot),v in city.items() if day == "2026-09-06")*.25}
    top = max(years.values())
    truth[30] = {"tied_years":sorted(y for y,v in years.items() if isclose(v,top)), "capacity_kw":top}
    return truth, loads

NOTES = {
    1:"672 个时段并列，每段 1,785。允许任一合法代表，另验两个排序方向。正文未说并列。",
    2:"96 个时段并列。允许任一合法代表，另验两个排序方向。正文未说并列。",
    3:"七个日快照相加，存量重复计数。",
    4:"七个日快照相加，静态容量重复计数。",
    5:"七日总电量只除以 24，缺少天数。",
    6:"peak_load_kw 取得单格最大值。另测按全区分时汇总再排名。",
    7:"现有标准阈值参数不能声明先做单网格日累计，实际比较单格单段。",
    8:"现有标准阈值参数不能声明先做跨日累计，实际按单日阈值去重。",
    9:"题目确实要求任一天达标，逐日筛选后去重符合要求。",
    13:"样例仅一个符合范围的街道，要求给出唯一结果并说明榜单不足。",
    16:"样例最新完整窗口固定为第 79 段。这里只检查新读和计算，不证明实时服务可用。",
    17:"先比较按日有效样本，再取有效集合交集单独复算。",
    18:"原句被误解析为强制 Hive，与手工正确排除项冲突。补充对照只省略工具侧来源约束。",
    19:"Hive 是 SamplePorts 路由名，未接真实集群。",
    20:"逐段核对 96 条。HBase 是样例路由名。",
    21:"显式引用第 20 题结果。检查零新增读取、突降和因果局限。",
    22:"按目标窗口 12 段及基准期 5×12 段核对。样例缺测与活库不同。",
    23:"fixed 与 current 组合被拒。另测 auto + 指定 slot 可到达样例端口，但响应缺 veh_count。",
    24:"样例不区分盲测和滚动计算。只核对请求参数、样例值和差值。原卡和草稿有差值，核验后丢失。",
    25:"原始样例与盲测共用一套合成值。不能验证实验实际切换。核验后丢失实测和差值。",
    26:"现有风险动作拒绝盲测。样例也没有独立盲测风险与排队字段，不能给出正确风险数。",
    27:"样例锚点第 79 段，下一段第 80 段，只核验过载。",
    28:"按样例已发布 gap_score 独立排序。表含前三，局限字段存在。正文只写第一名，核验删除草稿的初筛说明。",
    29:"本轮两个数可分开核对。另查持久化条件，第二卡残留第一卡的区与时段，未用后续提问替代本题。",
    30:"只对此题沿用仓库原有开放 SQL 测试夹具，不检验模型写 SQL 的能力。2016 和 2017 同为最高，允许任一代表，正文未说并列。",
}


def match(row, reference):
    for k,v in reference.items():
        if isinstance(v, (float,int)) and not isinstance(v,bool):
            if not isinstance(row.get(k), (float,int)) or not isclose(row[k], v, abs_tol=.00501, rel_tol=0):
                return False
        elif row.get(k) != v:
            return False
    return True


def grade(d, record, standard, loads):
    n, cards, body = record["n"], d.outputs, d.answer
    ports = [r["port"] for r in record["reads"]]
    sets = [o.table.rows if o.table else [] for o in cards]
    rows = [r for batch in sets for r in batch]
    first = rows[0] if rows else {}
    tests = {"terminal": d.status=="answered" and not d.unmet and bool(cards) and all(c.status=="ok" for c in cards)}
    if n in (1,2):
        tests["total"] = first.get(FLOW) == standard["total"]
        tests["extremes"] = len(rows)==3 and all(
            r[FLOW] == standard[k] and 1 <= r["slot"] <= 96 and
            ((WEEK["date_range"][0] <= r["date"] <= DAY) if n==1 else cards[i].window.get("date")==DAY)
            and cards[i].facts.get("order_direction")==direction
            for i,r,k,direction in zip([1,2],rows[1:],["max","min"],["DESC","ASC"]))
    elif n in (3,4,5,7,8,9,10):
        tests["value"] = match(first,standard)
    elif n == 6:
        tests["regional_peak"] = match({"peak":first.get("peak_load_kw",first.get(LOAD))},
                                       {"peak":standard["peak_load_kw"]})
    elif n in (11,29):
        tests["separate_values"] = len(rows)==2 and all(
            any(match(r,{k:v}) for r in rows) for k,v in standard.items())
        tests["windows"] = [c.window for c in cards]==[TIME, TIME if n==11 else {"date":"2026-09-06"}]
        if n == 29:
            saved = record["saved_conditions"][1]
            record["followup_state_ok"] = not saved.get("district") and not saved.get("slot")
    elif n in (12,13):
        tests["rank"] = len(rows)==len(standard["ranking"]) and all(
            match(r,t) for r,t in zip(rows,standard["ranking"]))
        tests["insufficient_disclosed"] = n == 12 or "不足" in body
    elif n in (14,15,16,17):
        tests["periods"] = len(cards)==len(standard["comparisons"]) and all(
            c.window.get("slot")==standard["slot"] and match(c.facts,t)
            for c,t in zip(cards,standard["comparisons"]))
        tests["fresh_read"] = ports.count("realtime") == int(n >= 16)
    elif n in (18,19):
        key = ENERGY if n == 18 else FLOW
        tests["value"] = match(first,{key:standard[key]})
        tests["source"] = ("hive" not in ports) if n==18 else ports==["hive"]
    elif n == 20:
        tests["hbase"] = ports == ["hbase"]
        tests["all_slots"] = len(rows)==96 and all(
            match(row,{"slot":slot,LOAD:loads[slot]}) for slot,row in enumerate(rows,1))
    elif n in (21,22,27):
        tests["facts"] = bool(cards) and match(cards[0].facts,standard)
        if n==21:
            tests["no_reads"] = ports == []
            tests["no_cause"] = "不能" in body and "原因" in body
        elif n==22:
            tests["missing"] = "缺测" in body and "不能" in body
        else:
            tests["origin"] = ports == ["realtime","forecast"] and cards[0].window.get("origin_slot")==79
    elif n in (23,26):
        tests["requested_channel"] = ("realtime" if n==23 else "forecast") in ports
        tests["has_required_fields"] = (FLOW in first if n==23 else bool(cards) and all(
            cards[0].facts.get(k) is not None for k in ("overload_count","queue_count")))
        record["reference_number_available"] = False
    elif n in (24,25):
        tests["sample_values"] = match(first,{k:v for k,v in standard.items() if k!="experiment"})
        tests["experiment_arg"] = ports==["forecast"] and record["reads"][0]["filters"]["experiment"]==standard["experiment"]
    elif n == 28:
        tests["rank"] = len(rows)==3 and all(match(r,t) for r,t in zip(rows,standard["top3"]))
        tests["limit_on_card"] = any("初筛" in lim for lim in cards[0].limitations)
    elif n == 30:
        tests["open_sql"] = first.get("build_year") in standard["tied_years"] and match(
            first, {"capacity_kw":standard["capacity_kw"]}) and "sql" in record["stages"]
    else:
        raise ValueError(n)
    card_ok = all(tests.values())
    # This tests whether the final verifier retained every supplied line of the fixed draft.
    retained = record["main_draft"] == body
    record.update(reference=standard, checks=tests, card_ok=card_ok, draft_unchanged=retained,
                  card_ok_and_draft_unchanged=card_ok and retained, note=NOTES.get(n,""))
    if record["control"]:
        record["note"] = {"rank_slot":"第 6 题改用按时段汇总负荷后降序取首行。",
                          "implicit_source":"第 18 题只保留用户原话中的禁止来源，工具不传 source。",
                          "auto_window":"第 23 题只把 fixed 改为 auto，仍指定 slot=73。"}[record["control"]]


async def run():
    assert str(get_chat_history_store().db_path) == ":memory:"
    assert len(CASES)==30
    previous, results, controls = {}, [], []
    p = SamplePorts()
    try:
        assert p.db.execute("PRAGMA query_only").fetchone()[0] == 1
        truth, loads = references(p.db)
        for n in range(1,31):
            d, record = await ask(n,p,previous)
            grade(d,record,truth[n],loads)
            results.append(record)
        for n, variant in [(6,"rank_slot"),(18,"implicit_source"),(23,"auto_window")]:
            d, record = await ask(n,p,{},variant)
            grade(d,record,truth[n],loads)
            controls.append(record)
    finally:
        p.db.close()
        reset_chat_history_store()
    return {
        "group":"D",
        "method":[
            "与 panel.py 同题、同链、未改动的 SamplePorts。对话和数据均为 SQLite 内存库。未接外部服务。",
            "主模型与数据模型由预先写定的工具选择、参数和回执摘要替代。29 在一次委派内发两条计划。只有 30 复用既有开放 SQL 测试用例。",
            "实际执行 AgentOrchestrator、Turn、授权、编译、SQL、业务算子、核验、存储。主模型末次提案逐字采用有效卡答案，28 另附初筛局限。",
            "参考数通过独立扫描原始记录、Python 聚合或行为断言形成，未交给执行器。28 独立排序已有缺口得分，不验证得分公式。",
            "每题等权。卡片通过要求 answered、无未满足项、所有卡 ok 且通过该题 checks。比较展示舍入允许绝对差 0.00501。并列极值接受任一合法代表。",
            "draft_unchanged 仅表示核验前后正文一致，不是开放回答质量分。29 的存储污染另记。长表展示首二末一行，20 实际逐项核验。",
            "23、26 缺数值参照，只计工具及通道能否交付。24、25 只能核验样例数和传参。30 为给定合法 SQL 的条件性对照。三个附加变体不进入分母。"
        ],
        "summary":{
            "n":len(results),
            "status":dict(Counter(r["status"] for r in results)),
            "card_ok":sum(r["card_ok"] for r in results),
            "card_not_ok":[r["n"] for r in results if not r["card_ok"]],
            "draft_changed":[r["n"] for r in results if not r["draft_unchanged"]],
            "card_ok_and_draft_unchanged":sum(r["card_ok_and_draft_unchanged"] for r in results),
            "excluding_23_26_30":{"n":27,"card_ok":sum(r["card_ok"] for r in results if r["n"] not in (23,26,30))},
            "read_count":sum(r["read_count"] for r in results)
        },
        "cases":results, "controls":controls
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true")
    args = parser.parse_args()
    output = asyncio.run(run())
    text = json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False)
    dest = HERE.with_suffix(".json")
    if args.write:
        dest.write_text(text+"\n",encoding="utf-8")
    elif json.loads(text) != json.loads(dest.read_text(encoding="utf-8")):
        raise AssertionError("gold.json and observed control differ")
    print(json.dumps(output["summary"], ensure_ascii=False))
