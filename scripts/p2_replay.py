"""Record offline P2 regression turns and timing without writing to a user's history.

From the repo root: python scripts/p2_replay.py --out tmp/p2-v2.json
"""
import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

BASIC = [
    ("上海市总共有多少根充电桩", "全市静态桩计数", "mysql"),
    ("有桩的网格有多少个", "桩数大于零的不同网格", "mysql"),
    ("充电桩数量最多的 5 个区", "按区降序取五", "mysql"),
    ("日充电量最高的 10 个街道", "9月7日区和街道分组降序取十", "mysql"),
    ("杨浦区的平均负载率是多少", "9月7日电量除24再除容量", "mysql"),
    ("负载率超过 1% 的网格有几个", "9月7日比值大于0.01的网格计数", "mysql"),
    ("18 点的全市充电负荷是多少", "9月7日第73段功率求和", "mysql"),
    ("哪一天的电量最高", "9月1至7日按日电量降序", "mysql"),
    ("浦东新区和杨浦区的桩数对比", "两区桩数分别统计", "mysql"),
]
# Independent SQL against raw observations, not the Agent compiler or derived tables.
REFERENCE = [
    "SELECT count(*) FROM dim_pile_info",
    "SELECT count(distinct grid_id) FROM dim_pile_info",
    """SELECT district,count(*) n FROM dim_pile_info JOIN dim_grid
              USING(grid_id) GROUP BY district ORDER BY n DESC,district LIMIT 5""",
    """SELECT district,street,sum(charge_load_kw)/4 n FROM dws_panel
              JOIN dim_grid USING(grid_id) WHERE date='2026-09-07' GROUP BY district,street ORDER BY n DESC LIMIT 10""",
    """SELECT district,sum(charge_load_kw)/sum(capacity_kw) FROM dws_panel
              JOIN dim_grid USING(grid_id) WHERE district='杨浦区' AND date='2026-09-07' GROUP BY district""",
    """SELECT count(*) FROM (SELECT grid_id FROM dws_panel
              WHERE date='2026-09-07' GROUP BY grid_id HAVING sum(charge_load_kw)/sum(capacity_kw)>.01) AS measured""",
    """SELECT sum(charge_load_kw) FROM dws_panel
              WHERE date='2026-09-07' AND slot=73""",
    "SELECT date,sum(charge_load_kw)*.25 n FROM dws_panel GROUP BY date ORDER BY n DESC LIMIT 1",
    """SELECT district,count(*) FROM dim_pile_info JOIN dim_grid
              USING(grid_id) WHERE district IN ('浦东新区','杨浦区') GROUP BY district""",
]
REWRITES = [
    "上海全市一共有多少根充电桩？",
    "上海有桩网格共有几个？",
    "按充电桩数排名，前五个区是哪些？",
    "列出9月7日充电量前十的街道",
    "杨浦区9月7日日均负载率",
    "负载率大于百分之一的网格数量",
    "9月7日18:00全市充电负荷",
    "9月1日至7日，哪天充电量最大？",
    "比较杨浦区与浦东新区各有多少根充电桩",
]
SCENES = [
    [("看长海路街道 9 月 7 日全天负荷", "杨浦区96段", "hbase"),
     ("这里最新的负荷比前五天同期怎样？下个时段有风险吗？", "已完成窗口及下一段", "realtime+hive+forecast"),
     ("只比较六天都有记录的网格呢？", "原窗口共同网格", "hive")],
    [("日充电量最高的五个街道", "9月7日五街道", "mysql"), ("它们昨天呢", "9月6日同一批", "mysql")],
    [("杨浦区负载率超过 1% 的网格有几个", "网格阈值计数", "mysql"),
     ("换成浦东", "保留阈值", "mysql"), ("全市呢", "清空地域", "mysql")],
    [("哪个建成年份的充电桩总额定功率最大", "模型不可用须明确边界", "none")],
]
FIXED = "长海路街道 9 月 7 日 19:30 比前五天同期怎样？"
FIXED_COMMON = "长海路街道 9 月 7 日 19:30 比前五天同期怎样？只比较六天都有记录的网格。"
PARTIAL = "长海路街道最新完整窗口比过去五天同一时段变化多少？下个时段有过载风险吗？"
EXTRA = [(FIXED, "指定窗口，按日合计", "hive"), (FIXED_COMMON, "指定窗口，固定网格", "hive"),
         (PARTIAL, "预测超时，同期对比仍可用", "realtime+hive+forecast")]


