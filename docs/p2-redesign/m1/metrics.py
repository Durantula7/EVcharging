"""M1 metric integration checks. Uses loopback read-only MySQL and process-local history."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parents[3] / "backend"), str(HERE.parents[1] / "experiments")]
os.environ["CHAT_HISTORY_DB_PATH"] = ":memory:"

import httpx
from fastapi import FastAPI
from history_ods import local_readonly
from app.agents.hive.mysql_ro import AgentPorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import get_agent_settings
from app.api.v1 import chat

PERIOD = "9月1日到9月7日全市"
ONE = "2026-09-07 全市"
DISTRICT = "那浦东新区呢"
C1 = ONE + "车流量的总量与最高/最低时段"
D1 = "上海市各行政区充电桩数量最多的是哪个区？"
D2 = ONE + "车流量是多少？"
QUESTIONS = {
    "A1": ["长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？", DISTRICT],
    "A3": ["2026-09-07 杨浦区充电量前 3 的街道", DISTRICT, "那全市呢"],
    "C1": [C1],
    "C2": [PERIOD + "车流量的总量与最高或最低时段"],
    "C3": [PERIOD + v + "的时段" for v in ("充电负荷最低", "充电负荷最高", "充电量最高")],
    "C4": [PERIOD + "车流量最高的10个时段"],
    "C5": [ONE + "充电量最高的10个时段", ONE + "充电负荷曲线"],
    "C6": ["2026年9月1日至9月7日杨浦区负载率超过1%的网格有几个"],
    "C7": [ONE + "负载率" + op + "1%的网格有几个" for op in ("超过", "不低于", "≥")],
    "C8": ["9月7日傍晚负荷为何异常？"],
    "D1": [D1], "D2": [D2], "D3": [ONE + "车流量的总量", C1],
    "D4": ["长海路街道最新负荷比前五天同期怎样？", "杨浦区长海路街道 2026-09-07 18:00 的预测负荷是多少？"],
    "H2": [PERIOD + "充电量前10的街道"],
    "H3": ["9月1日到9月7日杨浦区日均负载率是多少？", ONE + "车流量最高的时段"],
    "F5": ["杨浦区长海路街道 2026-09-07 的整日盲测预测负荷曲线"],
    "D2-refusal": [D2], "D3-repair": [C1], "C2-incomplete": [PERIOD + "车流量的总量与最高或最低时段"],
    "D5": [D1 + "请解释排名。"], "D5-ordinal": [D1 + "请解释排名。"], "D5-unknown": [D1 + "请解释排名。"],
    "C2-daily": [PERIOD + "车流量的总量与最高或最低时段"], "H3-daily": ["9月1日到9月7日杨浦区日均负载率是多少？"],
    "C1-series": [C1], "C2-series": [PERIOD + "车流量的总量与最高或最低时段"],
    "C3-series": [PERIOD + v + "的时段" for v in ("充电负荷最低", "充电负荷最高", "充电量最高")],
}


def scripted(label, question):
    if not label.startswith("D5") and "-" not in label:
        return None
    first = True

    async def decide(system, payload, purpose):
        nonlocal first
        if purpose == "data_plan":
            args = dict(metric="veh_count")
            if label.startswith("D5"):
                args = dict(metric="pile_count", intent="ranking", group_by=["district"], top_n=1, direction="DESC")
            if label == "D3-repair":
                args.update(stats=["sum","argmax","argmin"] if "correction" in payload else ["sum","wrong"])
            if label == "C2-incomplete":
                args.update(stats=["sum","argmax"])
            if label == "C2-daily":
                return {"calls":[dict(tool="query_standard_metric", arguments=dict(
                            metric="veh_count",intent="time", group_by=["date"])),
                            dict(tool="query_standard_metric",arguments=dict(metric="veh_count", stats=["argmax","argmin"]))]}
            if label == "H3-daily":
                args = dict(metric="load_ratio",intent="time",group_by=["date"])
            if label.endswith("-series"):
                by = ["slot"] if label == "C1-series" else ["date","slot"]
                args.update(intent="time",group_by=by)
                if label == "C3-series":
                    args.update(metric="energy_kwh" if "充电量" in question else "charge_load_kw")
                else:
                    summary = (dict(metric="veh_count", stats=["sum","argmax","argmin"])
                               if label == "C1-series" else dict(metric="veh_count",intent="aggregate"))
                    return {"calls":[dict(tool="query_standard_metric",arguments=x) for x in (summary,args)]}
            return dict(tool="query_standard_metric", arguments=args)
        if first and label == "D2-refusal":
            first = False
            return dict(action="answer", answer="没有车流量指标，只有充电数据。")
        if not payload["observations"]:
            scope = (dict(date_range=["2026-09-01", "2026-09-07"],district="杨浦区") if label.startswith("H3-")
                     else dict(date_range=["2026-09-01", "2026-09-07"]) if label.startswith(("C2-","C3-"))
                     else dict(date="2026-09-07") if not label.startswith("D5") else {})
            return dict(action="call", calls=[dict(tool="query_data", arguments=dict(objective=question, scope=scope))])
        claims = {"D5": "最高的是徐汇区（4,257 根）。", "D5-ordinal": "徐汇区位居第一。",
                  "D5-unknown": "海湾新区排名第一。"}
        return dict(action="answer", answer=claims.get(label, "详见结果。"),
                    refs=[r["result_id"] for r in payload["observations"] if r["status"] == "ok"])

    return decide


async def ask(client, sid, message):
    response = await client.post("/api/v1/chat/turn", headers={"Accept": "application/x-ndjson"},
                                 json=dict(contract_version=2, session_id=sid, message=message))
    response.raise_for_status()
    events = [json.loads(line) for line in response.text.splitlines() if line]
    assert [e["type"] for e in events if e["type"] in ("final", "error")] == ["final"]
    data = events[-1]["data"]
    assert [e["output"] for e in events if e["type"] == "result"] == data["outputs"]
    return data, events


def reference(repo):
    """No Agent SQL, ranking window or floating point SUM in the reference."""
    slots = []
    for i in range(1, 8):
        day = f"2026-09-0{i}"
        rows = repo.fetch_all(
            "SELECT slot,SUM(veh_count) AS traffic,SUM(ROUND(charge_load_kw*10)) AS tenths,"
            " SUM(missing_power) AS missing FROM dws_panel WHERE date=%s GROUP BY slot ORDER BY slot", (day,))
        assert [int(r["slot"]) for r in rows] == list(range(1, 97))
        slots.extend(dict(date=day, slot=int(r["slot"]), veh_count=int(r["traffic"]),
                          charge_load_kw=int(r["tenths"])/10, energy_kwh=int(r["tenths"])/40,
                          missing=int(r["missing"])) for r in rows)
    grouped = repo.fetch_all(
        "SELECT district,street,SUM(ROUND(energy_kwh*40)) AS week,"
        " SUM(CASE WHEN date='2026-09-07' THEN ROUND(energy_kwh*40) END) AS day "
        "FROM ads_grid_heatmap JOIN dim_grid USING(grid_id) "
        "WHERE date BETWEEN '2026-09-01' AND '2026-09-07' GROUP BY district,street")
    ratio = repo.fetch_all("SELECT SUM(energy_kwh)/24/SUM(capacity_kw) AS ratio FROM ads_district_supply "
                           "WHERE district='杨浦区' AND date BETWEEN '2026-09-01' AND '2026-09-07'")[0]
    return slots, grouped, float(ratio["ratio"])


def verify(label, i, data, ref):
    slots, streets, ratio = ref
    cards, answer = data["outputs"], data["answer"]
    incomplete = label == "C2-incomplete"
    assert data["status"] == ("partial" if incomplete else "answered"), data["status"]
    assert cards and all(c["status"] == "ok" and c["evidence_ids"] and c["table"] for c in cards)
    if label not in ("D4", "F5"):
        assert all(e["engine"] == "mysql" for c in cards for e in c["evidence"])
    c = cards[0]
    facts, rows = c["facts"], c["table"]["rows"]
    progress = str(data["progress"])
    if label == "A1":
        actual, mean, pct = [(4777, 5526.2, 13.56), (22408.8, 33885.78, 33.87)][i-1]
        assert len(rows) == 6 and data["usage"]["reads"] == 1
        assert abs(sum(r["charge_load_kw"] for r in rows[:-1])/5 - mean) < .005
        assert abs(rows[-1]["charge_load_kw"]-actual) < .005 and f"下降 {pct}%" in answer
        assert all(x in answer for x in ("18:00", "缺测", "按各日有记录的网格合计"))
    elif label in ("A3","H2"):
        district = ["杨浦区","浦东新区",None][i-1] if label == "A3" else None
        key = "day" if label == "A3" else "week"
        expected = sorted((r for r in streets if r[key] and (not district or r["district"] == district)),
                          key=lambda r: -int(r[key]))[:3 if label == "A3" else 10]
        assert len(rows) == len(expected) and c["chart_type"] == "bar_horizontal"
        for a, b in zip(rows,expected):
            assert a["street"] == b["street"] and a["district"] == b["district"]
            assert abs(a["energy_kwh"] - int(b[key])/40) < .00001
        if label == "H2":
            assert c["map_spec"]["date_range"] == ["2026-09-01","2026-09-07"]
            assert c["map_spec"]["slot"] == 0 and "495,763.03" in answer
    elif label.startswith(("C1","C2","C3","C4","C5","D2","D3")):
        source = slots if label.startswith(("C2","C3","C4")) else slots[-96:]
        if label == "C5" and i == 2:
            assert len(rows) == 96 and facts["complete_day"] and facts["slot_count"] == 96
            assert c["chart_type"] == "line" and all(v in answer for v in ("96 段","17:45","204,550.60"))
            assert all(r["slot"] == s["slot"] and abs(r["charge_load_kw"] - s["charge_load_kw"]) < .001
                       for r,s in zip(rows,source))
            return
        metric = ("energy_kwh" if label == "C5" or (label.startswith("C3") and i == 3)
                  else "charge_load_kw" if label.startswith("C3") else "veh_count")
        if label.startswith(("C3","C4","C5")):
            expected = ["ASC" if label.startswith("C3") and i == 1 else "DESC"]
        elif label.startswith("D2") or (label == "D3" and i == 1):
            expected = ["sum"]
        else:
            expected = ["sum","DESC"] + ([] if incomplete else ["ASC"])
        assert len(cards) == data["usage"]["reads"] == len(expected)
        for card, op in zip(cards,expected):
            rr = card["table"]["rows"]
            assert card["map_spec"] is None
            if op == "sum":
                v = sum(r[metric] for r in source)
                assert len(rr) == 1 and rr[0][metric] == v and card["chart_spec"]["mark"] == "kpi"
                assert answer.replace(",", "").count(str(v)) == 1
                assert card["evidence"][0]["coverage"]["observed_windows"] == len(source)
                continue
            top = 10 if label in ("C4","C5") else 1
            assert len(rr) == top and card["chart_type"] == ("bar_horizontal" if top > 1 else "single")
            if len(source) > 96:
                assert "BETWEEN" in card["sql"].upper() and "GROUP BY" in card["sql"].upper()
                assert [col["key"] for col in card["table"]["columns"]][:3] == ["date","slot",metric]
            order = sorted(source, key=lambda x: x[metric], reverse=op == "DESC")
            for r,s in zip(rr,order):
                assert r["slot"] == s["slot"] and r.get("date",s["date"]) == s["date"]
                assert abs(r[metric] - s[metric]) < .00001
                t = (s["slot"] - 1)*15
                when = f"{t//60:02d}:{t%60:02d}（第 {s['slot']} 段）"
                assert (s["date"]+" "+when if len(source) > 96 else when) in answer
            assert card["link"]["date"] == order[0]["date"] and card["link"]["slot"] == order[0]["slot"]
        if incomplete:
            assert any("最低" in item for item in data["unmet"])
        if label == "D2-refusal":
            assert "指标误拒纠正" in progress and "没有车流量" not in answer
    elif label in ("C6","C7"):
        op = ">" if i == 1 else ">="
        spec = c["semantic"]["query_spec"]
        assert spec["op"] == op and spec["threshold"] == .01
        assert rows == [{"grid_count": 233 if label == "C6" else 2345}] and not c["map_spec"]
        if label == "C6":
            assert "按每日阈值筛选并去重统计网格" in answer and "杨浦区" in answer
    elif label == "C8":
        assert data["usage"]["reads"] == 4 and facts["fault_window"] == [69,80] and len(rows) == 24
        groups = [[s for s in slots if s["date"] == f"2026-09-0{d}" and 69 <= s["slot"] <= 80] for d in range(2,8)]
        means = [sum(s["charge_load_kw"] for s in g)/12 for g in groups]
        assert sum(s["missing"] for s in groups[-1]) == facts["fault_window_missing_power"] == 10519
        assert abs(means[-1] - facts["actual_window_avg_kw"]) < .005
        assert abs(sum(means[:-1])/5 - facts["baseline_window_avg_kw"]) < .005
        assert all(v in answer for v in ("-22,431.01","-10.86%","17.53%","3.12%","16.86%","浦东新区","3,400","1,092","887"))
        assert not facts.get("data_fallback") and "预测基线" not in answer
        highlight = c["chart_spec"]["highlights"][0]
        assert (highlight["from"], highlight["to"]) == (69,80)
    elif label.startswith(("D1","D5")):
        assert "浦东新区" in answer and "17,754" in answer and facts["intent"] == "ranking"
        assert rows[0]["pile_count"] == 17754 and c["map_spec"]["focus"] == "浦东新区"
        if label.startswith("D5"):
            assert "徐汇" not in answer and "海湾" not in answer and "保留核验结果" in progress
    elif label == "D4":
        if i == 1:
            fresh = facts["data_freshness"]
            assert fresh["channel"] == "realtime" and fresh["badge"] in answer
            assert "按各日有记录的网格合计" in answer and "缺测" in answer
        else:
            assert all(s in answer for s in ("15 分钟滚动预测","配对网格小计","37/40","6,574.63","5,980.37","+1,203.37"))
            assert abs(rows[0]["paired_predicted_kw"] - rows[0]["actual_kw"] - rows[0]["error_kw"]) < .00001
    elif label.startswith("H3"):
        assert c["map_spec"] is None
        if i == 1:
            assert len(rows) == 1 and abs(rows[0]["load_ratio"]-ratio) < .000001
    elif label == "F5":
        assert len(rows) == 96 and c["chart_type"] == "line" and c["map_spec"] is None
        assert (c["link"]["experiment"], c["link"]["slot"], c["link"]["scope"]) == ("blind",0,"street")
    else:
        raise AssertionError(label)


async def main():
    repo = local_readonly()
    try:
        cfg = get_agent_settings().model_copy(update=dict(
            llm_enabled=False, hive_enabled=False, hbase_enabled=False, chat_sample_ports=""))
        for k in ("mysql_host", "mysql_port", "mysql_database", "mysql_ro_user"):
            if getattr(cfg, k) != getattr(repo.settings, k):
                raise ValueError("Read-only target mismatch")
        agent = AgentOrchestrator(ports=AgentPorts(cfg), settings=cfg)
        ref = reference(repo)
        passed, failed = 0, 0
        app = FastAPI()
        app.include_router(chat.router, prefix="/api/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://in-process") as client:
            for label, questions in QUESTIONS.items():
                if sys.argv[1:] and label not in sys.argv[1:]:
                    continue
                with patch.object(chat, "get_default_orchestrator", return_value=agent):
                    for i, question in enumerate(questions, 1):
                        agent.decide = scripted(label, question)
                        data, events = await ask(client, "m1metrics-" + label, question)
                        try:
                            verify(label, i, data, ref)
                        except (AssertionError, KeyError, IndexError, TypeError) as exc:
                            import traceback
                            failed += 1
                            print("FAIL", label, i, type(exc).__name__, traceback.extract_tb(exc.__traceback__)[-1].lineno, flush=True)
                        else:
                            passed += 1
                            print("PASS", label, i, data["status"], "reads", data["usage"]["reads"],
                                  data["answer"].splitlines()[0][:120], flush=True)
        print("Passed", passed, "Failed", failed)
        if failed or not passed:
            raise SystemExit(1)
    finally:
        repo.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    try:
        asyncio.run(main())
    except Exception as exc:
        import traceback
        frames = [s.lineno for s in traceback.extract_tb(exc.__traceback__) if s.filename.endswith("metrics.py")]
        raise SystemExit(f"Local check stopped at {frames} ({type(exc).__name__})") from None
