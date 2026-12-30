"""Offline, sanitized per-turn output for one complete split and reference panel."""
from argparse import ArgumentParser
from collections import Counter
import csv
import json
from math import ceil
from pathlib import Path
from statistics import median

from split import GOALS, MODEL, gold, score

ARMS = ("fixed","main","child","masked","both")


def load(path):
    with path.open(encoding="utf8") as src:
        return [json.loads(line) for line in src if line.strip()]


def first_tools(row):
    if row["arm"] == "both":
        reply = row["logs"][0].get("reply") or []
        return [i["name"] for i in reply if isinstance(i,dict)]
    first = row["decisions"][0]["response"] or {}
    return [i["tool"] for i in first.get("calls",[])]


def run(opts):
    rows = load(opts.fixed) + load(opts.split)
    rows.extend(dict(r,arm="both",eligible=bool(r["logs"] and not r["usage"]["failures"]))
                for r in load(opts.panel)
                if r["group"] == "C" and r["n"] in GOALS and not r.get("holdout"))
    expected = Counter((arm,n,rep) for arm in ARMS for n in GOALS for rep in range(1,2 if arm=="fixed" else 4))
    assert Counter((r["arm"],r["n"],r["rep"]) for r in rows) == expected
    fixture = gold.SamplePorts()
    try:
        truth, loads = score.references(fixture.db)
    finally:
        fixture.db.close()
    plans = {}
    for row in rows:
        grade = score.check(row,truth,loads)
        if "grade" in row:
            assert row["grade"] == grade
        logs = row["logs"]
        assert all(l.get("model",MODEL)==MODEL for l in logs)
        assert len(logs)==row["usage"]["calls"]
        assert sum(l.get("pin",0)+l.get("out",0) for l in logs)==row["usage"]["tokens"]
        assert all(i["port"]=="mysql" for i in row["reads"])
        row["pass"] = bool(grade["passed"] and row["eligible"])
        if row["arm"] in ("child","masked"):
            plans[row["arm"],row["n"],row["rep"]] = [d["response"] for d in row["decisions"] if d["live"]]
    with opts.out.open("x", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out)
        writer.writerow(["组","题号","轮次","终态","符合冻结断言","首个主动作","首个主动作均为历史查询",
                         "有无原问子计划相同","输出卡数","表行数","样例读取","模型请求",
                         "输入tokens","缓存命中tokens","输出tokens","毫秒"])
        for arm in ARMS:
            subset = sorted((r for r in rows if r["arm"]==arm),key=lambda r:(r["n"],r["rep"]))
            times = sorted(r["ms"] for r in subset)
            print(arm, len(times), "passed", sum(r["pass"] for r in subset),
                  "calls",sum(len(r["logs"]) for r in subset),
                  "tokens",sum(r["usage"]["tokens"] for r in subset),
                  "p50",median(times),"p95",times[ceil(.95*len(times))-1])
            for r in subset:
                key = (r["n"],r["rep"])
                same = ""
                if arm in ("child","masked"):
                    same = plans["child",*key] == plans["masked",*key]
                tools = first_tools(r)
                writer.writerow([arm,f'Q{key[0]:02}',key[1],r["status"],r["pass"],"/".join(tools),
                                 set(tools)=={"query_data"},same,len(r["cards"]),
                                 sum((c.get("table") or {}).get("row_count",0) for c in r["cards"]),
                                 len(r["reads"]),len(r["logs"]),
                                 *(sum(l.get(k,0) for l in r["logs"]) for k in ("pin","hit","out")),r["ms"]])


if __name__ == "__main__":
    parser=ArgumentParser()
    for name in ("fixed","split","panel","out"):
        parser.add_argument("--"+name,type=Path,required=True)
    run(parser.parse_args())
