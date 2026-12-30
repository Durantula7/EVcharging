"""M1 deterministic controls. No LLM or disk history. --mysql explicitly opts into RO checks."""
import argparse
import asyncio
import json
from pathlib import Path

import gold
from app.agents.hive.mysql_ro import AgentPorts
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store


async def check_sample():
    """Retain original grade and independently recheck the changed blind fixture."""
    from score_milestones import references

    result = await gold.run()
    ports = gold.SamplePorts()
    try:
        truth, _ = references(ports.db)
    finally:
        ports.db.close()
    revised = []
    for record in result["cases"]:
        n = record["n"]
        checks = dict(record["checks"])
        if n == 24:
            row = record["cards"][0]["rows_preview"][0]
            checks["sample_values"] = gold.match(row, {k:v for k,v in truth[n].items() if k!="experiment"})
        if n == 23:
            checks["fixed_flow"] = (record["cards"][0]["window"].get("slot") == 73 and
                                    f"{truth[11][gold.FLOW]:,}" in record["answer"])
        if n == 29:
            checks["stored_scope"] = record.get("followup_state_ok") is True
        if n == 28:
            checks["all_grids"] = all(t["grid_id"] in record["answer"] for t in truth[n]["top3"])
        revised.append(dict(n=n, status=record["status"], checks=checks, passed=all(checks.values())))
    result["v2"] = revised
    result["summary"]["v2_failed"] = [r["n"] for r in revised if not r["passed"]]
    return result


async def check_mysql():
    from app.data_sources.mysql_repo import MySQLRepository
    settings = AgentSettings(llm_enabled=False)
    if settings.mysql_ro_password in ("", "CHANGE_ME"):
        settings.mysql_ro_password = MySQLRepository(readonly=True).settings.mysql_ro_password
    if settings.mysql_ro_user != "cpw_ro" or not settings.mysql_ro_password:
        raise RuntimeError("The project read-only account must be configured.")
    ports = AgentPorts(settings)
    assert str(get_chat_history_store().db_path) == ":memory:"
    output = []
    previous = {}
    for n in [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,18,22,23,24,25,26,28,29,30]:
        q = gold.CASES[n-1][0]
        call, plan = gold.inputs(n,q,previous[gold.PARENT[n]].primary_result_id if n in gold.PARENT else None)
        async def decide(system, payload, purpose):
            if purpose == "data_plan":
                return plan
            if purpose == "sql" and n == 30:
                return {"sql":gold.YEAR_SQL}
            assert purpose == "main"
            if not payload["observations"]:
                return {"action":"call","calls":[call]}
            ok = [c for c in payload["observations"] if c["status"] in ("ok","partial")]
            return {"action":"answer","answer":"\n".join(c["answer"] for c in ok) or "无可用结果",
                    "refs":[c["result_id"] for c in ok]}
        sid = f"m1-{(gold.prefix(n) or [n])[0]}"
        agent = gold.AgentOrchestrator(ports=ports,decide=decide,settings=settings,llm_client=gold.LLMClient(enabled=False))
        data = (await agent.handle_turn(gold.ChatTurnRequest(contract_version=2,session_id=sid,message=q))).data
        previous[n] = data
        print(n, data.status, data.usage.reads, data.answer[:170], flush=True)
        output.append({"n":n,"status":data.status,"answer":data.answer,"reads":data.usage.reads,
                       "outputs":[c.model_dump(mode="json", include={"status","facts","limitations","link","window","map_spec","answer","sql"}) for c in data.outputs]})
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mysql",action="store_true")
    parser.add_argument("--out",type=Path)
    args = parser.parse_args()
    if args.mysql:
        result = asyncio.run(check_mysql())
    else:
        result = asyncio.run(check_sample())
        print(result["summary"])
    if args.out:
        with args.out.open("x",encoding="utf8") as f:
            json.dump(result,f,ensure_ascii=False,indent=2,default=str)
