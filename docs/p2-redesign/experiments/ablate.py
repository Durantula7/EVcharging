"""Limited online prompt ablation. No query is allowed to run."""
import asyncio, json, sys, time
from panel import LLMClient, CASES, js
from app.agents.data_agent.agent import run_data
from app.agents.data_agent.coverage import validated_checks

# Five delegated calls from C without requirements. Input coverage is deliberately failure-enriched.
SAMPLES={
1:("全市9月1日至9月7日各时段车流量，找出最高和最低时段",{"date_range":["2026-09-01","2026-09-07"]}),
2:("9月7日全市车流量总量、最高时段和最低时段",{"date":"2026-09-07"}),
4:("9月1日至9月7日全市充电设施额定总容量",{"date_range":["2026-09-01","2026-09-07"]}),
7:("统计杨浦区9月7日全天累计车流量超过1000的网格数量",{"district":"杨浦区","date":"2026-09-07"}),
29:("杨浦区2026-09-07 18时充电负荷",{"district":"杨浦区","date":"2026-09-07","slot":73}),
}
async def sample(n):
    goal,scope=SAMPLES[n]
    messages=[]
    async def capture(system,payload,purpose):
        assert purpose=="data_plan"
        messages.extend((system,js(payload)))
        return {"tool":"unsupported","arguments":{"reason":"capture only"}}
    await run_data(dict(objective=goal,scope=scope,original_question=CASES[n-1][0]),{"decide":capture})
    return messages

async def main():
    c=LLMClient.from_settings()
    assert c.is_configured and c.model=="deepseek-v4-pro"
    assert c.base_url.rstrip("/") in {"https://api.deepseek.com","https://api.deepseek.com/v1"}
    sdk=c.get_async_client()
    for rep in range(1,4):
        for n in SAMPLES:
            system,payload=await sample(n)
            assert system.count('"checks"')==2
            variant=system.replace(', "checks":[...]','').replace(',"checks":[...]','')
            assert '"checks"' not in variant
            async def trial(prompt):
                t=time.perf_counter()
                record=dict(rep=rep,n=n,variant="original" if prompt==system else "omit_examples")
                try:
                    ret=await sdk.chat.completions.create(model=c.model,
                        messages=[{"role":"system","content":prompt},{"role":"user","content":payload}],
                        temperature=0,max_tokens=1500,extra_body={"thinking":{"type":"disabled"}},
                        response_format={"type":"json_object"})
                    u=ret.usage
                    record.update(pin=u.prompt_tokens,hit=getattr(u,"prompt_cache_hit_tokens",0),
                                  out=u.completion_tokens,finish=ret.choices[0].finish_reason,model=ret.model)
                    obj=record["plan"]=json.loads(ret.choices[0].message.content)
                    calls=obj.get("calls",[obj])
                    record["checks_valid"]=False
                    for call in calls: validated_checks(call.get("checks",[]),[])
                    record["checks_valid"]=True
                except Exception as e:
                    record["error"]=type(e).__name__
                print(js(dict(**record,ms=round(1000*(time.perf_counter()-t)))),flush=True)
            await asyncio.gather(trial(system),trial(variant))
    await sdk.close()
if __name__=="__main__" and sys.argv[1:]==["--online"]: asyncio.run(main())
