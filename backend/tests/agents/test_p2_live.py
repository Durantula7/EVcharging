"""Explicit opt-in read-only acceptance, no cluster bootstrap or shared chat history.

P2_LIVE=mysql,hbase,hive,realtime,forecast,joint,model
The model-only case uses sample business rows. The joint case refuses sample sources.
"""
import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.main import create_app

pytestmark = pytest.mark.integration
STAGES = ("mysql", "hbase", "hive", "realtime", "forecast", "joint", "model", "joint_model")
SOURCES = {"hbase", "hive", "mysql", "forecast", "realtime"}
ENABLED = {k.strip() for k in os.getenv("P2_LIVE", "").split(",") if k}
CURVE = "请用 HBase 查询长海路街道 9 月 7 日全天负荷曲线"
COMPARE = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
COMMON = "只比较六天都有记录的网格呢？"
OPEN = "哪个建成年份的充电桩总额定功率最大"


def checked(data, output, engine):
    selected = next(o for o in data["outputs"] if any(e["expected_source"] == engine for e in o["evidence"]))
    assert selected["status"] == "ok", selected["answer"]
    evidence = next(e for e in selected["evidence"] if e["expected_source"] == engine)
    assert evidence["mode"] in (("real", "replay") if engine == "realtime" else ("real",))
    assert evidence["coverage"]["rows"] > 0 and not evidence["error"]
    assert not evidence["actual_source"].startswith("mock.") and "回退" not in evidence["actual_source"]
    return selected, evidence


