"""Replay captured SDK responses in memory, associate ephemeral refs, verify terminal equality.
Never sends a request. --wire writes regenerated SDK options under tmp for inspection.
"""
import argparse, asyncio, json, statistics
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as Obj
from gold import AgentOrchestrator, AgentSettings, LLMClient, SamplePorts, ChatTurnRequest, grade, references, get_chat_history_store
from panel import CASES, prefix, ROOT
DIR=Path(__file__).parent
def load(name): return [json.loads(line) for line in (DIR/name).read_text(encoding="utf8").splitlines()]

def report(label,rows):
    steps=[s for r in rows for s in r["logs"]]
    pin,hit,out=(sum(x[k] for x in steps) for k in ("pin","hit","out"))
    lat=sorted(r["ms"] for r in rows)
    print(label,len(rows),len(steps),pin,hit,out,statistics.median(lat),lat[(len(lat)*95+99)//100-1],
          round(((pin-hit)*9+hit*.30+out*27)/1e6,6))
    return steps

class Recorded(LLMClient):
    def get_async_client(self,**kwargs): return Obj(chat=Obj(completions=Obj(create=self.create)))
    async def create(self,**kw):
        c=self.log.pop(0)
        self.wire.append(kw)
        assert [m['role'] for m in kw['messages']]==c["roles"]
        assert len(kw.get('tools',[]))==c['tools']
        assert len(kw["messages"][0]["content"])==c["chars"][0]
        calls=[]
        content=c["reply"]
        if isinstance(content,list):
            p=json.loads(kw["messages"][1]["content"])
            for i,call in enumerate(content):
                args=json.loads(call["args"])
                if args.get("refs"):
                    # The benchmark uses successful current cards in observation order.
                    available=[x["result_id"] for x in p["observations"] if x["status"] in ("ok","partial")]
                    assert len(available)==len(args["refs"]), (self.n,len(available),len(args["refs"]))
                    args["refs"]=available
                if args.get("references"):
                    assert self.n==21
                    args["references"][0]["result_id"]=p["focus"]["result_id"]
                calls.append(Obj(id=str(i),function=Obj(name=call["name"],arguments=json.dumps(args,ensure_ascii=False))))
            content=None
        return Obj(choices=[Obj(message=Obj(content=content,tool_calls=calls),finish_reason=c["finish"])],
                   usage=Obj(total_tokens=c["pin"]+c["out"]))
async def audit(wire):
    data=load("responses.jsonl")
    assert len(set((r['group'],r['rep'],r['n']) for r in data))==270
    for g in "ABC":
        rows=[r for r in data if r["group"]==g]
        logs=report(g,rows)
    print('status', Counter(r['status'] for r in rows),'reads',sum(len(r['reads']) for r in rows))
    print('stages',Counter(k for r in rows for k in r["usage"]["stages"]))
    assert str(get_chat_history_store().db_path)==":memory:"
    ports=SamplePorts()
    truth,loads=references(ports.db)
    results=[]
    for r in rows:
        n=r['n']
        ports.calls.clear()
        client=Recorded(enabled=True,api_key="local-replay",model="deepseek-v4-pro")
        client.n,client.log,client.wire=n,list(r["logs"]),[]
        a=AgentOrchestrator(ports=ports,llm_client=client,settings=AgentSettings(_env_file=None))
        sid=f"review-{r['rep']}-{(prefix(n) or [n])[0]}"
        d=(await a.handle_turn(ChatTurnRequest(contract_version=2,session_id=sid,message=CASES[n-1][0]))).data
        reads=[{k:v for k,v in x.items() if k!="at"} for x in ports.calls]
        assert not client.log and d.answer==r["answer"] and d.status==r["status"] and d.unmet==r["unmet"], (n,r['rep'],d.status,d.answer[:70])
        assert json.loads(json.dumps(reads,default=str))==r['reads'],(n,r['rep'],'reads')
        # Two independent calls may finish in a different order in memory.
        assert Counter((x.status,x.answer) for x in d.outputs)==Counter((x['status'],x['answer']) for x in r['cards']), (n,r['rep'],[x.answer[:100] for x in d.outputs],[x['answer'][:100] for x in r['cards']])
        index=get_chat_history_store().get_session_memory(sid)["active_state"]["index"]
        record=dict(n=n,reads=reads,stages=d.usage.stages,control=None,main_draft=None,
                    saved_conditions=[index.get(x.result_id,{}).get('conditions',{}) for x in d.outputs])
        grade(d,record,truth[n],loads)
        results.append(dict(n=n,rep=r["rep"],status=d.status,card=record["card_ok"],checks=record["checks"]))
        if wire:
            dest=ROOT/"tmp"/"p2-separation"/"wire"
            dest.mkdir(parents=True,exist_ok=True)
            (dest/f"q{n:02}-r{r['rep']}.json").write_text(json.dumps(client.wire,ensure_ascii=False,indent=2),encoding="utf8")
    ports.db.close()
    print("Recorded answers, status, unmet, read requests and card summaries agree:",len(results))
    print("C card checks",sum(x['card'] for x in results),Counter(x['n'] for x in results if not x["card"]))
    print("Nonterminal checks",[(x['n'],x['rep']) for x in results if all(v for k,v in x['checks'].items() if k!='terminal') and not x['card']])
    for variant in ('original','omit_examples'):
        sub=[x for x in load("ablation.jsonl") if x["variant"]==variant]
        print(variant,Counter(x["checks_valid"] for x in sub))
        report(variant,[dict(logs=[x],ms=x['ms']) for x in sub])
    for mode in ('disabled','enabled'):
        sub=[x for x in load("protocol.jsonl") if x["mode"]==mode]
        report(mode,[dict(logs=x['steps'],ms=sum(y['ms'] for y in x['steps'])) for x in sub])
    return results
if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--wire",action="store_true")
    ap.add_argument("--save",action="store_true")
    opts=ap.parse_args()
    check=asyncio.run(audit(opts.wire))
    if opts.save: (DIR/"c_checks.json").write_text(json.dumps(check,ensure_ascii=False,indent=2),encoding="utf8")
