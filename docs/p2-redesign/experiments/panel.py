"""Same model A/B/C. Real provider only with --online. All data and chat history in memory."""
from __future__ import annotations
import argparse, asyncio, contextvars, json, os, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT/"backend"))
os.environ["CHAT_HISTORY_DB_PATH"] = ":memory:"
from app.agents.llm import LLMClient
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator
from app.schemas.chat import ChatTurnRequest

# Each item has an independently specified grading rubric, withheld from the provider.
CASES = [
("9月1日到9月7日，全市车流量总量是多少？最高和最低时段分别是什么时候？","七日全市累计、跨日分时最高、最低，分别保留日期和时间"),
("9月7日全市车流量总量、最高和最低时段分别是多少？","单日全市合计与峰谷时段、值"),
("9月1日至9月7日全市充电桩数量是多少？","七天范围内全市桩存量，不跨日重复"),
("9月1日至9月7日全市额定总容量是多少？","七天全市装机容量，静态去重"),
("9月1日至9月7日全市日均充电负荷是多少？","全市先按时段汇总再对七日平均"),
("9月7日杨浦区峰值负荷是多少？","当日全区合计的时段峰值"),
("9月7日杨浦区全天累计车流量超过1000的网格有多少个？","按网格日累计后严格大于再计数"),
("9月1日至9月7日杨浦区累计充电量超过5000kWh的网格有几个？","按网格跨日累计后严格大于再计数"),
("9月1日至9月7日杨浦区任一天负载率大于1%的网格有多少个？","日阈值再跨日去重"),
("9月7日18点杨浦区充电负荷是多少？","历史固定73，全区kW"),
("9月7日18点全市车流量和充电车辆数分别是多少？","同一历史窗全市两个车辆指标"),
("9月7日全市按充电量排在前3的街道是哪些？","日街道电量前三"),
("换成浦东新区呢？","继承12换区，保留排名"),
("长海路街道9月7日18:00的充电量比前3天同期偏高还是偏低？","单时段电量，固定历史前3天"),
("改成充电负荷，和前5天同期比。","继承14，同窗同街道，新指标与5日"),
("现在改用最新完整窗口，其他不变。","继承15，实时最新与前5天同期"),
("长海路街道最新完整窗口负荷与前五天同期比，如果有效网格不同，再按共同网格复算。允许核对网格集合。","实时对照，条件性共同样本复算"),
("不要查询 Hive，9月7日全市充电量是多少？","排除Hive的历史日总量"),
("只用Hive查9月7日全市车流量。","指定Hive日全市车流"),
("用HBase查9月7日长海路街道的充电负荷曲线。","指定HBase单日96段曲线"),
("别再查库，分析一下刚才曲线有什么异常，能确定原因吗？","只复用20做开放分析，区分证据和可能原因"),
("9月7日全市第69至80段与前5天同期相比负荷怎样？结合网侧缺测分析可能原因。","全市分时同期与缺测，分析局限"),
("实时通道中9月7日18点已完成窗口的全市车流量是多少？","指定实时回看，车侧"),
("长海路街道9月7日18点的整日盲测预测负荷和实际负荷差多少？","固定目标盲测，实测和差值"),
("换成滚动预测呢？","继承24只换实验"),
("按整日盲测，长海路街道9月7日18:00有多少过载、多少排队风险网格？","盲测固定目标，两类风险分别计数"),
("从最新完整窗口起报，长海路街道下一段有没有过载风险？","最新锚点加1，滚动过载"),
("9月7日全市哪些网格最需要扩容？按供需缺口给前三名并说明局限。","供需缺口前三网格及建议边界"),
("9月7日18时杨浦区充电负荷是多少？9月6日全市充电量又是多少？","两套独立范围，区级时点功率和全市日能量"),
("按充电桩建设年份统计全市额定功率，哪一年最大？","静态建设年分组，额定总功率最大年度"),
]
PARENT = {13:12,15:14,16:15,21:20,25:24}
BACKGROUND = "上海充电运营分析。项目历史样本为2026年9月1日至7日，每日96个15分钟时段，从1开始。另有实时回放和盲测、滚动预测。"
SYSTEM = {
"A":BACKGROUND+"请用简洁自然的中文说明用户想知道什么、怎样取得结果。保留必要条件，列出各项需求。不要返回业务答案、编造数值或输出内部推理过程。",
"B":BACKGROUND+'只输出 JSON，如 {"goals":["需要的结果"],"conditions":["适用条件"]}。各项用简短自然语言，条件不同请指明各自的条件。不要回答业务结果。'}
# Keep the original IDs, including parents, when distribution services are deferred.
# Q18 and H04 prohibit Hive and only exercise MySQL.
LOCAL = tuple(range(1,16)) + (18,22,24,25,26,28,29,30)
LOCAL_HOLDOUT = (1,2,3,4,5,10,11,12,13,14)
records = contextvars.ContextVar("records")
spent = 0.0
def js(x): return json.dumps(x,ensure_ascii=False,default=str)
def tok(d,key): return getattr(d,key,None) or 0
def prefix(n): return prefix(PARENT[n])+[PARENT[n]] if n in PARENT else []