@pytest.mark.parametrize("stage", STAGES)
def test_read_only_chat_sources(stage, monkeypatch, tmp_path):
    if stage not in ENABLED:
        pytest.skip(f"未启用真实来源验收 P2_LIVE={stage}")
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "acceptance.db"))
    if stage in ("joint","joint_model"):
        settings = AgentSettings() if stage == "joint_model" else AgentSettings(llm_enabled=False)
        if stage == "joint_model":
            assert settings.llm_enabled and settings.llm_api_key
        assert not settings.sample_sources, "联合验收要求关闭 CHAT_SAMPLE_PORTS"
    elif stage == "model":
        settings = AgentSettings(chat_sample_ports="all")
        assert settings.llm_enabled and settings.llm_api_key, "真实模型验收需要显式配置 LLM_ENABLED 和模型"
    else:
        settings = AgentSettings(chat_sample_ports=",".join(sorted(SOURCES - {stage})), llm_enabled=False)
    agent = AgentOrchestrator(settings=settings)
    monkeypatch.setattr("app.api.v1.chat.get_default_orchestrator", lambda: agent)
    sid = "p2-live-" + uuid4().hex
    folder = Path(__file__).resolve().parents[3] / "tmp" / "p2-acceptance"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stage}-{sid}.ndjson"
    print("P2 read-only evidence", path)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()),
                                     base_url="http://test", timeout=70) as http:
            async def ask(question, parent=None, selected=None):
                body = dict(contract_version=2, session_id=sid, message=question)
                if parent:
                    body["focus_ref"] = dict(turn_id=parent, result_id=selected)
                response = await http.post("/api/v1/chat/turn", json=body, headers={"Accept": "application/x-ndjson"})
                response.raise_for_status()
                events = [json.loads(line) for line in response.text.splitlines()]
                with path.open("a", encoding="utf-8") as file:
                    print(json.dumps(dict(stage=stage, request=body, events=events), ensure_ascii=False), file=file)
                assert [e["type"] for e in events if e["type"] in ("final", "error")] == ["final"]
                return events[-1]["data"]

            if stage == "mysql":
                from scripts.p2_replay import BASIC, REFERENCE

                for (question, _, _), sql in zip(BASIC, REFERENCE, strict=True):
                    output, src = checked(await ask(question), "main", "mysql")
                    assert src["actual_source"].startswith("cpw_app.")
                    assert output["trace"][0]["engine"] == "mysql" and output["trace"][0]["sql"]
                    independent = await agent.ports.real.select("mysql", sql)
                    with path.open("a", encoding="utf-8") as file:
                        print(json.dumps(dict(stage=stage, question=question, reference_sql=sql,
                                              result=independent), ensure_ascii=False), file=file)
                    expected = [tuple(r.values()) for r in independent["rows"]]
                    rows = [tuple(r.values()) for r in output["table"]["rows"]]
                    assert len(expected) == len(rows)
                    for actual, ref in zip(sorted(rows), sorted(expected), strict=True):
                        assert actual == pytest.approx(ref, abs=1e-6), question
                    if "ORDER BY" in sql:
                        assert [row[-1] for row in rows] == sorted((row[-1] for row in rows), reverse=True)
            if stage in ("joint", "joint_model", "hbase"):
                first = await ask(CURVE)
                curve, src = checked(first, "main", "hbase")
                assert src["actual_source"].startswith("HBase ")
                assert [r["slot"] for r in curve["table"]["rows"]] == list(range(1, 97))
                assert src["window"]["date"] == "2026-09-07" and src["coverage"]["rows"] == 96
                assert curve["trace"][0]["row_count"] == 96
                if stage == "hbase":
                    grid = os.getenv("P2_LIVE_GRID", "125_120")
                    snapshot, _ = checked(await ask(f"用 HBase 查网格 {grid} 最新快照"), "main", "hbase")
                    assert snapshot["table"]["rows"][0]["grid_id"] == grid
                    return
            if stage == "hive":
                answer = await ask("用 Hive 查询长海路街道 9 月 7 日 19 点 30 分的充电负荷")
                output, src = checked(answer, "main", "hive")
                assert src["actual_source"].startswith("HiveServer2 ")
                assert output["trace"][0]["params"] and output["trace"][0]["sql"]
                independent = await agent.ports.real.select("hive",
                    "SELECT SUM(p.charge_load_kw) AS kw FROM dws_panel AS p JOIN dim_grid AS g "
                    "ON g.grid_id=p.grid_id WHERE p.`date`=:day AND p.slot=:slot AND g.district=:d AND g.street=:s "
                    "AND p.missing_power=0 LIMIT 1", {"day": "2026-09-07", "slot": 79, "d": "杨浦区", "s": "长海路街道"})
                assert output["table"]["rows"][0]["charge_load_kw"] == pytest.approx(independent["rows"][0]["kw"])
            if stage == "realtime":
                output, src = checked(await ask("长海路街道最新完整窗口的负荷"), "current", "realtime")
                assert src["window"]["completed"] and src["window"]["timezone"] == "Asia/Shanghai"
                assert output["window"]["window_end"].endswith("+08:00")
            if stage == "forecast":
                for length, label in ((1, "下个时段"), (4, "未来四个时段")):
                    data = await ask(f"长海路街道最新窗口之后{label}有过载风险吗？")
                    output, src = checked(data, "risk", "forecast")
                    assert output["window"]["target_slots"] == list(range(80, 80 + length))
                    assert output["facts"]["batch_id"] == src["coverage"]["batch_id"]
                    assert len(output["facts"]["slots"]) == length
            if stage in ("joint","joint_model"):
                second = await ask(COMPARE, first["turn_id"], curve["result_id"])
                checked(second, "comparison", "realtime")
                comparison, _ = checked(second, "comparison", "mysql")
                risk, _ = checked(second, "risk", "forecast")
                assert risk["window"]["origin_slot"] == comparison["window"]["slot"]
                third = await ask(COMMON, second["turn_id"], comparison["result_id"])
                fixed, _ = checked(third, "comparison", "mysql")
                assert fixed["window"] == comparison["window"] and len(third["outputs"]) == 1
                assert third["usage"]["reads"] == 1
                assert fixed["facts"]["common_count"] > 0
                # Only this date and slot have the independently calculated course reference.
                if (comparison["window"]["date"], comparison["window"]["slot"]) == ("2026-09-07", 79):
                    assert comparison["facts"]["change_pct"] == -4.04
                    assert fixed["facts"]["common_count"] == 34 and fixed["facts"]["change_pct"] == 1.56
                    assert risk["facts"]["grid_count"] == 40 and risk["window"]["target_slots"] == [80]
            if stage == "model":
                auto = await ask(OPEN)
                assert auto["outputs"], auto["answer"]
                output = auto["outputs"][0]
                assert output["query_method"] == "model_sql", auto["answer"]
                expected = agent.ports.sample.db.execute(
                    "SELECT build_year, SUM(rated_power_kw) FROM dim_pile_info GROUP BY build_year "
                    "ORDER BY SUM(rated_power_kw) DESC LIMIT 1"
                ).fetchone()
                rows = output["table"]["rows"]
                assert str(rows[0]["build_year"]) == str(expected[0])
                assert any(isinstance(v, (float, int)) and v == pytest.approx(expected[1])
                           for k,v in rows[0].items() if k != "build_year")
                assert auto["outputs"][0]["status"] == "ok" and "sql" in auto["usage"]["stages"]
                first = await ask("把长海路街道七号全天每一刻钟的充电功率画成折线")
                assert first["outputs"] and first["outputs"][0]["table"]["row_count"] == 96, first["answer"]
                second = await ask("这里刚结束的用电读数单列，再跟往常三日相同刻度比一比")
                assert "main" in second["usage"]["stages"]
                assert any(o["status"] == "ok" for o in second["outputs"])
    asyncio.run(run())
