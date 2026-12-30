"""Optional wire-compatibility test, no business data. No reasoning is printed or saved."""
import asyncio, json, sys, time
from panel import CASES, LLMClient
TOOL={"type":"function","function":{"name":"query_metric","description":"在已确认范围内按时段汇总，返回请求的统计量，极值含日期、时段和值。",
 "parameters":{"type":"object","properties":{"metric":{"enum":["veh_count","energy_kwh","charge_load_kw"],"type":"string","description":"车流量、充电量、充电负荷"},
 "grain":{"type":"string","enum":["date","date_slot"]},"stats":{"type":"array","items":{"type":"string","enum":["sum","argmax","argmin","mean"]}}},
 "required":["metric","grain","stats"],"additionalProperties":False}}}
PROMPT="你是上海充电运营分析助手。理解并解决用户的全部问题。需要数字时用工具，尽量复用一次取数。按证据逐项回答，说明局限，不编造原因。已确认范围为2026年9月1日至7日全市。每个时段15分钟，从1开始。"
def compute(args):
    # Synthetic 7-day fixture already aggregated by city x date x slot. No precomputed answers.
    if set(args)!={"metric","grain","stats"} or args["metric"]!="veh_count" or args["grain"]!="date_slot":
        return {"error":"fixture only covers city traffic per 15-minute interval"}
    series=[{"date":f"2026-09-{d:02}","slot":s,"value":10000+(s*31+d*719)%941} for d in range(1,8) for s in range(1,97)]
    stats={"sum":sum(r["value"] for r in series),"argmax":max(series,key=lambda r:r["value"]),
           "argmin":min(series,key=lambda r:r["value"])}
    return {k:stats[k] for k in args["stats"] if k in stats}
async def check(sdk,mode,rep):
    messages=[{"role":"system","content":PROMPT},{"role":"user","content":CASES[0][0]}]
    extra={"temperature":0} if mode=="disabled" else {"reasoning_effort":"high"}
    record=dict(mode=mode,rep=rep,steps=[])
    try:
        for step in range(2):
            t=time.perf_counter()
            r=await sdk.chat.completions.create(model="deepseek-v4-pro",messages=messages,tools=[TOOL],tool_choice="auto",
                     max_tokens=3000,extra_body={"thinking":{"type":mode}},**extra)
            u=r.usage
            m=r.choices[0].message
            record["steps"].append(dict(model=r.model,finish=r.choices[0].finish_reason,pin=u.prompt_tokens,
                out=u.completion_tokens,hit=getattr(u,"prompt_cache_hit_tokens",0),ms=round(1000*(time.perf_counter()-t)),
                has_reasoning=bool(getattr(m,"reasoning_content",None))))
            if not m.tool_calls:
                record["answer"]=m.content
                break
            messages.append(m)
            for tc in m.tool_calls:
                args=json.loads(tc.function.arguments)
                result=compute(args) if tc.function.name=="query_metric" else {"error":"unknown function"}
                record.setdefault("tools",[]).append(dict(name=tc.function.name,arguments=args,receipt=result))
                messages.append({"role":"tool","tool_call_id":tc.id,"content":json.dumps(result)})
    except Exception as e:
        record["error"]=type(e).__name__
    print(json.dumps(record,ensure_ascii=False),flush=True)
async def main():
    c=LLMClient.from_settings()
    assert c.is_configured and c.model=="deepseek-v4-pro"
    assert c.base_url.rstrip("/") in {"https://api.deepseek.com","https://api.deepseek.com/v1"}
    sdk=c.get_async_client(timeout_sec=45)
    for rep in range(1,4):
        await asyncio.gather(*(check(sdk,mode,rep) for mode in ("enabled","disabled")))
    await sdk.close()
if __name__=="__main__" and sys.argv[1:]==["--online"]: asyncio.run(main())
