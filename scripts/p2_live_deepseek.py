"""Run billable DeepSeek turns through the real chat HTTP route with isolated SQLite.

python -B -X utf8 scripts/p2_live_deepseek.py --env-file ../.env --out tmp/live.jsonl "首问" "追问"
Use --independent to start a new session per question, or --input with JSONL rows
{"session":"A","id":"A1","question":"...","context":{}}. Optional focus:[1,1] selects
the first result of the first request in A. resume:"switch_mysql" resumes the prior turn,
followup:"switch_mysql" starts a new one. Specify required_stages:["main","data_plan"] for
a dual-model check, or [] for an expected host-only action. Repeated stages are counted.
Default: require main except for explicit confirmations and verified historical reuse.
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
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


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
    if "resume" in body:
        del body["client_turn_id"]
    return body


def stream_matches(events, body, request_id):
    if not events or events[0].get("type") != "start" or events[-1].get("type") != "final":
        return False
    first, final = events[0], events[-1]
    data = final["data"]
    if (first.get("contract_version") != 2 or data.get("contract_version") != 2
            or not request_id or request_id != final["meta"]["request_id"]
            or body["session_id"] != data["session_id"] or not data["turn_id"]):
        return False
    if body.get("resume") and body["resume"]["turn_id"] != data["turn_id"]:
        return False
    if body.get("followup") and body["followup"]["turn_id"] == data["turn_id"]:
        return False
    if any(e["type"] not in {"progress", "heartbeat", "result"} for e in events[1:-1]):
        return False
    if any(e["request_id"] != request_id or e["session_id"] != data["session_id"]
           or e["turn_id"] != data["turn_id"] for e in events):
        return False
    # Execution order can differ from display order. Both lists must identify
    # the same complete cards, including failed attempts shown to the client.
    streamed = [e["output"] for e in events if e["type"] == "result"]
    published = {card["result_id"]: card for card in streamed if card.get("result_id")}
    final_cards = {card["result_id"]: card for card in data["outputs"] if card.get("result_id")}
    return len(streamed) == len(published) == len(data["outputs"]) and published == final_cards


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
        if buffer.strip():
            times.append(elapsed(started))
        events = [json.loads(line) for line in response.content.splitlines() if line.strip()]
        types = [event["type"] for event in events]
        if (not events or types[0] != "start" or types[-1] != "final"
                or types.count("final") + types.count("error") != 1):
            record.update(error=(events[-1].get("error", {}).get("code") if events else None) or "INVALID_STREAM")
            return record
        final = events[-1]
        data = final["data"]
        valid = stream_matches(events, body, response.headers.get("X-Request-Id"))
        timeline = [dict(type=e["type"], ms=ms, result_id=e.get("output", {}).get("result_id"),
                         status=e.get("output", {}).get("status")) for e, ms in zip(events, times, strict=True)]
        first = next((e["ms"] for e in timeline if e["type"] == "result" and e["status"] == "ok"), None)
        detail = await http.get("/api/v1/chat/sessions/" + body["session_id"])
        saved = detail.json()["data"]["session"]["turns"]
        record.update(data=data, meta=final["meta"], events=timeline, first_card_ms=first,
                      stream_ok=valid,
                      persisted=any(t["turn_id"] == data["turn_id"] and t["result"] == data for t in saved))
        return record


def observe_turn(row, case, history, local_plans, fallback_notice):
    """Check collection and provenance only. Even flawless collection can contain a wrong answer."""
    data = row.get("data") or {}
    usage = data.get("usage") or {}
    cards, reads = data.get("outputs", []), data.get("read_log", [])
    calls = row["calls"]
    stages = [c["stage"] for c in calls]
    matched = usage.get("stages") == stages and usage.get("calls") == len(calls)
    read_ids = [r.get("read_id") for r in reads]
    reads_ok = usage.get("reads", 0) == len(read_ids) == len(set(read_ids)) and all(read_ids)
    genuine = bool(calls) and all((c.get("model") or "").startswith("deepseek-")
                                  and c.get("finish") in {"stop", "tool_calls"} and not c.get("error") for c in calls)
    prior = {(t["turn_id"], c["result_id"]) for t in history for c in t.get("outputs", []) if c.get("status") == "ok"}
    links = [(c.get("facts") or {}).get("reused_from") or {} for c in cards]
    reuse = bool(cards and not reads and all((r.get("turn_id"), r.get("result_id")) in prior for r in links))
    confirmation = next((k for k in ("resume", "followup") if row.get("request", {}).get(k)), None)
    required = case.get("required_stages", [] if confirmation or reuse else ["main"])
    missing = list((Counter(required) - Counter(stages)).elements())
    path = confirmation or ("history_reuse" if reuse else
                            "main_and_data" if {"main", "data_plan"} <= set(stages) else
                            "main_only" if "main" in stages else "other_model" if calls else "host_only")
    modes = {source.get("mode") or "unknown" for card in cards for key in ("sources", "evidence")
             for source in card.get(key, [])}
    meta = row.get("meta", {})
    fallbacks = [c["result_id"] for c in cards if (c.get("facts") or {}).get("data_fallback")]
    degraded = bool(local_plans or usage.get("failures") or (calls and not genuine)
                    or fallback_notice in data.get("answer", "") or fallbacks)
    sources_ok = (modes <= {"real", "replay"} and meta.get("mode") in {"real", "replay"}
                  and all(c.get("sources") or c.get("evidence") for c in cards if c.get("status") == "ok")
                  and not meta.get("placeholder"))
    ok = bool(row.get("stream_ok") and row.get("persisted") and matched and not missing
              and not degraded and sources_ok and reads_ok)
    return dict(local_plans=local_plans, degraded=degraded, deepseek=genuine and matched and not degraded,
                status=data.get("status"), source_modes=sorted(modes), engines=[r["engine"] for r in reads],
                model_path=path, required_stages=required, missing_stages=missing, data_fallbacks=fallbacks,
                usage_matches=matched, reads_ok=reads_ok, sources_ok=sources_ok, collection_ok=ok)


async def run(cases, options, db):
    from openai.resources.chat.completions import AsyncCompletions

    sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]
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
                row.update(observe_turn(row, case, history[group], local_plan.call_count, llm.FALLBACK_NOTICE))
                history[group].append(row.get("data", {}))
                stages = [c["stage"] for c in calls]
                online |= row["deepseek"] and "main" in stages
                valid &= row["collection_ok"]
                text = json.dumps(row, ensure_ascii=False)
                for secret in secrets:
                    text = text.replace(secret, "[REDACTED]")
                out.write(text + "\n")
                out.flush()
                print(n, row.get("error") or row["status"], "DeepSeek", row["deepseek"], stages, row["engines"],
                      "collection", row["collection_ok"], row["model_path"],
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
    for case in cases:
        stages = case.get("required_stages", [])
        if not isinstance(stages, list) or not all(isinstance(s, str) and s.strip() for s in stages):
            parser.error("required_stages must be a list of nonempty stage names.")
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
