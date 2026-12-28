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


def _make_sse_response(chunks: list[str], *, model: str = "p2-fixture") -> httpx.Response:
    lines = []
    for idx, text in enumerate(chunks):
        evt = {
            "id": "stream-test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        }
        lines.append(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n")
    done_evt = {
        "id": "stream-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
    }
    lines.append(f"data: {json.dumps(done_evt, ensure_ascii=False)}\n\n")
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(lines).encode("utf-8"))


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


def test_adapter_planning_sql_repair_and_streaming_polish(monkeypatch, tmp_path):
    calls = []
    sql = (
        "SELECT build_year, SUM(rated_power_kw) AS total_power_kw FROM dim_pile_info "
        "WHERE build_year > 0 GROUP BY build_year ORDER BY total_power_kw DESC LIMIT 5"
    )

    def handler(request):
        payload = json.loads(request.content)
        system, user = [m["content"] for m in payload["messages"]]
        calls.append((system, user, payload.get("response_format"), bool(payload.get("stream"))))
        if payload.get("stream"):
            # Return hallucinated number to verify grounded_answer rejects & emits answer_replace
            return _make_sse_response(["这是一条缺乏依据的描述，", "额定功率为 888888888 kW。"])
        if "minimal valid JSON" in system:
            data = {"ok": True}
        elif "主 Agent" in system:
            msg = json.loads(user)["message"]
            if "建成年份" in msg:
                data = {
                    "action": "execute",
                    "tasks": [
                        {
                            "task_id": "Q1",
                            "role": "query",
                            "title": "按建成年份统计总额定功率",
                            "question": "哪个建成年份的充电桩总额定功率最大",
                            "source_hint": "hive",
                            "output_id": "main",
                        }
                    ],
                }
            else:
                data = {
                    "action": "execute",
                    "tasks": [
                        {
                            "task_id": "clock",
                            "role": "query",
                            "title": "确认已完成窗口",
                            "question": "读取长海路街道最新已完成窗口负荷",
                            "source_hint": "realtime",
                            "goal": "latest",
                            "evidence_key": "latest",
                            "extra_params": {"scope": {"district": "杨浦区", "street": "长海路街道"}},
                        },
                        {
                            "task_id": "base",
                            "role": "query",
                            "title": "查询前 3 天历史同期",
                            "question": "查询长海路街道前 3 天历史同期负荷",
                            "source_hint": "hive",
                            "goal": "history",
                            "evidence_key": "history",
                            "depends_on": ["clock"],
                            "extra_params": {"scope": {"district": "杨浦区", "street": "长海路街道"}, "days": 3},
                        },
                        {
                            "task_id": "diff",
                            "role": "analysis",
                            "title": "同期对比",
                            "operator_id": "period_compare",
                            "params": {"common_only": False, "days": 3},
                            "depends_on": ["clock", "base"],
                            "output_id": "comparison",
                        },
                    ],
                }
        elif "选择同期比较口径" in system:
            data = {"common_only": False, "need_data": None}
        elif "ONE read-only MySQL" in system:
            data = {"sql": sql if "上一次生成" in user else "SELECT unknown FROM dim_pile_info"}
        else:
            data = {"ok": True}
        return httpx.Response(
            200,
            json={
                "id": "local-test",
                "model": payload["model"],
                "created": 1,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(data, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )

    async def run():
        agent = build(monkeypatch, tmp_path, handler)
        question = "哪个建成年份的充电桩总额定功率最大"
        events = [e async for e in agent.stream_turn(ChatTurnRequest(session_id="p2-model", message=question))]
        assert any(e.get("type") == "answer_delta" for e in events)
        assert any(e.get("type") == "answer_replace" for e in events)
        final_data = events[-1]["data"]
        assert final_data["outputs"][0]["query_method"] == "model_sql"
        assert final_data["semantic"]["certified"] is False
        assert "888888888" not in final_data["answer"]
        usage = final_data["snapshot"]["model_usage"]
        assert usage["stages"] == ["probe", "main_plan", "sql", "sql_repair", "present"]
        assert usage["calls"] == 5 and usage["tokens_reported"]

        # Multi-source DAG planned by Main Agent LLM + isolated Analysis Sub-Agent
        comp = await agent.handle_turn(
            ChatTurnRequest(
                session_id="p2-plan",
                message="长海路街道把刚结束的用电读数跟往常三日相同刻度比一比",
            )
        )
        assert comp.data.outputs[0].facts["days"] == 3
        assert comp.data.plan[0].task_id == "clock"
        assert "main_plan" in comp.data.snapshot["model_usage"]["stages"]
        assert "analysis" in comp.data.snapshot["model_usage"]["stages"]
        # Verify analysis prompt never leaks SQL or API keys
        analysis_call = next(c for c in calls if "选择同期比较口径" in c[0])
        assert "SELECT" not in analysis_call[1] and "test-only" not in analysis_call[1]

    asyncio.run(run())


def test_provider_unavailable_probe_cached_with_ttl_and_offline_fallback(monkeypatch, tmp_path):
    calls = []

    def unavailable(request):
        calls.append(str(request.url))
        return httpx.Response(503, json={"error": {"message": "no service"}})

    async def run():
        agent = build(monkeypatch, tmp_path, unavailable)
        data = (
            await agent.handle_turn(
                ChatTurnRequest(
                    session_id="p2-failed",
                    message="长海路街道最新完整窗口比前五天同期怎样，下个时段有风险吗？",
                )
            )
        ).data
        assert len(calls) == 1 and data.snapshot["model_usage"]["stages"] == ["probe"]
        assert [out.status for out in data.outputs] == ["ok", "ok"]
        assert all("模型未参与" in str(out.limitations) for out in data.outputs)

        # Within 30s failure TTL, next turn reuses cached unavailable probe (0 wasted network retries!)
        agent.ports.calls.clear()
        second = (
            await agent.handle_turn(
                ChatTurnRequest(session_id="p2-next", message="哪个建成年份的充电桩总额定功率最大")
            )
        ).data
        assert len(calls) == 1
        assert second.outputs[0].status == "unavailable" and not agent.ports.calls

        # Once TTL cache expires/resets, probe retries cleanly
        llm.reset_llm_capability_cache()
        await agent.handle_turn(
            ChatTurnRequest(session_id="p2-after-ttl", message="哪个建成年份的充电桩总额定功率最大")
        )
        assert len(calls) == 2

    asyncio.run(run())
