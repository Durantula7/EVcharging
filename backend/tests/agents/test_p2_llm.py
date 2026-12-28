"""Exercise the real JSON adapter through an in-process HTTP transport. No provider or data leaves the test."""
import asyncio
import json

import httpx
from openai import AsyncOpenAI

from app.agents import llm
from app.agents.local_ports import SamplePorts
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings


def build(monkeypatch, tmp_path, handler):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "llm.db"))
    llm.reset_llm_capability_cache()

    def client(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    monkeypatch.setattr(llm, "AsyncOpenAI", client)
    settings = AgentSettings(llm_enabled=True, llm_api_key="test-only", llm_model="p2-fixture",
                             llm_base_url="https://fixture.invalid/v1")
    return AgentOrchestrator(ports=SamplePorts(), settings=settings)


def test_adapter_planning_and_sql_budgets(monkeypatch, tmp_path):
    calls = []
    sql = ("SELECT build_year,SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info "
           "WHERE build_year>0 GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 5")

    def handler(request):
        payload = json.loads(request.content)
        system, user = [m["content"] for m in payload["messages"]]
        calls.append((system, user, payload.get("response_format")))
        if "minimal valid JSON" in system:
            data = {"ok": True}
        elif "总控大脑" in system:
            if "建成年份" in json.loads(user)["message"]:
                data = dict(route="open_sql")
            else:
                data = dict(route="plan", days=3, tasks=[
                    dict(task_id="clock", goal="latest"),
                    dict(task_id="base", goal="history", depends_on=["clock"]),
                    dict(task_id="diff", goal="compare", depends_on=["clock", "base"]),
                ])
        elif "选择负荷比较口径" in system:
            data = dict(method="compare")
        elif "ONE read-only MySQL" in system:
            data = dict(sql=sql if "上一次生成" in user else "SELECT unknown FROM dim_pile_info")
        else:
            data = dict(answer="这是一条缺乏依据的描述，额定功率为 888888888 kW。")
        return httpx.Response(200, json={
            "id": "local-test", "model": payload["model"], "created": 1, "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(data, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
        })

    async def run():
        agent = build(monkeypatch, tmp_path, handler)
        question = "哪个建成年份的充电桩总额定功率最大"
        auto = await agent.handle_turn(ChatTurnRequest(session_id="p2-model", message=question))
        assert auto.data.outputs[0].query_method == "model_sql" and "888888888" not in auto.data.answer
        usage = auto.data.snapshot["model_usage"]
        assert usage["stages"] == ["probe", "supervisor", "sql", "sql_repair", "presentation"]
        assert usage["calls"] == 5 and usage["tokens"] == 85 and usage["tokens_reported"]
        assert agent.ports.calls[0]["params"] == {"v1": 0}
        strict = await agent.handle_turn(ChatTurnRequest(session_id="p2-strict", message=question, mode="strict"))
        assert strict.data.status == "boundary" and strict.data.snapshot["model_usage"]["stages"] == ["supervisor"]
        assert len(agent.ports.calls) == 1
        comp = await agent.handle_turn(ChatTurnRequest(session_id="p2-plan", mode="strict",
            message="长海路街道把刚结束的用电读数跟往常三日相同刻度比一比"))
        assert comp.data.outputs[0].facts["days"] == 3 and comp.data.plan[0].task_id == "clock"
        assert comp.data.snapshot["model_usage"]["stages"] == ["supervisor", "analysis"]
        assert comp.data.snapshot["model_usage"]["tokens"] == 34
        assert len(calls) == 8 and all(c[2] == {"type": "json_object"} for c in calls)
        assert json.loads(calls[5][1])["mode"] == "strict"
        assert set(json.loads(calls[-1][1])) == {"question", "goal", "evidence"}
        assert "SELECT" not in calls[-1][1] and "test-only" not in calls[-1][1]
    asyncio.run(run())


def test_provider_unavailable_probe_once_per_turn(monkeypatch, tmp_path):
    calls = []

    def unavailable(request):
        calls.append(str(request.url))
        return httpx.Response(503, json={"error": {"message": "no service"}})

    async def run():
        agent = build(monkeypatch, tmp_path, unavailable)
        data = (await agent.handle_turn(ChatTurnRequest(session_id="p2-failed", message=
            "长海路街道最新完整窗口比前五天同期怎样，下个时段有风险吗？"))).data
        assert len(calls) == 1 and data.snapshot["model_usage"]["stages"] == ["probe"]
        assert [out.status for out in data.outputs] == ["ok", "ok"]
        assert all("模型未参与" in str(out.limitations) for out in data.outputs)
        agent.ports.calls.clear()
        refused = await agent.handle_turn(ChatTurnRequest(session_id="p2-next",
            message="哪个建成年份的充电桩总额定功率最大"))
        assert len(calls) == 2 and refused.data.status == "boundary" and not agent.ports.calls
    asyncio.run(run())
