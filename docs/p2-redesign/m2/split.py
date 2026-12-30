"""Isolate each of two existing model roles on an in-memory fixture.

Only --online accesses the configured Flash API. No serving DB or previous chat.
Use one process for one experiment. Never import this harness into the app.
"""
import argparse
import asyncio
import json
import os
from copy import deepcopy
from pathlib import Path
import re
import sys
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "docs/p2-redesign/experiments"))
os.environ["CHAT_HISTORY_DB_PATH"] = ":memory:"
# The frozen offline control disables LLM_ENABLED at import.
enabled = os.environ.get("LLM_ENABLED")
import gold
import score_milestones as score
if enabled is None:
    os.environ.pop("LLM_ENABLED", None)
else:
    os.environ["LLM_ENABLED"] = enabled
from app.agents.conversation.delivery import metrics
from app.agents.conversation.model import Decisions
from app.agents.settings import get_agent_settings

# Short fixed delegations, no rubrics, expected answers or test IDs sent to provider.
# SQL, validated coordinates, observed_terms and the original user condition guard
# remain unchanged in both arms of the question-visibility intervention.
GOALS = {
    1: "汇总全市车流量并给出峰谷时段",
    3: "查询全市充电桩数量",
    7: "杨浦交通流量超过1000的网格计数",
    8: "统计杨浦充电量超过5000千瓦时的网格数",
    9: "统计杨浦负载率大于1%的网格数",
    10: "查询杨浦区充电负荷",
    11: "查询全市车流量和充电车辆数",
    29: "分别查询9月7日18时杨浦充电负荷和9月6日全市充电量",
}
MODEL = "deepseek-flash"
MAX_CALLS, MAX_TOKENS = 110, 420_000
FOLDER = ROOT / "tmp/m2"


def js(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)


def fixed(n, purpose, payload):
    """Use the reference *plan*, never inject correct numbers or replace an erroneous scope."""
    call, plan = deepcopy(gold.inputs(n, GOALS[n], None))
    call["arguments"].pop("requirements", None)
    if purpose == "main":
        seen = payload["observations"]
        if not seen:
            return dict(action="call", calls=[call])
        valid = [c for c in seen if c["status"] in ("ok", "partial")]
        return dict(action="answer", refs=[c["result_id"] for c in valid],
                    answer="\n".join(c["answer"] for c in (valid or seen)))
    if purpose != "data_plan":
        raise ValueError("The frozen subplan has no other model action")
    calls = plan.get("calls", [plan])
    for item in calls:
        item.pop("checks", None)
    # A live main may split the two requested metrics into separate delegations.
    # Never erase conflicting conditions. The production tool validates them.
    if n in (11, 29):
        scope = payload["conditions"]
        requested = metrics(payload["objective"])
        possible = []
        for item in calls:
            a = item["arguments"]
            if requested and a["metric"] not in requested:
                continue
            if any(a.get(k) and scope.get(k) and a[k] != scope[k] for k in ("date","district","slot")):
                continue
            possible.append(item)
        if not possible:
            return dict(tool="unsupported", arguments={"reason":"固定对照无法匹配此次委派"})
        calls = possible
    return calls[0] if len(calls)==1 else dict(calls=calls)


class Meter:
    def __init__(self, sdk):
        self.raw = sdk.chat.completions.create
        self.calls = self.tokens = 0
        self.stop = None
        self.logs = []

    async def send(self, **kw):
        if (self.stop or self.calls >= MAX_CALLS or self.tokens + 16_000 > MAX_TOKENS
                or kw["model"] != MODEL or kw.get("extra_body") != {"thinking":{"type":"disabled"}}):
            self.stop = "budget or parameters"
            raise RuntimeError(self.stop)
        item = dict(mode="function" if kw.get("tools") else "json")
        self.calls += 1
        self.logs.append(item)
        start = perf_counter()
        try:
            r = await self.raw(**kw)
            item.update(model=r.model, pin=r.usage.prompt_tokens, out=r.usage.completion_tokens,
                        hit=getattr(r.usage, "prompt_cache_hit_tokens", 0) or 0,
                        finish=r.choices[0].finish_reason)
            self.tokens += r.usage.total_tokens
            if r.model != MODEL:
                self.stop = "provider model changed"
            return r
        except BaseException as exc:
            item.update(error=type(exc).__name__, code=getattr(exc, "status_code", None))
            self.stop = "provider error"
            raise
        finally:
            item["ms"] = round((perf_counter()-start)*1000)