def _cards(turn):
    """Score by observed evidence and facts. Runtime IDs are intentionally opaque."""
    primary = turn.get("primary_result_id") or turn.get("primary_output_id")
    cards = {}
    for card in turn.get("outputs", []):
        # The optional frozen baseline predates v2. Only the scorer reads its old fields.
        key = card.get("result_id") or card.get("output_id")
        if key == primary:
            cards["primary"] = card
        if "change_pct" in card.get("facts", {}):
            cards["comparison"] = card
        if ("overload_count" in card.get("facts", {}) or
                any(e.get("expected_source") == "forecast" for e in card.get("evidence", []))):
            cards["risk"] = card
    return cards


def _matches(rows, expected):
    def equal(x, y):
        return math.isclose(x, y, abs_tol=1e-6) if isinstance(x, (int, float)) and isinstance(y, (int, float)) else x == y

    return len(rows) == len(expected) and all(
        len(row) == len(ref) and all(equal(v, e) for v, e in zip(row.values(), ref))
        for row, ref in zip(rows, expected))


def _p95(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1] if values else None


def report(records, db):
    expected = [[tuple(r) for r in db.execute(statement)] for statement in REFERENCE]
    cases = {item[0]: i for i, item in enumerate(BASIC)}
    cases.update({question: i for i, question in enumerate(REWRITES)})
    scores = {}
    first, late, unexpected, missing, failed = [], [], 0, 0, []
    prior = {}
    comparisons = {}
    for record in records:
        request = record["request"]
        run = request["session_id"].rsplit("-", 1)[0]
        text = request["message"]
        data = record["events"][-1].get("data", {})
        outputs = _cards(data)
        rows = (outputs.get("primary", data).get("table") or {}).get("rows") or []
        ports = [item["port"] for item in record["calls"]]
        wanted = record["source"].split("+") if record["source"] != "none" else []
        expected_statuses = ("partial", "answered") if text == PARTIAL else ("answered",)
        good = set(ports) == set(wanted) and data.get("status") in expected_statuses
        if text in cases:
            group = "rewrites" if text in REWRITES else "basic"
            if text == REWRITES[7]:
                series = list(db.execute("SELECT date,sum(charge_load_kw)*.25 FROM dws_panel GROUP BY date ORDER BY date"))
                facts = data["outputs"][0]["facts"] if data.get("outputs") else {}
                good &= (_matches(rows, series) and facts.get("extreme_date") == expected[7][0][0]
                         and math.isclose(facts.get("extreme_value", 0), expected[7][0][1]))
            elif cases[text] == 8:
                # A comparison has no specified presentation order, unlike rankings.
                good &= _matches(sorted(rows, key=lambda r: r.get("district", "")), sorted(expected[8]))
            else:
                good &= _matches(rows, expected[cases[text]])
        elif text == SCENES[0][0][0]:
            group = "curve"
            good &= len(rows) == 96 and {r.get("slot") for r in rows} == set(range(1, 97))
        elif text == PARTIAL:
            group = "partial_failure"
            good &= (outputs.get("comparison", {}).get("status") == "ok" and
                     outputs.get("risk", {}).get("status") in ("unavailable", "timeout") and
                     outputs["comparison"]["facts"]["change_pct"] == -4.04 and
                     "overload_count" not in outputs["risk"]["facts"] and
                     outputs.get("primary") is outputs["comparison"])
        elif text in (FIXED, FIXED_COMMON):
            group = "full_vs_follow_up"
            result = outputs.get("comparison", {})
            previous = comparisons.get((run, text))
            good &= bool(previous and result.get("status") == previous["status"] == "ok"
                         # Same values, distinct origins: explicit historical time vs latest live anchor.
                         and result["facts"].get("data_freshness") == {"channel":"history", "badge":"历史离线数据"}
                         and previous["facts"].get("data_freshness") == {
                             "channel":"realtime", "badge":"实时流", "stream_state":"running",
                             "stale":False, "run_id":"sample"}
                         and {**result["facts"], "data_freshness":previous["facts"]["data_freshness"]} == previous["facts"]
                         and result["table"] == previous["table"]
                         and result["window"]["slot"] == previous["window"]["slot"] == 79
                         and result["window"]["date"] == previous["window"]["date"] == "2026-09-07"
                         and ports == ["hive"] * (2 if text == FIXED_COMMON else 1))
        elif record["source"] == "realtime+hive+forecast":
            group = "joint"
            comparison, risk = outputs.get("comparison", {}), outputs.get("risk", {})
            good &= (comparison.get("facts", {}).get("change_pct") == -4.04 and
                     risk.get("facts", {}).get("overload_count") == 0 and risk.get("window", {}).get("slot") == 80)
            if good:
                comparisons[run, FIXED] = comparison
                first.append(record["first_ms"])
                late.append(record["ms"])
        elif record["source"] == "hive":
            group = "follow_up"
            result = outputs.get("comparison", {}).get("facts", {})
            good &= result.get("change_pct") == 1.56 and result.get("common_count") == 34 and ports == ["hive"]
            if good:
                comparisons[run, FIXED_COMMON] = outputs["comparison"]
            missing += int("hive" not in ports)
            unexpected += len(ports) - int("hive" in ports)
        elif text == "它们昨天呢":
            group = "follow_up"
            previous = prior.get(request["session_id"], [])
            yesterday = db.execute(REFERENCE[3].replace("09-07", "09-06").replace(" LIMIT 10", ""))
            by_street = {(d, s): value for d, s, value in yesterday}
            keys = {(r["district"], r["street"]) for r in previous}
            good &= len(rows) == 5 and {(r.get("district"), r.get("street")) for r in rows} == keys and all(
                math.isclose(r["energy_kwh"], by_street[(r["district"], r["street"])]) for r in rows)
        elif text in ("全市呢", "换成浦东"):
            group = "follow_up"
            good &= rows == [{"grid_count": 50 if text == "全市呢" else 1}]
        elif text == SCENES[1][0][0]:
            group = "ranking"
            good &= _matches(rows, expected[3][:5])
        elif text == SCENES[2][0][0]:
            group = "threshold"
            good &= rows == [{"grid_count": 41}]
        else:
            group = "offline_boundary"
            good = not ports and data.get("status") == "boundary"
        prior[request["session_id"]] = rows
        scores.setdefault(group, []).append(good)
        if not good and text not in failed:
            failed.append(text)
    core = [r for r in records if r["request"]["message"] not in REWRITES + [FIXED, FIXED_COMMON, PARTIAL]]
    return dict(passed={key: f"{sum(items)}/{len(items)}" for key, items in scores.items()},
                failed_questions=failed, core_p95_ms=_p95([r["ms"] for r in core]),
                joint_first_p95_ms=_p95(first), joint_final_p95_ms=_p95(late),
                unnecessary_follow_up_reads=unexpected, missing_follow_up_reads=missing,
                model_calls=sum(r["model_calls"] for r in records), tokens=sum(r["tokens"] for r in records))


