"""Independent unit audit of scalar grid counts. Never change the frozen scorer."""
import argparse
import csv
import json
from pathlib import Path
import re

from local_eval import gold, scorer


def check(row, expected):
    cards = [c for c in row.get("cards", []) if c.get("status") == "ok"]
    if len(cards) != 1:
        return False
    card, = cards
    table = card.get("table") or {}
    results = table.get("rows", [])
    measures = (card.get("semantic") or {}).get("metrics", [])
    value = re.compile(rf"(?<![\d.]){expected}\s*(?:个|格)(?![%％])")
    return (row["status"] == "answered" and not row.get("unmet") and not table.get("truncated")
            and len(results) == 1 and results[0].get("grid_count") == expected
            and any(m.get("key") == "grid_count" and m.get("unit") == "个" for m in measures)
            and all(value.search(text.replace(",", "")) for text in (card["answer"], row["answer"])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("inputs", nargs="+", type=Path)
    args = parser.parse_args()
    p = gold.SamplePorts()
    try:
        truth, loads = scorer.references(p.db)
    finally:
        p.db.close()
    with args.output.open("x", encoding="utf-8-sig", newline="") as fp:
        out = csv.writer(fp)
        out.writerow(["批次", "题", "轮", "旧评分", "单值和单位检查", "预期网格数", "首个数据计划", "终态", "正文"])
        for path in args.inputs:
            for r in map(json.loads, path.read_text(encoding="utf8").splitlines()):
                if r["group"] != "C" or set(truth[r["n"]]) != {"grid_count"}:
                    continue
                goal = truth[r["n"]]["grid_count"]
                original = scorer.check(r, truth, loads)["passed"]
                plan = next((l.get("reply") for l in r["logs"] if l["mode"] == "json"), "")
                out.writerow([path.stem, r["n"], r["rep"], original, check(r, goal),
                              goal, plan, r["status"], r.get("answer", "")])