async def trial(client, meter, arm, n, rep, truth, loads):
    logs, decisions = [], []
    if meter:
        meter.logs = logs
    native = Decisions.__call__

    async def route(self, system, payload, purpose):
        active = ((arm == "main" and purpose == "main") or
                  (arm in ("child", "masked") and purpose != "main"))
        if active:
            if arm == "masked" and purpose == "data_plan":
                payload = {k:v for k,v in payload.items() if k != "question"}
            response = await native(self,system,payload,purpose)
        elif self.budget.reserve_model(purpose == "main"):
            response = fixed(n,purpose,payload)
        else:
            response = None
        decisions.append(dict(purpose=purpose, live=active, response=response))
        return response

    p = gold.SamplePorts()
    sid = f"m2split-{arm}-{n}-{rep}"
    q = gold.CASES[n-1][0]
    started = perf_counter()
    try:
        agent = gold.AgentOrchestrator(ports=p, llm_client=client, decide=fixed if not meter else None)
        with patch.object(Decisions, "__call__", route):
            d = (await agent.handle_turn(gold.ChatTurnRequest(contract_version=2, session_id=sid, message=q))).data
        reads = [dict(port=e["port"]) for e in p.calls]
        assert d.usage.reads == len(reads)
        row = dict(group="C", arm=arm, n=n, rep=rep, logs=logs, decisions=decisions,
                   ms=round((perf_counter()-started)*1000), status=d.status,
                   answer=d.answer, unmet=d.unmet, reads=reads, usage=d.usage.model_dump(),
                   cards=[c.model_dump(mode="json",include={"status","answer","facts","semantic","window",
                                                            "table","link","limitations"}) for c in d.outputs])
        row["grade"] = score.check(row,truth,loads)
        row["eligible"] = (not meter or bool(logs) and not meter.stop and not d.usage.failures
                           and any(i["live"] and i["response"] for i in decisions))
        return row
    finally:
        p.db.close()


async def run(args):
    get_agent_settings.cache_clear()
    assert str(gold.get_chat_history_store().db_path) == ":memory:"
    client = gold.LLMClient.from_settings() if args.online else gold.LLMClient(enabled=False)
    if args.online and not (client.is_configured and client.model==MODEL and
                            client.base_url.rstrip("/") in {"https://api.deepseek.com","https://api.deepseek.com/v1"}):
        raise RuntimeError("Requires configured DeepSeek Flash")
    p = gold.SamplePorts()
    try:
        truth, loads = score.references(p.db)
    finally:
        p.db.close()
    FOLDER.mkdir(exist_ok=True,parents=True)
    sdk = client.get_async_client() if args.online else None
    meter = Meter(sdk) if sdk else None
    try:
        with (FOLDER / f"split-{args.name}.jsonl").open("x",encoding="utf8") as f, (
            patch.object(sdk.chat.completions,"create",meter.send) if sdk else nullcontext()
        ):
            for rep in range(1, 4 if sdk else 2):
                for index,n in enumerate(GOALS):
                    arms = ["child","masked"] if (index+rep)%2 else ["masked","child"]
                    arms.insert((index+rep)%3,"main")
                    for arm in (arms if sdk else ["fixed"]):
                        row = await trial(client,meter,arm,n,rep,truth,loads)
                        f.write(js(row)+"\n")
                        f.flush()
                        print(rep,n,arm,row["status"],row["grade"]["passed"],
                              meter.calls if meter else 0, meter.tokens if meter else 0, flush=True)
                        if meter and meter.stop:
                            raise SystemExit("Incomplete run: "+meter.stop)
    finally:
        if sdk:
            await sdk.close()


if __name__ == "__main__":
    from contextlib import nullcontext
    ap=argparse.ArgumentParser()
    ap.add_argument("--online",action="store_true")
    ap.add_argument("--name",required=True)
    options=ap.parse_args()
    if not re.fullmatch("[a-z0-9-]+", options.name):
        raise ValueError("Use a new lowercase run name")
    asyncio.run(run(options))