async def replay(path: Path, repeat: int, baseline: Path | None):
    from app.agents.local_ports import SamplePorts
    from app.agents.orchestrator import AgentOrchestrator
    from app.agents.settings import AgentSettings
    from app.schemas.chat import ChatTurnRequest

    ports = SamplePorts()
    agent = AgentOrchestrator(ports=ports, settings=AgentSettings(_env_file=None, llm_enabled=False))
    records = []
    scenes = [[item] for item in BASIC] + SCENES + [[(q, *item[1:])] for q, item in zip(REWRITES, BASIC)]
    scenes.extend([[item] for item in EXTRA])
    for i in range(repeat):
        for j, scene in enumerate(scenes):
            sid = f"offline-{i}-{j}"
            focus = None
            for question, expected, source in scene:
                ports.scenario = "forecast_timeout" if question == PARTIAL else "normal"
                req = ChatTurnRequest(contract_version=2, message=question, session_id=sid,
                                      focus_ref=focus if question.startswith("只比较") else None)
                start = time.perf_counter()
                ports.calls.clear()
                events, first = [], None
                async for ev in agent.stream_turn(req):
                    if first is None and (ev["type"] == "final" or (ev.get("output") or {}).get("status") == "ok"):
                        first = round((time.perf_counter() - start) * 1000, 1)
                    events.append(ev)
                elapsed = round((time.perf_counter() - start) * 1000, 1)
                data = events[-1].get("data", {})
                comparison = _cards(data).get("comparison")
                if comparison:
                    focus = {"turn_id": data["turn_id"], "result_id": comparison["result_id"]}
                usage = data.get("usage", {})
                records.append(dict(expected=expected, source=source, scenario=ports.scenario,
                                    request=req.model_dump(), events=events,
                                    calls=list(ports.calls), model_calls=usage.get("calls", 0),
                                    tokens=usage.get("tokens", 0), first_ms=first, ms=elapsed))
                print(question, data.get("status"), str(data.get("answer"))[:88], elapsed)
    summary = {"current": report(records, ports.db)}
    if baseline:
        if baseline.resolve() == path.resolve():
            raise ValueError("不能覆盖旧版记录")
        summary["baseline"] = report(json.loads(baseline.read_text(encoding="utf8")), ports.db)
    ports.db.close()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2, default=str), encoding="utf8")
    path.with_suffix(".summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(summary, ensure_ascii=False))
    return bool(summary["current"]["failed_questions"])


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        os.environ["CHAT_HISTORY_DB_PATH"] = str(Path(folder) / "offline.db")
        os.environ["LLM_ENABLED"] = "false"
        raise SystemExit(asyncio.run(replay(args.out, max(1, args.repeat), args.baseline)))