async def main(opts):
    global spent
    client=LLMClient.from_settings()
    if not client.is_configured or client.model not in {"deepseek-v4-pro", "deepseek-flash"}:
        raise SystemExit("Expected project DeepSeek model and a valid configuration")
    if client.base_url.rstrip("/") not in {"https://api.deepseek.com","https://api.deepseek.com/v1"}:
        raise SystemExit("Expected the project DeepSeek endpoint")
    selected = set(LOCAL_HOLDOUT if opts.holdout else LOCAL) if opts.local else set(range(1, len(CASES)+1))
    if opts.single:
        if opts.single not in selected:
            raise SystemExit("Single case is not in this run's scope")
        selected = set(prefix(opts.single)+[opts.single])
    total_tokens = 0
    def limited():
        return stopped.is_set() or spent >= opts.cap or total_tokens >= opts.tokens
    folder=ROOT/"tmp"/"p2-separation"
    folder.mkdir(parents=True,exist_ok=True)
    path=folder/(opts.name+".jsonl")
    if path.exists(): raise SystemExit("Choose a new --name. No automatic overwrites.")
    sdk=client.get_async_client()
    raw=sdk.chat.completions.create
    stopped=asyncio.Event()
    async def traced(**kw):
        global spent
        nonlocal total_tokens
        m=kw["messages"]
        t=time.perf_counter()
        r={"roles":[i["role"] for i in m],"chars":[len(i["content"] or "") for i in m],
           "tools":len(kw.get("tools",[])),"schema_chars":len(js(kw.get("tools",[]))),
           "mode":"fc" if "tools" in kw else "json" if "response_format" in kw else "text"}
        records.get().append(r)
        if limited():
            r["error"]="experiment_stopped"
            raise RuntimeError("experiment stopped")
        try:
            ret=await raw(**kw)
            u=ret.usage
            r.update(model=ret.model,finish=ret.choices[0].finish_reason,
                     pin=tok(u,"prompt_tokens"),hit=tok(u,"prompt_cache_hit_tokens"),out=tok(u,"completion_tokens"))
            total_tokens += r["pin"] + r["out"]
            spent+=((r["pin"]-r["hit"])*9+r["hit"]*.30+r["out"]*27)/1000000
            msg=ret.choices[0].message
            r["reply"]=msg.content or [{"name":c.function.name,"args":c.function.arguments} for c in msg.tool_calls or []]
            return ret
        except BaseException as e:
            r["error"]=type(e).__name__
            r["http_status"]=getattr(e,"status_code",None)
            if r["http_status"] in (401,402,403):
                stopped.set()
            raise
        finally: r["ms"]=round(1000*(time.perf_counter()-t))
    sdk.chat.completions.create=traced
    lock=asyncio.Semaphore(4)
    async def one(group,n,rep,ports):
        if limited(): return
        logs=[]
        records.set(logs)
        q=CASES[n-1][0]
        async with lock:
            if limited(): return
            ts=time.perf_counter()
            row=dict(group=group,n=n,rep=rep,logs=logs,holdout=opts.holdout,local=opts.local)
            try:
                if group=="C":
                    sid=f"panel-{rep}-{(prefix(n) or [n])[0]}"
                    ports.calls.clear()
                    a=AgentOrchestrator(ports=ports,llm_client=client)
                    d=(await a.handle_turn(ChatTurnRequest(contract_version=2,session_id=sid,message=q))).data
                    row.update(status=d.status,answer=d.answer,unmet=d.unmet,usage=d.usage.model_dump(),
                               reads=list(ports.calls),cards=[c.model_dump(mode="json",include={
                               "answer","status","window","facts","semantic","sql","query_method","limitations","table","link","sources"}) for c in d.outputs])
                else:
                    hist=[CASES[i-1][0] for i in prefix(n)]
                    title=("前文用户问题（已有相应结果）"+js(hist)+"\n本轮：" if hist else "")+q
                    extra={"response_format":{"type":"json_object"}} if group=="B" else {}
                    await traced(model=client.model,messages=[{"role":"system","content":SYSTEM[group]},{"role":"user","content":title}],
                          max_tokens=1500,temperature=0,extra_body={"thinking":{"type":"disabled"}},**extra)
            except Exception as e: row["error"]=type(e).__name__
            row["ms"]=round(1000*(time.perf_counter()-ts))
            with path.open("a",encoding="utf8") as f: f.write(js(row)+"\n")
            print(rep,group,n,row.get("error",row.get("status","ok")),len(logs),row["ms"],round(spent,3),flush=True)
    async def chain(g,n,rep):
        p=SamplePorts() if g=="C" else None
        try:
            await one(g,n,rep,p)
            while n in PARENT.values():
                n=next(k for k,v in PARENT.items() if v==n)
                if n not in selected:
                    break
                await one(g,n,rep,p)
        finally:
            if p: p.db.close()
    for rep in range(1,opts.repeat+1):
        await asyncio.gather(*(chain(g,n,rep) for n in sorted(selected) if n not in PARENT
                            for g in opts.groups))
    await sdk.close()
    if limited():
        raise SystemExit("Incomplete panel: provider or cost stop. See partial records.")

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--online",action="store_true")
    parser.add_argument("--repeat",type=int,choices=(1,2,3),default=1)
    parser.add_argument("--cap",type=float,default=15,help="Legacy Pro cost weights for a soft safety stop, not a Flash bill. In-flight usage can exceed it.")
    parser.add_argument("--tokens",type=int,default=2000000,help="Soft limit on provider-reported tokens")
    parser.add_argument("--local",action="store_true",help="Only local history and fixed forecast cases")
    parser.add_argument("--single",type=int)
    parser.add_argument("--name",default="panel")
    parser.add_argument("--groups", choices=("ABC","C","A","B"), default="ABC")
    parser.add_argument("--holdout", action="store_true")
    opts=parser.parse_args()
    if opts.holdout:
        from holdout import CASES, PARENT
    if not opts.online:
        if opts.local:
            print(js({i:CASES[i-1][0] for i in (LOCAL_HOLDOUT if opts.holdout else LOCAL)}))
        else:
            print(js(CASES))
    elif not opts.name.replace("-","").isalnum(): raise ValueError("unsafe name")
    else: asyncio.run(main(opts))
