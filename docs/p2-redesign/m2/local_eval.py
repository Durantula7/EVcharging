"""Local M2 controls and offline scoring. No external calls, no active sessions."""
from argparse import ArgumentParser
import asyncio
import csv
from collections import Counter
import json
from pathlib import Path
from random import SystemRandom
from statistics import median
import sys
from time import perf_counter

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/'experiments'))
import gold
import score_milestones as scorer
import panel

def validate(rows, groups, indices):
    expected = {(g, n, i) for g in groups for n in indices for i in range(1, 4)}
    actual = {(r["group"],r["n"],r["rep"]) for r in rows}
    if actual != expected or len(actual) != len(rows):
        raise ValueError(f"Missing {expected-actual}, extra {actual-expected} or duplicated records")

def stats(rows):
    lengths = sorted(r["ms"] for r in rows)
    events = [l for r in rows for l in r["logs"]]
    print("turns/calls/errors", len(rows),len(events),sum(bool(e.get("error")) for e in events),
          "pin/hit/out", *(sum(e.get(k,0) for e in events) for k in ("pin","hit","out")),
          "p50/p95",median(lengths),lengths[(len(lengths)*95+99)//100-1],
          "status", dict(Counter(r.get("status","-") for r in rows)),
          "ports", dict(Counter(read['port'] for r in rows for read in r.get('reads',[]))),
          "models",set(e.get("model") for e in events))

async def controls(out):
    if str(gold.get_chat_history_store().db_path) != ":memory:":
        raise RuntimeError("Only in-memory history is permitted")
    with out.open("x",encoding="utf8") as f:
        for rep in range(1,4):
            p,prev = gold.SamplePorts(),{}
            try:
                for n in panel.LOCAL:
                    start = perf_counter()
                    data,record = await gold.ask(n,p,prev)
                    # Synthetic decisions are not external model invocations.
                    r = dict(group="D", n=n, rep=rep, status=data.status, logs=[], reads=record["reads"],
                             usage={"stages":record["stages"]}, ms=round(1000*(perf_counter()-start)),
                             cards=[c.model_dump(mode="json") for c in data.outputs],
                             answer=data.answer,unmet=data.unmet)
                    f.write(panel.js(r)+"\n")
            finally:
                p.db.close()
                gold.reset_chat_history_store()

def anonymize(rows,out):
    validate(rows,"C",panel.LOCAL_HOLDOUT)
    # Randomize whole sessions. Keep turn order and operational evidence.
    import holdout
    chains={}
    for r in rows:
        n=r["n"]
        while n in holdout.PARENT:
            n=holdout.PARENT[n]
        chains.setdefault((n,r["rep"]),[]).append(r)
    keys=list(chains)
    SystemRandom().shuffle(keys)
    with out.open("x",encoding="utf8") as f, out.with_suffix(".key").open("x",encoding="utf8") as key:
        for pos,k in enumerate(keys,1):
            for r in sorted(chains[k],key=lambda r:r['n']):
                ref=f"S{pos:02}-H{r['n']:02}"
                answer=dict(id=ref,question=holdout.CASES[r["n"]-1][0],status=r.get("status"),
                            answer=r.get("answer"),missing=r.get("unmet"),
                            reads=[{k:v for k,v in read.items() if k!="at"} for read in r.get("reads",[])],
                            results=[{"window":c["window"],"spec":(c.get("semantic") or {}).get("query_spec"),
                                      "rows":(c.get("table") or {}).get("rows",[])[:10],
                                      "answer":c["answer"],"status":c["status"]} for c in r.get("cards",[])])
                f.write(panel.js(answer)+"\n")
                key.write(f"{ref},{r['rep']}\n")

def score(rows,out):
    groups = sorted(set(r['group'] for r in rows))
    validate(rows,groups,panel.LOCAL)
    p=gold.SamplePorts()
    try:
        truth,loads=scorer.references(p.db)
    finally:
        p.db.close()
    with out.open("x",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["组","原题号","轮","终态","模型请求","输入","命中","输出","毫秒","读数","原评分不符项","模型调用失败","正文或语义目标"])
        for g in groups:
            group=[r for r in rows if r["group"]==g]
            print(g,end=" ")
            stats(group)
            fails=[]
            for r in sorted(group,key=lambda r:(r["n"],r["rep"])):
                logs=r["logs"]
                if g in ("C","D"):
                    checked=scorer.check({**r,"group":"C"},truth,loads)
                    negative=" ".join(k for k,v in checked["card_checks"].items() if not v)
                    if not checked["passed"]:
                        fails.append((r["n"],r["rep"],negative))
                    body=r.get("answer","")
                else:
                    negative="待语义复核"
                    body=logs[-1].get("reply","") if logs else ""
                text=" ".join(str(body).split())
                w.writerow([g,r["n"],r["rep"],r.get("status",""),len(logs),
                            *(sum(l.get(k,0) for l in logs) for k in ("pin","hit","out")),
                            r["ms"],len(r.get("reads",[])),negative,
                            " ".join(l.get("error","") for l in logs).strip(),
                            "'"+text if text.startswith(("=","@","-","+")) else text])
            if g in ("C","D"):
                print(g,"legacy checks",len(group)-len(fails),fails)

if __name__=="__main__":
    parser = ArgumentParser()
    parser.add_argument("action",choices=("control","blind","score"))
    parser.add_argument("out",type=Path)
    parser.add_argument("inputs",type=Path,nargs="*")
    args=parser.parse_args()
    if args.action=="control":
        asyncio.run(controls(args.out))
    else:
        rows=[json.loads(l) for f in args.inputs for l in f.read_text(encoding="utf8").splitlines() if l.strip()]
        if args.action=="blind":
            stats(rows)
            anonymize(rows,args.out)
        else:
            score(rows,args.out)
