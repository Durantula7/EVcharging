"""Verify the project snapshot end to end without an online model or cluster."""
import asyncio
import json
from pathlib import Path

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
    async def decide(_system, payload, purpose):
        if purpose == "main":
            obs = payload.get("observations") or []
            q = payload["question"]
            if obs:
                return dict(action="answer", answer=obs[-1]["answer"],
                            refs=[o["result_id"] for o in obs])
            if case == "M06" and q in SNAPSHOTS[case][1:]:
                focus = payload["focus"]
                assert "浦东新区" in focus["answer"]
                text = "榜首是杨浦区。第二名是浦东新区。" if "答辩" in q else "浦东新区"
                return dict(action="answer", answer=text, refs=[focus["result_id"]])
            if q == "闵行区呢？":
                assert payload["conditions"]["district"] == "浦东新区"
                q = "闵行区充电量前五街镇"
            return dict(action="call", calls=[dict(tool="query_data", arguments={"objective": q})],
                        return_direct=True)
        assert purpose == "data_plan"
        q = payload["objective"]
        args = {"metric": "energy_kwh"}
        if case in ("R01", "R03"):
            args.update(group_by=["date"], date_range=["2026-09-03", "2026-09-05"],
                        intent="time", direction="DESC" if case == "R01" else "ASC")
        else:
            args.update(group_by=["district"], intent="ranking", direction="DESC", top_n=5)
            if case in ("M01", "U01"):
                args.update(group_by=["district", "street"], district="闵行区" if "闵行" in q else "浦东新区")
        return {"tool": "query_standard_metric", "arguments": args}

    agent = AgentOrchestrator(ports=ports, decide=decide, llm_client=LLMClient(enabled=False),
                              settings=AgentSettings(_env_file=None, llm_enabled=False))
    session = tmp_path.name
    ports.calls.clear()

    async def ask(message):
        result = await agent.handle_turn(ChatTurnRequest(contract_version=2, message=message, session_id=session))
        assert result.data.status == "answered", result.data.answer
        data = result.data.model_dump()
        if data["outputs"]:
            assert result.meta.mode == "mock"
            sql = data["outputs"][0]["sql"]
            assert sql and ports._rows(sql) == data["outputs"][0]["table"]["rows"]
        return data

    async def run():
        messages = SNAPSHOTS[case]
        data = await ask(messages[0])
        assert len(ports.calls) == 1
        rows = data["outputs"][0]["table"]["rows"]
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
            actual = turn["outputs"][0]["table"]["rows"]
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
            for message in messages[1:]:
                result = await ask(message)
                assert not result["outputs"] and "浦东新区" in result["answer"]
                assert len(ports.calls) == 1

    asyncio.run(run())
