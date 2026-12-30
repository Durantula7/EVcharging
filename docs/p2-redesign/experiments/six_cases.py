"""Reproduce six decisions on one question. No network, shared DB, or application edits.

From the repository root, use Python from the project environment
    python -B docs/p2-redesign/experiments/six_cases.py
    python -B docs/p2-redesign/experiments/six_cases.py --write

The default compares with the saved artifact. --write refreshes it after all checks.
These are characterization tests for 0251466. Passing reproduces known defects.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3] / "backend"))

from app.agents.conversation import turn
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store, reset_chat_history_store
from app.schemas.chat import ChatTurnRequest

QUESTION = "9月1日到9月7日，全市车流量总量是多少？最高和最低时段分别是什么时候？"
INTERVAL = ["2026-09-01", "2026-09-07"]
GOALS = {"total": "全市车流量总量", "max": "全市车流量最高时段", "min": "全市车流量最低时段"}
TITLES = {
    1: "三项均查对，正文覆盖三项",
    2: "最低误用降序，按实际可见卡回答",
    3: "声明三项，只查总量与最高",
    4: "省略 requirements，只查总量与最高",
    5: "三条查询参数正确，最低项 checks 为字符串列表",
    6: "三项均查对，引用三卡，正文漏最低",
}


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def prepare_fixture(ports):
    # Stock SamplePorts has constant citywide traffic. Only vary one grid in
    # this process's SQLite copy before returning it to read-only mode.
    db = ports.db
    check(all(not r["file"] for r in db.execute("PRAGMA database_list")), "expected in-memory SQLite")
    db.execute("PRAGMA query_only=OFF")
    with db:
        db.execute("""UPDATE dws_panel SET veh_count = CASE
            WHEN date='2026-09-04' AND slot=73 THEN 1000
            WHEN date='2026-09-05' AND slot=11 THEN 0 ELSE 100 END
            WHERE grid_id='100_122'""")
    db.execute("PRAGMA query_only=ON")
    # Independent arithmetic from raw rows, outside the Agent's read budget.
    values = Counter()
    for day, slot, count in db.execute("SELECT date, slot, veh_count FROM dws_panel"):
        if INTERVAL[0] <= day <= INTERVAL[1]:
            values[day, slot] += count
    check(len(values) == 7 * 96, "incomplete sample")
    truth = {"total": {"veh_count": sum(values.values())}}
    for key, choose in (("max", max), ("min", min)):
        day, slot = choose(values, key=values.get)
        value = values[day, slot]
        check(list(values.values()).count(value) == 1, "extremum is tied")
        truth[key] = {"date": day, "slot": slot, "veh_count": value}
    check(truth["max"]["veh_count"] > truth["min"]["veh_count"], "flat sample")
    return truth


def decisions(n):
    args = {"objective": "9月1日至7日全市车流量总量和最高、最低时段",
            "scope": {"date_range": INTERVAL}}
    if n != 4:
        args["requirements"] = [{"id": k, "text": v} for k, v in GOALS.items()]
    calls = []
    for key in GOALS:
        if n in (3, 4) and key == "min":
            continue
        spec = {"metric": "veh_count", "intent": "aggregate"}
        if key != "total":
            spec.update(intent="ranking", group_by=["date", "slot"], top_n=1,
                        direction="DESC" if key == "max" or n == 2 else "ASC")
        call = {"tool": "query_standard_metric", "arguments": spec}
        if n != 4:
            kind = "metric" if key == "total" else "ranking"
            call["checks"] = [{"id": key, "kind": kind, "field": "veh_count"}]
        if n == 5 and key == "min":
            call["checks"] = ["查最低时段"]
        calls.append(call)
    return {"action": "call", "calls": [{"tool": "query_data", "arguments": args}]}, {"calls": calls}


def covered(text, truth):
    """Check these controlled sentences against independent times AND counts."""
    text = text.replace(",", "")
    result = []
    for key, row in truth.items():
        if key == "total":
            if "合计" in text and str(row["veh_count"]) in text:
                result.append(key)
            continue
        hour, minute = divmod((row["slot"] - 1) * 15, 60)
        stamp = f"{row['date']} {hour:02d}:{minute:02d}"
        label = "最高" if key == "max" else "最低"
        if any(label in line and stamp in line and str(row["veh_count"]) in line
               for line in text.splitlines()):
            result.append(key)
    return result


async def run_case(n, ports, truth):
    ports.calls.clear()
    main_call, plan = decisions(n)
    proposed = {}
    receipts = []
    original = turn.run_data

    async def observe(*args, **kwargs):
        # Pass through unchanged. Capture logical receipts before card deduplication.
        actual = await original(*args, **kwargs)
        receipts.extend(deepcopy(actual))
        return actual

    async def decide(system, payload, purpose):
        if purpose == "data_plan":
            return deepcopy(plan)
        check(purpose == "main", purpose)
        seen = payload["observations"]
        if not seen:
            return deepcopy(main_call)
        ok = [c for c in seen if c["status"] in ("ok", "partial")]
        # D6 changes ONLY the body, keeping references identical to D1.
        body = ok[:2] if n == 6 else ok
        answer = "\n".join(c["answer"] for c in body) or seen[0]["answer"]
        proposed.update(action="answer", answer=answer, refs=[c["result_id"] for c in ok])
        return deepcopy(proposed)

    agent = AgentOrchestrator(ports=ports, llm_client=LLMClient(), decide=decide,
                              settings=AgentSettings(_env_file=None, llm_enabled=False))
    req = ChatTurnRequest(contract_version=2, session_id=f"six-cases-{n}", message=QUESTION)
    with patch.object(turn, "run_data", observe):
        data = (await agent.handle_turn(req)).data
    check(data.usage.stages == ["main", "data_plan", "main"], data.usage)
    check(data.usage.reads == len(ports.calls), data.usage)
    # Stable aliases preserve the joins between receipts, requirements and cards.
    ev = {r["evidence_id"]: f"E{i}" for i, r in enumerate(receipts, 1)}
    cards = {o.result_id: f"R{i}" for i, o in enumerate(data.outputs, 1)}
    proposed["refs"] = [cards[r] for r in proposed["refs"]]
    ledger = deepcopy(data.outputs[0].facts.get("requirements", []))
    check(all(o.facts.get("requirements", []) == ledger for o in data.outputs), "ledger mismatch")
    for item in ledger:
        item["evidence_ids"] = [ev[e] for e in item["evidence_ids"]]
    logical = [{"id": ev[r["evidence_id"]], "status": r["status"], "rows": r["rows"],
                "direction": ((r.get("semantic") or {}).get("query_spec") or {}).get("direction"),
                "error_code": r.get("error_code")} for r in receipts]
    outputs = [{"id": cards[o.result_id], "status": o.status, "answer": o.answer,
                "evidence_ids": [ev[e] for e in o.evidence_ids]} for o in data.outputs]
    visible = {e for c in outputs for e in c["evidence_ids"]}
    unlinked = [e for item in ledger for e in item["evidence_ids"] if e not in visible]
    checks = {
        "status": data.status, "reads": data.usage.reads,
        "card_statuses": [o.status for o in data.outputs],
        "ledger": {item["id"]: item["state"] for item in ledger},
        "body_covers": covered(data.answer, truth),
        "receipt_values_match": [next((k for k, row in truth.items() if r["rows"] == [row]), None)
                                 for r in logical],
        "unlinked_ledger_evidence": unlinked,
    }
    all_met = dict.fromkeys(GOALS, "met")
    expected = {
        "status": {3: "partial", 5: "boundary"}.get(n, "answered"),
        "reads": {1: 3, 5: 0, 6: 3}.get(n, 2),
        "card_statuses": {1: ["ok"] * 3, 3: ["partial"] * 2, 5: ["insufficient"],
                          6: ["ok"] * 3}.get(n, ["ok"] * 2),
        "ledger": {3: {**all_met, "min": "unmet"}, 4: {}, 5: dict.fromkeys(GOALS, "unmet")}.get(n, all_met),
        "body_covers": {1: list(GOALS), 5: []}.get(n, ["total", "max"]),
        "receipt_values_match": {1: list(GOALS), 2: ["total", "max", "max"], 5: [None],
                                 6: list(GOALS)}.get(n, ["total", "max"]),
        "unlinked_ledger_evidence": ["E3"] if n == 2 else [],
    }
    check(checks == expected, (n, checks, expected))
    check(bool(data.unmet) == (n in (3, 5)), data.unmet)
    # Check history via the application's own API, with the original IDs.
    # In D2 E3, the only purported evidence for min, was not persisted either.
    store = get_chat_history_store()
    missing = [alias for eid, alias in ev.items() if store.get_evidence(req.session_id, eid) is None]
    check(missing == unlinked, (n, "unpersisted receipts", missing))
    if n == 5:
        check(logical[0]["error_code"] == "INVALID_TASK", logical)
    if n == 6:
        check(proposed["refs"] == ["R1", "R2", "R3"], proposed)
    return {"id": f"D{n}", "scenario": TITLES[n], "fixed_main": main_call, "fixed_data_plan": plan,
            "fixed_final": proposed, "physical_sql": [{k: c[k] for k in ("port", "sql", "params")}
                                                     for c in ports.calls],
            "logical_receipts": logical, "requirements": ledger, "outputs": outputs,
            "answer": data.answer, "unmet": data.unmet, "verified_observations": checks}


async def experiment():
    check(os.environ.get("CHAT_HISTORY_DB_PATH") == ":memory:", "set up isolated chat history first")
    ports = SamplePorts()
    try:
        check(str(get_chat_history_store().db_path) == ":memory:", "unexpected history DB")
        truth = prepare_fixture(ports)
        cases = [await run_case(i, ports, truth) for i in TITLES]
        check(cases[0]["physical_sql"] == cases[5]["physical_sql"], "D1 vs D6 changed reads")
        check(cases[0]["outputs"] == cases[5]["outputs"], "D1 vs D6 changed evidence")
        check(cases[2]["physical_sql"] == cases[3]["physical_sql"], "D3 vs D4 changed reads")
        return {
            "question": QUESTION,
            "method": "主模型和数据模型由固定决策替代。run_data 只旁路记录回执。其余走实际编排、SQL 编译、授权、缓存、核验和会话保存。",
            "fixture": "SamplePorts 的 SQLite 内存副本，构造唯一高低点。mysql 是逻辑端口名。独立按原始行计算基准，基准读取不计入问答预算。",
            "interpretation": "断言检验现象可复现，包含已知错答。此实验不能估计真实模型的发生频率。",
            "oracle": truth, "cases": cases,
        }
    finally:
        ports.db.close()
        reset_chat_history_store()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="regenerate six_cases.json after assertions")
    opts = parser.parse_args()
    with patch.dict(os.environ, {"CHAT_HISTORY_DB_PATH": ":memory:", "LLM_ENABLED": "false"}):
        result = asyncio.run(experiment())
    target = HERE.with_suffix(".json")
    if opts.write:
        target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        check(result == json.loads(target.read_text(encoding="utf-8")), "snapshot mismatch")
    for case in result["cases"]:
        obs = case["verified_observations"]
        print(case["id"], obs["status"], "reads", obs["reads"], "body", obs["body_covers"])
