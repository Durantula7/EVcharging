"""Audit a local M1 report. No network, DB, credentials or model calls.

The assertions exercise the published September snapshot. They are independent
of the runtime, and provide spot checks rather than a release signature.
"""
import argparse
import csv
import json
from pathlib import Path
import re

from turns import CASES, ROOT

HEADER = ("批次","场景","轮","问题","配置模型","HTTP","终态","已落会话","模型调用","tokens","毫秒","数据读取",
          "卡片","证据通道","图形及行数","模型故障","答复摘要","核验提示")


def inspect(name):
    if not re.fullmatch(r"[a-z0-9_-]+", name):
        raise ValueError("invalid run name")
    with (ROOT/"tmp"/f"m1-{name}.jsonl").open(encoding="utf8") as src:
        reports = [json.loads(line) for line in src if line.strip()]
    by_step = {(r["case"],r["step"]):r for r in reports}
    assert len(reports) == len(by_step)
    expected = {(case,i) for case,texts in CASES.items() for i in range(1,len(texts)+1)}
    missing = sorted(expected - by_step.keys())
    print(name,"requests",len(reports),"missing",len(missing))
    for row in reports:
        case, step, data = row["case"], row["step"], row["data"]
        key = case+"."+str(step)
        u = data.get("usage",{})
        reads = u.get("reads",0)
        cards = data.get("outputs",[])
        answer = data.get("answer","")
        facts = [c.get("facts",{}) for c in cards]
        error = row.get("error") or {}
        status = data.get("status") or error.get("code")
        notes = []

        def check(ok,what):
            if not ok:
                notes.append(what)

        def contains(*parts):
            for part in parts:
                check(part in answer, "缺少 "+part)

        check(CASES[case][step-1] == row["question"],"问句变化")
        if key == "A9.3":
            check(row["http"]==409 and status=="PAUSE_EXPIRED","澄清重复提交")
        else:
            check(row["http"]==200 and row["persisted"],"HTTP 或会话持久化")
            if key in ("B2.1","B3.1"):
                check(all(e.get("expected_source")=="hive" for c in cards for e in c["evidence"]),"指定源错配")
                check((reads==0 and status=="failed" and "hive" in answer.lower())
                      or (reads==1 and status=="answered" and "20,832,904" in answer),"Hive 实际状态")
            elif case=="E3" and status=="boundary":
                check(reads==1 and "73" in answer and "未" in answer,"实时未发布")
                notes.append("未到指定窗，需另验已到达")
            elif key in ("A7.1","A9.1"):
                check(status=="clarify" and data.get("clarify"),"扩大范围需确认")
            else:
                check(status=="answered" and not data["unmet"],"终态或缺项")
                check(all(c["status"]=="ok" for c in cards),"仍有错误卡")
                if key not in ("A6.1","A5r.2"):
                    check(bool(cards),"缺少证据卡")

        if key in ("A1.1","B1.1","A2.1","A4.1","A8.1","A8.2"):
            contains("4,777","5,526.20","13.56%","缺测")
            check(reads==int(key!="A8.2"),"重复读或漏读")
        if key=="A2.2":
            contains("浦东新区","22,408.80","33,885.78")
        if case=="A3":
            contains(["70,058.35","41,174.03","70,192.03"][step-1])
            check(len(cards)==1 and cards[0]["table"]["row_count"]==3,"榜单行数")
        if key in ("A4.2","A5.1","A5r.1","E4.1","E5.1"):
            check(reads==(2 if case.startswith("A") else 1) and facts
                  and facts[0].get("data_freshness",{}).get("channel")=="realtime","未读取实时通道")
        if key=="A5.2":
            check(reads==1 and facts and facts[0].get("common_only"),"共同样本与补读")
        if key in ("A5r.2","A6.1","A8.2"):
            check(not reads and not u.get("calls"),"本应不读不调模型")
        if key=="A8.2":
            check(facts and facts[0].get("reused_from",{}).get("result_id")
                  ==by_step[(case,1)]["data"]["primary_result_id"],"缺少复用关系")
        if key in ("B2.2","B5.1"):
            contains("20,832,904")
        if key in ("C1.1","D3.2","C2.1"):
            contains(*(("139,209,436","414,678","73,211","18:00","02:30","2026-09-01 至 2026-09-07")
                       if case=="C2" else ("20,761,632","412,834","107,144","17:45","04:00")))
            check(len(cards)==3, "缺少总量或峰谷卡")
            if "read_log" not in data:
                check(reads==3, "旧版三次独立读取异常")
            else:
                ledger = data["read_log"]
                check(reads==len(ledger)==1, "同范围汇总应只读一次")
                if ledger:
                    read = ledger[0]
                    check(read["status"]=="ok" and read["row_count"]==2 and read["cache_hits"]==2,
                          "峰谷行数或共享读取次数异常")
                    check(all(any(t.get("read_id")==read["read_id"] for t in c["trace"]) for c in cards),
                          "三张结果卡未关联同一物理读取")
                specs = [(c.get("semantic") or {}).get("query_spec") or {} for c in cards]
                check({(s.get("intent"),s.get("direction")) for s in specs} ==
                      {("aggregate",None),("ranking","ASC"),("ranking","DESC")}, "峰谷方向或合计不符")
                windows = 672 if case=="C2" else 96
                for card in cards:
                    coverage = (card.get("evidence") or [{}])[0].get("coverage") or {}
                    check(coverage.get("observed_windows")==coverage.get("expected_windows")==windows,
                          "有效窗口不足")
            for c in cards:
                t = c.get("table") or {}
                if t.get("rows") and t["rows"][0].get("slot"):
                    ref = t["rows"][0]
                    check(all(ref[k]==(c.get("link") or {}).get(k) for k in ("date","slot") if k in ref),"跳转与榜首不符")
        if key in ("C4.1","C5.1","C5.2","F5.1"):
            curve = key in ("C5.2","F5.1")
            check(len(cards)==1 and cards[0]["chart_type"]==("line" if curve else "bar_horizontal")
                  and cards[0]["table"]["row_count"]==(96 if curve else 10),"图形或行数")
        if key=="C4.1":
            check(answer.startswith("2026-09-01 至 2026-09-07"),"区间标题")
        if key=="C5.2":
            check(not ("无缺测" in answer and not facts[0].get("complete_coverage")),"无网格证据却声称无缺测")
        values = {"C3.1":["13,923.10","01:45"],"C3b.1":["245,745.90","18:15"],
                  "C3c.1":["61,436.48","18:15"],"C4.1":["414,678"],"C5.1":["51,137.65"],
                  "C5.2":["204,550.60","17:45"],"C6.1":["233"],"C8.1":["184,043.22","206,474.23","10,519","3.12%"],
                  "D1.1":["浦东新区","17,754"],"D2.1":["20,761,632"],"D3.1":["20,761,632"],
                  "E1.1":["29,803.10"],"E2.1":["333,959"],"F1.1":["5,980.37","6,574.63","1,203.37"],
                  "F2.1":["5,934.15","6,523.82","1,157.15"],"F3.3":["26,530.93"],"F3b.2":["26,325.91"],
                  "F8.1":["201,916.41","239,900.35"],"G2.1":["56,708"],"H1.1":["41,174.03"],
                  "H3.1":["3.08%"],"H3b.1":["412,834"]}
        contains(*values.get(key,[]))
        if case in ("C7","C7ge"):
            check(cards and (cards[0].get("semantic") or {}).get("query_spec",{}).get("op")
                  == (">" if key=="C7.1" else ">="),"比较符")
        if case in ("C6","C7","H3","H3b","D2","G2"):
            check(not any(c.get("map_spec") for c in cards),"误配地图")
        if case.startswith("F"):
            mode = "rolling" if key in ("F1.1","F3.2","F3.3","F8.1") else "blind"
            check(len(cards)==1 and (cards[0].get("link") or {}).get("experiment")==mode
                  and facts[0].get("forecast_context",{}).get("experiment")==mode,"预测模式或跳转")
        if case=="F4":
            check(facts and (facts[0].get("overload_count"),facts[0].get("queue_count"))==(0,1),"风险计数")
        if case=="H2":
            contains("桃浦镇","495,763.03")
        if notes:
            print(key,*notes)
        yield [name, case, step, row["question"], row.get("model") or "未启用", row["http"],status,
               int(row["persisted"]),u.get("calls",0),u.get("tokens",0),row["ms"],reads,len(cards),
               "/".join(str(f.get("data_freshness",{}).get("channel","-")) for f in facts),
               "/".join(f"{c['chart_type']}({(c.get('table') or {}).get('row_count',0)})" for c in cards),
               "/".join(f["kind"] for f in u.get("failures",[])),
               re.sub(r"[a-f0-9]{32}", "[批次]", " ".join(answer.split())[:300]),
               "、".join(notes)]


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("runs", nargs="+")
    cli.add_argument("--csv",type=Path)
    args = cli.parse_args()
    result = [row for name in args.runs for row in inspect(name)]
    if args.csv:
        with args.csv.open("x", encoding="utf-8-sig",newline="") as out:
            writer=csv.writer(out)
            writer.writerow(HEADER)
            writer.writerows([["'"+v if isinstance(v,str) and v.startswith(("=","+","-","@")) else v
                               for v in row] for row in result])
