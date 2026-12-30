"""Check independent signed evidence for the two release gates. Does not run production jobs."""
import argparse
import csv
from collections import Counter
from pathlib import Path

MATRIX = Path(__file__).resolve().parents[2] / "p2-react" / "融合回归验收矩阵.md"
FIELDS = ("id","gate","priority","criteria","status","environment","evidence","reviewer")


def cases():
    section = 0
    results = {}
    for line in MATRIX.read_text(encoding="utf8").splitlines():
        if line.startswith("## "):
            section = int(line.split()[1].rstrip("."))
        if not line.startswith("| "):
            continue
        parts = [s.strip() for s in line.split("|")[1:-1]]
        if parts[0] == "编号" or (section == 5 and not parts[0].startswith("X")):
            continue
        for name in parts[0].split("、"):
            ident = ("","SMOKE-","REG-","REV-","AUTO-","")[section] + name
            gate = "M2" if name in {"X03","X04","X05","X09","X10"} else "M1"
            keys = [ident+"-BE",ident+"-FE"] if ident in {"REV-E4","REV-F1"} else [ident]
            for key in keys:
                assert key not in results
                results[key] = (gate,parts[1] if section==2 else "",parts[-1])
    assert sum(k.startswith("REG-") for k in results)==62
    assert sum(row[1]=="P0" for row in results.values())==39
    for prefix,count in (("SMOKE-",10),("AUTO-",18),("REV-",33),("X",10)):
        assert sum(k.startswith(prefix) for k in results)==count
    for i,goal in enumerate(("三项均完整","反向排名不能证明最低","漏执行保留缺口","未声明需求仍检测漏项",
                            "辅助字段损坏不阻断三项","末答少一项补回或降为部分"),1):
        results[f"D{i}"] = ("M1","",goal)
    for key,goal in (("FLOW-1x","标准 96 窗逐格对账和恢复"),("FLOW-fast","压缩全程与故障恢复"),
                     ("ABLATION","单因素消融与同版本 30 题三轮"),("BLIND","15 题三轮双评审和争议裁定")):
        results[key] = ("M2","",goal)
    if Counter(row[0] for row in results.values()) != {"M1":134, "M2":9}:
        raise ValueError("Unexpected release matrix size")
    return results


def check(records, gate):
    expected = cases()
    seen = set()
    for item in records:
        key = item["id"]
        if key not in expected or key in seen:
            raise ValueError(f"Unknown or duplicate case {key}")
        if tuple(item[k] for k in ("gate","priority","criteria")) != expected[key]:
            raise ValueError(f"Changed gate or criteria for {key}")
        seen.add(key)
    signed = {r["id"] for r in records if r["status"]=="pass"
              and all(r[k].strip() for k in ("environment","evidence","reviewer"))}
    # The signed sheet cannot move a failed item out of the selected gate.
    required = {key for key,(level,_,_) in expected.items() if level=="M1" or gate=="M2"}
    return sorted(required - signed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    opts = parser.add_mutually_exclusive_group(required=True)
    opts.add_argument("--template",type=Path)
    opts.add_argument("--check",type=Path)
    parser.add_argument("--gate",choices=["M1","M2"],default="M1")
    args = parser.parse_args()
    if args.template:
        with args.template.open("x",encoding="utf-8-sig",newline="") as f:
            w = csv.writer(f)
            w.writerow(FIELDS)
            for key,row in cases().items():
                w.writerow((key,*row,"pending","","",""))
        print(Counter(x[0] for x in cases().values()))
    else:
        with args.check.open(encoding="utf-8-sig",newline="") as f:
            pending = check(list(csv.DictReader(f)), args.gate)
        print(args.gate,"unsigned",len(pending),", ".join(pending))
        raise SystemExit(bool(pending))
