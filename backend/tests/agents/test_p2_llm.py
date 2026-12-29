"""Exercise the real JSON & streaming LLM adapter through an in-process HTTP transport."""

import asyncio
import json

import httpx
from openai import AsyncOpenAI

from app.agents import llm
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings
from app.agents.storage import reset_chat_history_store


def build(monkeypatch, tmp_path, handler):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "llm.db"))
    reset_chat_history_store()
    llm.reset_llm_capability_cache()
    llm.reset_llm_client_pool()

    def client(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(llm, "AsyncOpenAI", client)
    settings = AgentSettings(
        llm_enabled=True,
        llm_api_key="test-only",
        llm_model="p2-fixture",
        llm_base_url="https://fixture.invalid/v1",
    )
    return AgentOrchestrator(ports=SamplePorts(), settings=settings)


def test_adapter_sql_budget_and_verified_observation(monkeypatch, tmp_path):
    calls = []
    sql = (
        "SELECT build_year, SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info "
        "WHERE build_year > 0 GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 5"
    )

    def handler(request):
        payload = json.loads(request.content)
        system, user = [m["content"] for m in payload["messages"]]
        calls.append(payload)
        args = json.loads(user)
        if payload.get("tools"):
            assert "dim_pile_info" not in user and "dim_pile_info" not in system
            if args["observations"]:
                name, data = "answer", dict(action="answer", answer="额定功率为 888888888 kW。",
                                            refs=[args["observations"][0]["result_id"]])
            else:
                name, data = "query_data", dict(objective=args["question"])
            message = {"role":"assistant", "tool_calls":[{"id":"t1", "type":"function",
                        "function":{"name":name,"arguments":json.dumps(data,ensure_ascii=False)}}]}
        else:
            assert payload["response_format"] == {"type":"json_object"}
            data = {"sql":sql} if "candidate_tables" in args else {"tool":"submit_read_query","arguments":{}}
            message = {"role":"assistant","content":json.dumps(data)}
        return httpx.Response(200,json={
            "id":"local-test", "model":payload["model"], "created":1, "object":"chat.completion",
            "choices":[{"index":0,"finish_reason":"stop","message":message}],
            "usage":{"prompt_tokens":12, "completion_tokens":5, "total_tokens":17},
        })

    async def run():
        agent = build(monkeypatch, tmp_path, handler)
        question = "哪个建成年份的充电桩总额定功率最大"
        req = ChatTurnRequest(contract_version=2,session_id="p2-model",message=question)
        events = [e async for e in agent.stream_turn(req)]
        final = events[-1]["data"]
        assert any(e["type"]=="result" and e["output"]["status"]=="ok" for e in events), final["answer"]
        assert final["outputs"][0]["query_method"]=="model_sql"
        assert final["outputs"][0]["semantic"]["certified"] is False
        assert "888888888" not in final["answer"]
        assert final["usage"]["stages"]==["main","data_plan","sql","main"]
        assert len(calls)==final["usage"]["calls"]==4 and final["usage"]["tokens"]==68
        await llm.close_llm_client_pool()
    asyncio.run(run())


def test_structured_fallback_uses_same_controller(monkeypatch,tmp_path):
    calls = []
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if body.get("tools"):
            return httpx.Response(400,json={"error":{"message":"tool calling unavailable"}})
        answer = {"action":"answer","answer":"你好"}
        return httpx.Response(200,json={
            "id":"local-test","model":"test","created":1,"object":"chat.completion",
            "choices":[{"index":0,"finish_reason":"stop",
                        "message":{"role":"assistant","content":json.dumps(answer)}}]})
    async def run():
        agent = build(monkeypatch,tmp_path,handler)
        r = await agent.handle_turn(ChatTurnRequest(contract_version=2,session_id="greeting",message="你好"))
        assert r.data.answer=="你好" and r.data.usage.reads==0
        assert len(calls)==r.data.usage.calls==2
        await llm.close_llm_client_pool()
    asyncio.run(run())


def test_provider_unavailable_degrades_explicitly(monkeypatch,tmp_path):
    def handler(request):
        return httpx.Response(503, json={"error":{"message":"unavailable"}})

    async def run():
        agent = build(monkeypatch,tmp_path,handler)
        r = await agent.handle_turn(ChatTurnRequest(contract_version=2,session_id="fallback",message="全市充电桩数"))
        assert "250" in r.data.answer and llm.FALLBACK_NOTICE in r.data.answer
        assert r.data.usage.calls==1 and r.data.usage.reads==1
        await llm.close_llm_client_pool()
    asyncio.run(run())
