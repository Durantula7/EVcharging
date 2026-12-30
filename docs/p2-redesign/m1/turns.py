"""Run original chat scenarios through the real ASGI router. Isolated in-memory session store.
No LLM traffic by default. Keep full business responses in a local ignored tmp/ file only.
"""
import argparse
import asyncio
import json
from contextvars import ContextVar
import os
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))
A1 = "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？"
LIVE = "长海路街道最新负荷比前五天同期怎样？"
DIAG = "杨浦区 2026-09-07 傍晚负荷为什么偏低？"
PD = "那浦东新区呢"
TRAFFIC = "9月1日全市车流量的总量"
B3 = "用hive查询" + TRAFFIC
C1 = "2026-09-07 全市车流量的总量与最高/最低时段"
WEEK = "9月1日到9月7日全市"
SLOT = "2026-09-07 18:00 "
PRED = "杨浦区长海路街道 " + SLOT + "的"
F2 = PRED + "整日盲测预测负荷是多少？"
CASES = {
    "A1":[A1], "A2":[A1, PD], "A3":["2026-09-07 杨浦区充电量前 3 的街道", PD,"那全市呢"],
    "A4":[A1, LIVE], "A5":[LIVE,"需要"], "A5r":[LIVE,"不用"], "A6":["需要"],
    "A7":[DIAG], "A8":[A1,A1], "A9":[DIAG,"@city","@city"],
    "B1":["长海路街道2026-09-07 18点负荷较前5天同时段高还是低"],
    "B2":["用 hive 查询 "+TRAFFIC, TRAFFIC], "B3":[B3], "B5":[TRAFFIC],
    "C1":[C1], "C2":[WEEK+"车流量的总量与最高或最低时段"],
    "C3":[WEEK+"充电负荷最低的时段"], "C3b":[WEEK+"充电负荷最高的时段"], "C3c":[WEEK+"充电量最高的时段"],
    "C4":[WEEK+"车流量最高的10个时段"], "C5":["2026-09-07 全市充电量最高的10个时段","2026-09-07 全市充电负荷曲线"],
    "C6":["2026年9月1日至9月7日杨浦区负载率超过1%的网格有几个"],
    "C7":["2026-09-07 全市负载率"+op+"1%的网格有几个" for op in ("超过","不低于","≥")],
    "C7ge":["2026-09-07 全市负载率≥1%的网格有几个"],
    "C8":["9月7日傍晚负荷为何异常？"],
    "D1":["上海市各行政区充电桩数量最多的是哪个区？"], "D2":["2026-09-07 全市车流量是多少？"],
    "D3":["2026-09-07 全市车流量的总量",C1],
    "E1":["杨浦区 "+SLOT+"的历史充电负荷是多少？"],"E2":[SLOT+"的历史车流量是多少？"],
    "E3":[SLOT+"的实时车流量是多少？"],"E4":["长海路街道最新充电负荷是多少"],"E5":["长海路街道最新实时充电负荷是多少"],
    "F1":[PRED+"预测负荷是多少？"],"F2":[F2],"F3":[F2,"那15分钟滚动呢",PD],"F3b":[F2,PD],
    "F4":[PRED+"整日盲测有过载风险吗？"],"F5":["杨浦区长海路街道 2026-09-07 的整日盲测预测负荷曲线"],
    "F8":[SLOT+"全市预测负荷"],
    "G2":["全市有多少根充电桩？"],"H1":["2026-09-07 浦东新区充电量前5的街道"],"H2":[WEEK+"充电量前10的街道"],
    "H3":["9月1日到9月7日杨浦区日均负载率是多少？"],"H3b":["2026-09-07 全市车流量最高的时段"],
}


