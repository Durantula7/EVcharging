"""Run billable DeepSeek turns through the real chat HTTP route with isolated SQLite.

python -B -X utf8 scripts/p2_live_deepseek.py --env-file ../.env --out tmp/live.jsonl "首问" "追问"
Use --independent to start a new session per question, or --input with JSONL rows
{"session":"A","id":"A1","question":"...","context":{}}. Optional focus:[1,1] selects
the first result of the first request in A. resume:"switch_mysql" resumes the prior turn.
The exit code checks collection integrity, not business correctness. Inspect each data
payload against an independent reference. ASGI send timings exclude network and UI.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from openai.resources.chat.completions import AsyncCompletions

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]


def elapsed(start):
    return round((time.monotonic() - start) * 1000, 1)


def request_for(case, sid, history):
    body = dict(contract_version=2, session_id=sid, client_turn_id=uuid4().hex, message=case["question"])
    if "context" in case:
        body["context"] = case["context"]
    if "focus" in case:
        turn, index = case["focus"]
        if turn < 1 or index < 1:
            raise ValueError("focus is one-based")
        source = history[turn - 1]
        body["focus_ref"] = dict(turn_id=source["turn_id"], result_id=source["outputs"][index - 1]["result_id"])
    for kind in ("resume", "followup"):
        if kind in case:
            body[kind] = dict(turn_id=history[-1]["turn_id"], choice_id=case[kind])
    return body


async def collect(app, body):
    # ASGITransport joins the whole HTTP response before returning it. Time chunks
    # at the ASGI boundary instead. Disable gzip so NDJSON separators remain visible.
    times = []
    buffer = b""
    started = time.monotonic()

    async def timed_app(scope, receive, send):
        async def timed_send(event):
            nonlocal buffer
            if event["type"] == "http.response.body" and scope["method"] == "POST":
                buffer += event.get("body", b"")
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if line.strip():
                        times.append(elapsed(started))
            await send(event)

        await app(scope, receive, timed_send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=timed_app), base_url="http://test",
                                 headers={"Accept-Encoding": "identity"}) as http:
        response = await http.post("/api/v1/chat/turn", json=body, headers={"Accept": "application/x-ndjson"})
        record = dict(http=response.status_code, ms=elapsed(started), persisted=False)
        if response.status_code != 200:
            record["error"] = response.json().get("error", {}).get("code")
            return record
        events = [json.loads(line) for line in response.content.splitlines() if line.strip()]
        types = [event["type"] for event in events]
        if (not events or types[0] != "start" or types[-1] != "final"
                or types.count("final") + types.count("error") != 1):
            record.update(error=(events[-1].get("error", {}).get("code") if events else None) or "INVALID_STREAM")
            return record
        final = events[-1]
        data = final["data"]
        identities = ("session_id", "turn_id", "request_id")
        valid = all(all(e[k] == final[k] for k in identities) for e in events)
        final_cards = {c["result_id"]: c for c in data["outputs"]}
        valid &= (types.count("start") == 1 and len(final_cards) == len(data["outputs"])
                  and final["request_id"] == final["meta"]["request_id"] and data["contract_version"] == 2)
        valid &= all(final_cards.get(e["output"]["result_id"]) == e["output"] for e in events
                     if e["type"] == "result" and e["output"]["status"] in {"ok", "partial", "empty"})
        timeline = [dict(type=e["type"], ms=ms, result_id=e.get("output", {}).get("result_id"),
                         status=e.get("output", {}).get("status")) for e, ms in zip(events, times, strict=True)]
        first = next((e["ms"] for e in timeline if e["type"] == "result" and e["status"] == "ok"), None)
        detail = await http.get("/api/v1/chat/sessions/" + body["session_id"])
        saved = detail.json()["data"]["session"]["turns"]
        record.update(data=data, meta=final["meta"], events=timeline, first_card_ms=first,
                      stream_ok=valid and data["turn_id"] == final["turn_id"]
                      and data["session_id"] == body["session_id"] == final["session_id"],
                      persisted=any(t["turn_id"] == data["turn_id"] and t["result"] == data for t in saved))
        return record


async def run(cases, options, db):
    from app.agents import llm
    from app.agents.data_agent import agent as planner
    from app.agents.hive.mysql_ro import AgentPorts
    from app.agents.hive.warehouse import close_all_hive_pools
    from app.agents.orchestrator import get_default_orchestrator
    from app.agents.storage import get_chat_history_store, reset_chat_history_store
    from app.main import create_app

    app = create_app()
    agent = get_default_orchestrator()
    cfg, model = agent.settings, agent.llm_client
    if not (model.is_configured and model.model.startswith("deepseek-") and
            model.base_url.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}):
        raise SystemExit("Requires an enabled DeepSeek model at the official API endpoint.")
    if (cfg.sample_sources or not isinstance(agent.ports, AgentPorts) or agent.decide
            or cfg.mysql_ro_user != "cpw_ro" or cfg.hive_ro_user != "cpw_ro"
            or Path(get_chat_history_store().db_path) != db):
        raise SystemExit("Requires real read-only ports and an isolated session store.")

    # Observe actual SDK responses, never prompts, reasoning, keys or headers.
    stage = ContextVar("stage", default="unknown")
    count, create = llm._count_request, AsyncCompletions.create
    calls = []

    def count_request(purpose):
        stage.set(purpose)
        count(purpose)

    async def capture(client, *args, **kwargs):
        start = time.monotonic()
        call = dict(stage=stage.get(), model=None)
        calls.append(call)
        try:
            reply = await create(client, *args, **kwargs)
            choice = reply.choices[0]
            call.update(model=reply.model, finish=choice.finish_reason,
                        tools=[t.function.name for t in choice.message.tool_calls or []],
                        tokens=getattr(reply.usage, "total_tokens", None))
            return reply
        except Exception as exc:
            call.update(error=type(exc).__name__, http=getattr(exc, "status_code", None))
            raise
        finally:
            call["ms"] = elapsed(start)

    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    changed = subprocess.check_output(["git", "status", "--porcelain", "--", "backend/app"], cwd=ROOT)
    secrets = {json.dumps(value, ensure_ascii=False)[1:-1] for value in
               (model.api_key, model.session_id, cfg.mysql_ro_password, cfg.hive_ro_password)
               if value and len(value) >= 8}
    settings = dict(model=model.model, hive=cfg.hive_enabled, hbase=cfg.hbase_enabled,
                    turn_timeout=cfg.chat_turn_timeout_sec, hive_timeout=cfg.hive_query_timeout_sec,
                    mysql_timeout_ms=cfg.mysql_max_execution_time_ms)
    sessions = defaultdict(lambda: "live-" + uuid4().hex)
    history = defaultdict(list)
    valid, online = True, False
    options.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with (options.out.open("x", encoding="utf-8") as out, patch.object(llm, "_count_request", count_request),
              patch.object(AsyncCompletions, "create", capture),
              patch.object(planner, "_local", wraps=planner._local) as local_plan):
            for n, case in enumerate(cases, 1):
                calls = []
                local_plan.reset_mock()
                group = n if options.independent else case.get("session", "default")
                row = dict(id=case.get("id", n), session=group, question=case["question"], commit=revision,
                           backend_dirty=bool(changed),
                           utc=datetime.now(timezone.utc).isoformat(), settings=settings, calls=calls)
                try:
                    body = request_for(case, sessions[group], history[group])
                    row.update(request=body)
                    row.update(await collect(app, body))
                except Exception as exc:
                    row["error"] = type(exc).__name__
                data = row.get("data", {})
                history[group].append(data)
                usage = data.get("usage", {})
                stages = [c["stage"] for c in calls]
                genuine = bool(calls) and all((c["model"] or "").startswith("deepseek-") for c in calls)
                online |= genuine and "main" in stages
                row["local_plans"] = local_plan.call_count
                degraded = bool(local_plan.called or usage.get("failures") or (calls and not genuine)
                                or llm.FALLBACK_NOTICE in data.get("answer", ""))
                live = genuine and not degraded
                modes = {s["mode"] for c in data.get("outputs", []) for s in c.get("sources", [])}
                row.update(degraded=degraded, deepseek=live, status=data.get("status"), source_modes=sorted(modes),
                           engines=[r["engine"] for r in data.get("read_log", [])])
                valid &= bool(row.get("stream_ok") and row.get("persisted") and not degraded
                              and not modes.intersection({"mock", "placeholder"})
                              and usage.get("stages") == stages and usage.get("calls") == len(calls))
                text = json.dumps(row, ensure_ascii=False)
                for secret in secrets:
                    text = text.replace(secret, "[REDACTED]")
                out.write(text + "\n")
                out.flush()
                print(n, row.get("error") or row["status"], "DeepSeek", live, stages, row["engines"],
                      "first/ms", row.get("first_card_ms"), row.get("ms"), "saved", row.get("persisted"), flush=True)
                if any(c.get("http") in (401, 402, 403) for c in calls):
                    break
    finally:
        await llm.close_llm_client_pool()
        close_all_hive_pools()
        reset_chat_history_store()
    return 0 if valid and online else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Optional .env, process variables take precedence")
    parser.add_argument("--out", type=Path, required=True, help="New local JSONL file with business evidence")
    parser.add_argument("--independent", action="store_true")
    parser.add_argument("--input", type=Path, help="JSONL cases instead of positional questions")
    parser.add_argument("questions", nargs="*")
    options = parser.parse_args()
    if bool(options.input) == bool(options.questions):
        parser.error("Specify either questions or --input.")
    if options.env_file and not load_dotenv(options.env_file, encoding="utf-8-sig"):
        parser.error("Could not read the environment file.")
    cases = ([json.loads(line) for line in options.input.read_text("utf-8-sig").splitlines() if line.strip()]
             if options.input else [{"question": q} for q in options.questions])
    if not cases or any(not isinstance(c.get("question"), str) or not c["question"].strip() for c in cases):
        parser.error("Each case requires a nonempty question.")
    with tempfile.TemporaryDirectory(prefix="p2-live-") as folder:
        db = Path(folder).resolve() / "isolated.db"
        os.environ["CHAT_HISTORY_DB_PATH"] = str(db)
        return asyncio.run(run(cases, options, db))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        sys.exit(main())
    except Exception as exc:
        sys.exit(f"Cannot collect live evidence ({type(exc).__name__}). Check config and output path.")
