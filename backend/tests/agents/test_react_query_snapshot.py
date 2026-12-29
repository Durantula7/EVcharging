"""Verify the project snapshot end to end without an online model or cluster."""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.agents.llm import LLMClient
from app.agents.orchestrator import AgentOrchestrator, ChatTurnRequest
from app.agents.settings import AgentSettings
from scripts.p2_snapshot import ROOT, make_snapshot_ports


CASES = json.loads((ROOT / "docs/p2-react/acceptance-40.json").read_text(encoding="utf-8"))["cases"]
SNAPSHOTS = {case["id"]: case["messages"] for case in CASES if case["source"] == "snapshot"}


@pytest.fixture(scope="module")
def ports():
    pytest.importorskip("pandas")
    try:
        ports = make_snapshot_ports()
    except FileNotFoundError as exc:
        pytest.skip(f"缺少本地项目原始快照 {exc.filename}")
    yield ports
    ports.db.close()


@pytest.mark.parametrize("case", list(SNAPSHOTS))
def test_grid_snapshot_sql(ports, case, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "history.sqlite"))
    agent = AgentOrchestrator(ports=ports, settings=AgentSettings(_env_file=None, llm_enabled=False))
    session = tmp_path.name
    ports.calls.clear()

    async def ask(message):
        result = await agent.handle_turn(ChatTurnRequest(message=message, session_id=session))
        assert result.data.status == "answered", result.data.answer
        data = result.data.model_dump()
        if data["outputs"]:
            assert result.meta.mode == "mock"
            sql = data["outputs"][0]["sql"]
            assert sql and ports._rows(sql) == data["table"]["rows"]
        return data

    async def run():
        messages = SNAPSHOTS[case]
        data = await ask(messages[0])
        assert len(ports.calls) == 1
        rows = data["table"]["rows"]
        if case in ("R01", "R03"):
            expected = ports._rows(
                "SELECT date, SUM(energy_kwh) total FROM ads_grid_heatmap WHERE date BETWEEN ? AND ? "
                "GROUP BY date ORDER BY date", ("2026-09-03", "2026-09-05")
            )
            assert [row["date"] for row in rows] == [r["date"] for r in expected]
            assert [row["energy_kwh"] for row in rows] == pytest.approx([r["total"] for r in expected])
            assert [row["energy_kwh"] for row in rows] == pytest.approx(
                [2545088.13, 2565085.60, 2100236.15], abs=.0051
            )
            best = "2026-09-04" if case == "R01" else "2026-09-05"
            assert data["outputs"][0]["facts"]["extreme_date"] == best
            assert "BETWEEN" in ports.calls[0]["sql"]
            return

        def verify_ranking(turn, expected_names, district=None):
            field = "street" if district else "district"
            reference = ports._rows(
                f"SELECT {field} name, SUM(energy_kwh) total FROM ads_grid_heatmap "
                "JOIN dim_grid USING(grid_id) WHERE date=? " + ("AND district=? " if district else "") +
                f"GROUP BY {field} ORDER BY total DESC LIMIT 5",
                ("2026-09-07", district) if district else ("2026-09-07",)
            )
            actual = turn["table"]["rows"]
            assert [r[field] for r in actual] == [r["name"] for r in reference] == expected_names
            assert [r["energy_kwh"] for r in actual] == pytest.approx([r["total"] for r in reference])
            positions = [turn["answer"].index(name) for name in expected_names]
            assert positions == sorted(positions)
            assert "LIMIT 5" in ports.calls[-1]["sql"]
            if district:
                assert district in ports.calls[-1]["params"].values()

        if case in ("M01", "U01"):
            verify_ranking(data, ["张江镇", "高桥镇", "三林镇", "康桥镇", "高东镇"], "浦东新区")
            assert "街镇" in data["answer"]
            if case == "M01":
                second = await ask(messages[1])
                verify_ranking(second, ["新虹街道", "华漕镇", "七宝镇", "虹桥镇", "梅陇镇"], "闵行区")
            return
        verify_ranking(data, ["杨浦区", "浦东新区", "徐汇区", "普陀区", "静安区"])
        if case == "M06":
            # A local model double can verify reference availability, not language quality.
            agent.llm_client = LLMClient(enabled=True, api_key="local-test", model="test")

            async def answer(_system, payload, **_):
                current = json.loads(payload)
                active = current["active_state"]
                assert active["turn_id"] == data["turn_id"]
                names = [entity["district"] for entity in active["entities"]]
                text = f"榜首是{names[0]}。第二名是{names[1]}。" if "答辩" in current["message"] else names[1]
                return {"action": "direct", "direct_reply": text, "reply_refs": [active["primary_output_id"]]}

            with patch("app.agents.graph.nodes.understand.generate_json", new=answer):
                for message in messages[1:]:
                    result = await ask(message)
                    assert not result["outputs"] and "浦东新区" in result["answer"]
                    assert len(ports.calls) == 1

    asyncio.run(run())
