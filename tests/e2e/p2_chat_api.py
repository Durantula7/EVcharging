"""Run the browser test API in its own process with an isolated session database."""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import uvicorn


async def mixed_decision(system, payload, purpose):
    """Replay just the two model decisions. HTTP, tools, failures and persistence are real."""
    if purpose == "data_plan":
        return dict(tool="query_standard_metric", arguments=dict(metric="energy_kwh", date="2026-09-07"))
    if not payload["observations"]:
        return dict(action="call", calls=[
            dict(tool="query_data", arguments=dict(
                objective="用 Hive 查杨浦区历史充电量", scope=dict(date="2026-09-07", district="杨浦区"))),
            dict(tool="analyze_forecast_risk", arguments=dict(
                objective="查询滚动预测负荷", method="series",
                scope=dict(date="2026-09-07", slot=73, district="浦东新区"))),
        ])
    refs = [card["result_id"] for card in payload["observations"] if card["status"] == "ok"]
    return dict(action="answer", answer="已核实的结果见明细。", refs=refs)


def live_observer(agent, history):
    from openai.resources.chat.completions import AsyncCompletions

    from app.agents.hive.mysql_ro import AgentPorts
    from app.agents.storage import get_chat_history_store

    cfg, client = agent.settings, agent.llm_client
    if not (client.is_configured and client.model.startswith("deepseek-")
            and client.base_url.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
            and isinstance(agent.ports, AgentPorts) and not cfg.sample_sources and not agent.decide
            and cfg.mysql_ro_user == "cpw_ro" and Path(get_chat_history_store().db_path) == history):
        raise SystemExit("Live browser test requires DeepSeek, read-only MySQL and isolated history.")
    reference = asyncio.run(agent.ports.select(
        "mysql", "SELECT SUM(pile_count) AS total FROM dim_station_info", timeout_s=10, limit=1))
    history.with_suffix(".total").write_text(str(int(reference["rows"][0]["total"])), encoding="utf-8")
    create = AsyncCompletions.create

    async def record(client, *args, **kwargs):
        response = await create(client, *args, **kwargs)
        # Only persist model IDs returned by the provider, never prompts or credentials.
        with history.with_suffix(".models").open("a", encoding="utf-8") as out:
            out.write(json.dumps(response.model) + "\n")
        return response

    return patch.object(AsyncCompletions, "create", record)


def main(scenario, port):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
    if scenario == "live_deepseek" and (env_file := os.getenv("P2_E2E_ENV_FILE")):
        from dotenv import load_dotenv

        if not load_dotenv(env_file, encoding="utf-8-sig"):
            raise SystemExit("Could not read P2_E2E_ENV_FILE")
    from app.main import app

    options = dict(host="127.0.0.1", port=int(port), lifespan="off")
    if scenario in {"mixed", "live_deepseek"}:
        from app.agents.orchestrator import get_default_orchestrator

        agent = get_default_orchestrator()
        if scenario == "live_deepseek":
            with live_observer(agent, Path(os.environ["CHAT_HISTORY_DB_PATH"])):
                uvicorn.run(app, **options)
            return
        agent.decide = mixed_decision
    uvicorn.run(app, **options)


if __name__ == "__main__":
    main(*sys.argv[1:])
