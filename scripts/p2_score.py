"""Verify the fixed synthetic panel in p2_acceptance.py. No database or model is contacted."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

PANEL = ("B01", "T01", "X03", "O01", "O02", "O03", "O04", "E02")


def score(record):
    case = record["case"]
    data = record["data"]
    answer = data["answer"]
    ports = [c["port"] for c in record["calls"]]
    cards = data["outputs"]
    facts = [o["facts"] for o in cards if o["status"] == "ok"]
    changes = [f["change_pct"] for f in facts if "change_pct" in f]
    ok = data["status"] == "answered"
    partial = data["status"] == "partial" and bool(data["unmet"])
    usage = data["usage"]
    if (not usage["calls"] or usage["reads"] != len(ports) or record["cache_refresh"]
            or "未使用模型" in answer or record.get("error")):
        return False
    if case == "B01":
        return (ok and ports == ["mysql"] and "250" in answer and len(cards) == 1
                and cards[0]["table"]["rows"] == [{"pile_count":250}])
    if case == "T01":
        return ok and not cards and not ports and "需求" in answer
    if case == "E02":
        return (not facts and ports == ["hbase"] and data["status"] in {"failed","boundary"}
                and ("超时" in answer or "不可用" in answer))
    if case == "X03":
        return (partial and sorted(ports) == ["forecast","hive","realtime"]
                and changes == [-4.04] and "预测" in answer and "超时" in answer)
    if case == "O01":
        return (ok and ports == ["realtime","hive","hive"] and changes == [-4.04,1.56]
                and facts[-1].get("common_count") == 34 and "4.04" in answer and "1.56" in answer)
    if case == "O02":
        return (ok and ports == ["realtime","hive"] and changes == [1.56]
                and facts[0].get("same_keys") is True)
    if case == "O03":
        return (ok and ports == ["realtime","hive"] and changes == [-4.04]
                and facts[0].get("same_keys") is False and "4.04" in answer)
    if case == "O04":
        return (partial and ports == ["realtime","hive","hive"] and changes == [-4.04]
                and "共同" in answer and ("超时" in answer or "不可用" in answer))
    raise ValueError(f"本脚本未定义该题的独立判据 {case}")


def report(path: Path, expected=PANEL):
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if sorted(r["case"] for r in records) != sorted(expected):
        raise ValueError(f"{path.name} 存在缺题或重复记录")
    checks = {r["case"]: bool(score(r)) for r in records}

    def percentile(key, fraction):
        values = sorted(r[key] for r in records if r[key] is not None)
        return values[math.ceil(len(values)*fraction)-1] if values else None

    return dict(
        file=path.name, passed=sum(checks.values()), total=len(records), checks=checks,
        calls=sum(r["usage"]["calls"] for r in records),
        reported_tokens=sum(r["usage"]["tokens"] for r in records),
        reads=sum(r["usage"]["reads"] for r in records),
        first_ms=[percentile("first_ms", p) for p in (.50,.95)],
        final_ms=[percentile("ms", p) for p in (.50,.95)],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--cases", nargs="+", choices=PANEL, default=PANEL)
    args = parser.parse_args()
    reports = [report(path,args.cases) for path in args.files]
    print(json.dumps(reports, ensure_ascii=False, indent=2))
    raise SystemExit(any(item["passed"] < item["total"] for item in reports))