async def run(args):
    os.environ.update(CHAT_HISTORY_DB_PATH=":memory:", LLM_ENABLED=str(args.online).lower())
    selected = args.cases or CASES
    if args.local_sources:
        os.environ.update(HIVE_ENABLED="false", HBASE_ENABLED="false")
        # B2 and B3 explicitly request Hive. Do not count them as local checks.
        selected = [key for key in selected if key not in ("B2", "B3")]
        if not selected:
            raise ValueError("No eligible local scenarios")
    from app.main import create_app
    from app.agents.orchestrator import get_default_orchestrator
    from app.agents.storage import get_chat_history_store

    # Capture only public tool proposals for the test, never the conversation
    # prompt, model reasoning, access configuration, query text or API keys.
    from app.agents.conversation.model import Decisions
    proposals = ContextVar("proposals", default=None)
    original = Decisions.__call__

    async def watch(self, system, payload, purpose):
        reply = await original(self,system,payload,purpose)
        if isinstance(reply,dict) and purpose in ("data_plan","main"):
            for call in reply.get("calls") or [reply]:
                if not isinstance(call,dict) or not call.get("tool"):
                    continue
                args = call.get("arguments") or {}
                if isinstance(args,dict):
                    public = {k:v for k,v in args.items() if k in (
                        "scope","date_range","slot","date","window_mode","metric","intent","group_by",
                        "stats","direction","top_n","sample_policy","baseline_days","method","experiment")}
                    proposals.get().append({"tool":call["tool"], "fields":list(args), "params":public})
        return reply

    Decisions.__call__ = watch
    app = create_app()
    agent = get_default_orchestrator()
    settings = agent.settings
    if (settings.sample_sources or settings.mysql_ro_user != "cpw_ro"
            or str(get_chat_history_store().db_path) != ":memory:"):
        raise RuntimeError("Use the configured read-only ports and a temporary conversation store")
    agent.ports._execute_ro_sync("SELECT 1 AS ok")
    if args.local_sources:
        original_select = agent.ports.select

        async def mysql_only(engine, *params, **kwargs):
            if engine != "mysql":
                raise PermissionError("External sources excluded by local check")
            return await original_select(engine, *params, **kwargs)

        async def blocked(*params, **kwargs):
            raise PermissionError("External sources excluded by local check")

        agent.ports.select = mysql_only
        agent.ports.grid_get = agent.ports.street_scan = blocked
    model = agent.llm_client
    if args.online and not (model.is_configured and model.model.startswith("deepseek-")
            and model.base_url.rstrip("/") in ("https://api.deepseek.com","https://api.deepseek.com/v1")):
        raise RuntimeError("Expected project DeepSeek configuration")
    out = ROOT / "tmp" / ("m1-" + args.name + ".jsonl")
    out.parent.mkdir(exist_ok=True)
    stop = asyncio.Event()
    sem = asyncio.Semaphore(args.jobs)
    calls = tokens = 0
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as http:
        async def scenario(key):
            nonlocal calls, tokens
            sid = "m1_" + key
            async with sem:
                for i, text in enumerate(CASES[key], 1):
                    if stop.is_set():
                        return
                    request = dict(contract_version=2, message=text, session_id=sid, client_turn_id=f"request_{key}_{i}")
                    if text.startswith("@"):
                        if not first.get("clarify"):
                            print(key,"no clarification to resume",flush=True)
                            break
                        request.update(message=text[1:], resume=dict(turn_id=first["turn_id"],choice_id=text[1:]))
                    proposals.set([])
                    started = time.monotonic()
                    accept = "application/x-ndjson" if i % 2 else "application/json"
                    response = await http.post("/api/v1/chat/turn",json=request,headers={"Accept":accept})
                    if response.status_code == 200 and "ndjson" in response.headers["content-type"]:
                        events = [json.loads(l) for l in response.text.splitlines() if l]
                        assert [x["type"] for x in events if x["type"] in ("error","final")] in (["final"],["error"])
                        body = events[-1]
                    else:
                        body = response.json()
                    data = body.get("data",{})
                    if i == 1:
                        first = data
                    usage = data.get("usage",{})
                    calls += usage.get("calls",0)
                    tokens += usage.get("tokens",0)
                    if (any(e["kind"] in ("payment_required", "unavailable") for e in usage.get("failures",[]))
                            or tokens >= args.limit or calls >= 260):
                        stop.set()
                    stored = get_chat_history_store().get_turn(sid,data["turn_id"]) if data.get("turn_id") else None
                    record = dict(case=key,step=i,question=text,http=response.status_code,live_model=args.online,
                                  model=model.model if args.online else None,
                                  ms=round(1000*(time.monotonic()-started)),data=data,
                                  proposed=proposals.get(),error=body.get("error"),persisted=bool(stored and stored["result"]["answer"]==data["answer"]))
                    file.write(json.dumps(record,ensure_ascii=False)+"\n")
                    file.flush()
                    print(key,i,response.status_code,data.get("status"),usage.get("reads"),usage.get("calls"),
                          str(data.get("answer") or body.get("error"))[:80].replace("\n"," "),flush=True)
        with out.open("x",encoding="utf8") as file:
            await asyncio.gather(*(scenario(k) for k in selected))
    Decisions.__call__ = original
    print("calls",calls,"tokens",tokens,"stop",stop.is_set())


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online",action="store_true")
    parser.add_argument("--local-sources",action="store_true",help="MySQL, local realtime and forecast only")
    parser.add_argument("--name",required=True)
    parser.add_argument("--jobs",type=int,choices=[1,2,3],default=2)
    parser.add_argument("--limit",type=int,default=610000,help="stop starting new turns after reported token count")
    parser.add_argument("--cases",nargs="+",choices=list(CASES))
    asyncio.run(run(parser.parse_args()))
