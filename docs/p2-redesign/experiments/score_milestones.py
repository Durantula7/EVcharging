"""Offline scoring of panel.py captures, including late provider errors. Never reads user sessions."""
from collections import Counter
from pathlib import Path
from statistics import median
from types import SimpleNamespace
import argparse
import json
import math

import gold


def references(db):
    truth, loads = gold.references(db)
    # Independent of the online responses. The new fixture provides different
    # blind and rolling predictions. Keep the pre-change gold.py intact.
    rows = list(db.execute("""SELECT veh_count FROM dws_panel JOIN dim_grid USING(grid_id)
        WHERE district='杨浦区' AND street='长海路街道' AND date=? AND slot=73
        AND charge_load_kw IS NOT NULL""", (gold.DAY,)))
    value = sum((73*5 + v*2) % 160 + 21 for v, in rows)
    truth[24].update(predicted_kw=value, error_kw=value-loads[73])
    return truth, loads


def check(r, truth, loads):
    n = r["n"]
    log = r["logs"]
    failed = [l["error"] for l in log if l.get("error")]
    result = dict(n=n, rep=r["rep"], status=r.get("status","error"), attempts=len(log),
                  reads=len(r.get("reads",[])), ms=r["ms"], provider_errors=failed)
    if r["group"] != "C":
        return result
    cards = [SimpleNamespace(**{**x, "table":SimpleNamespace(**x["table"]) if x.get("table") else None})
             for x in r.get("cards", [])]
    if n == 29:
        # Concurrent completion order is not task order.
        cards.sort(key=lambda x: x.window.get("date",""), reverse=True)
    body = r.get("answer","")
    turn = SimpleNamespace(outputs=cards, status=result["status"], answer=body, unmet=r.get("unmet", []))
    record = dict(n=n, reads=r.get("reads",[]), stages=(r.get("usage") or {}).get("stages",[]),
                  control=None, main_draft=None, saved_conditions=[{} for x in cards])
    try:
        gold.grade(turn,record,truth[n],loads)
        tests = record["checks"]
    except (KeyError,TypeError, IndexError, AttributeError):
        tests = {"insufficient_receipt":False}
    if n in (1,2):
        tests["tie"] = "并列" in body and str(truth[n]["tied_slots"]) in body
        tests["visible"] = all(w in body for w in ("最高","最低")) and all(
            str(truth[n][k]) in body.replace(",","") for k in ("total","min","max"))
    if n == 23:
        tests["fixed_window"] = bool(cards and cards[0].window.get("slot") == 73)
    if n in (24,25):
        tests["visible"] = all(str(round(truth[n][k])) in body.replace(",","")
                               for k in ("predicted_kw","actual_kw","error_kw"))
    if n == 28:
        tests["visible"] = all(row["grid_id"] in body for row in truth[n]["top3"])
    if n == 30:
        tests["tie"] = "并列" in body and all(str(v) in body for v in truth[n]["tied_years"])
    result.update(card_checks=tests, passed=bool(not failed and all(tests.values())))
    return result


def run(path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    assert len(set((r["group"],r["n"],r["rep"]) for r in rows)) == len(rows)
    p = gold.SamplePorts()
    truth, loads = references(p.db)
    p.db.close()
    report = {}
    for group in sorted({r["group"] for r in rows}):
        subset = [r for r in rows if r["group"] == group]
        records = sorted((check(r,truth,loads) for r in subset),key=lambda r:(r["n"], r["rep"]))
        logs = [x for r in subset for x in r["logs"]]
        lat = sorted(r["ms"] for r in subset)
        pin,hit,out = (sum(x.get(k,0) for x in logs) for k in ("pin","hit","out"))
        summary = dict(n=len(subset), attempts=len(logs), errors=sum(bool(x.get("error")) for x in logs),
                       turns_with_error=sum(bool(r["provider_errors"]) for r in records),
                       models=sorted({x["model"] for x in logs if x.get("model")}),
                       p50_ms=median(lat), p95_ms=lat[math.ceil(len(lat)*.95)-1],
                       input=pin, output=out, hit=hit, estimated=round(((pin-hit)*9+hit*.30+out*27)/1e6,4))
        if group == "C":
            summary.update(status=Counter(r["status"] for r in records),
                           passed=sum(r["passed"] for r in records),
                           failed=Counter(r["n"] for r in records if not r["passed"]))
        report[group] = dict(summary=summary,records=records)
        print(group,summary)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("inputs",type=Path,nargs="+")
    parser.add_argument("--out",type=Path,required=True)
    args = parser.parse_args()
    data = {file.stem:run(file) for file in args.inputs}
    with args.out.open("x", encoding="utf8") as file:
        json.dump(data,file,ensure_ascii=False,indent=2)
