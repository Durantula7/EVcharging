"""M1. Run DB-backed fault and cross-worker checks without contacting any language model."""
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from turns import CASES, ROOT

os.environ.update(LLM_ENABLED="false", CHAT_HISTORY_DB_PATH=":memory:")


def client():
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.agents.orchestrator import get_default_orchestrator
    agent = get_default_orchestrator()
    assert not agent.settings.sample_sources and agent.settings.mysql_ro_user == "cpw_ro"
    return TestClient(create_app()), agent


def post(http, sid, q, **extra):
    return http.post("/api/v1/chat/turn",json=dict(
        contract_version=2,session_id=sid,message=q,**extra))


def database_failures():
    from app.agents.hive.mysql_ro import DataSourceTimeoutError
    from app.agents.storage import get_chat_history_store
    http, agent = client()
    calls, plans = [], []
    async def slow(engine, sql, *args, **kwargs):
        calls.append(engine)
        raise DataSourceTimeoutError("Hive 查询执行超时")
    async def plan(system, payload, purpose):
        plans.append(purpose)
        if purpose == "data_plan":
            return dict(tool="query_standard_metric",arguments=dict(metric="veh_count",intent="aggregate"))
        return dict(action="call",calls=[dict(tool="query_data",arguments=dict(
            objective=("9月1日全市车流量合计" if payload["observations"] else "查9月1日全市车流量总量"),
            source={"required":"hive"},scope={"date":"2026-09-01"}))])
    with patch.object(agent.ports,"select",slow), patch.object(agent,"decide",plan):
        data = post(http,"hive",CASES["B3"][0]).json()["data"]
        assert calls==["hive"] and plans.count("data_plan")==1, (calls,plans)
        assert data["status"]=="failed" and data["usage"]["reads"]==1 and len(data["outputs"])==1
        assert any(p["status"]=="skipped" for p in data["progress"])
        print("B4",data["status"],calls,plans,"one card, retry skipped")
    for kind in ["disabled","timeout","unavailable","rate_limit","parse","payment_required"]:
        class PaymentError(Exception):
            status_code = 402
        async def fail(**options):
            raise dict(timeout=TimeoutError, unavailable=ConnectionError,
                       rate_limit=RuntimeError("429"), parse=ValueError, payment_required=PaymentError)[kind]
        fake = SimpleNamespace(is_configured=kind!="disabled", timeout_sec=2, model="controlled",
                               base_url="https://api.deepseek.com", get_async_client=lambda:SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=fail))))
        with patch.object(agent,"llm_client",fake):
            result = post(http,kind,CASES["B5"][0]).json()["data"]
        saved = get_chat_history_store().get_turn(kind,result["turn_id"])["result"]
        assert result["usage"] == saved["usage"] and result["status"]=="answered"
        assert result["usage"]["reads"]==1 and "20,832,904" in result["answer"], result["answer"]
        assert result["usage"]["calls"] == int(kind!="disabled")
        assert any(p["detail"]=="模型失败："+kind for p in result["progress"])
        print("B5",kind,"1 MySQL, 20,832,904, persisted")


def worker(path, role, turn=None):
    os.environ["CHAT_HISTORY_DB_PATH"] = str(path)
    http, _ = client()
    if role=="start":
        r=post(http,"clarify",CASES["A9"][0]).json()["data"]
        assert r["status"]=="clarify" and not r["usage"]["reads"]
    elif role in ("resume","replay"):
        response=post(http,"clarify","city",resume=dict(turn_id=turn,choice_id="city"))
        if role=="replay":
            assert response.status_code==409 and response.json()["error"]["code"]=="PAUSE_EXPIRED"
            return os.getpid(),409
        r=response.json()["data"]
        assert r["status"]=="answered" and r["usage"]["reads"]==4 and "184,043.22" in r["answer"]
    else:
        response=post(http,"historical",CASES["E1"][0],client_turn_id="one_single_point")
        r=response.json()["data"]
        assert r["status"]=="answered" and "29,803.10" in r["answer"]
        assert r["outputs"][0]["facts"]["data_freshness"]["channel"]=="history"
    return os.getpid(),r["turn_id"]


if __name__=="__main__":
    database_failures()
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(prefix="m1workers-",dir=ROOT/"tmp") as tmp:
        db = Path(tmp)/"requests.db"
        with (ProcessPoolExecutor(max_workers=1,mp_context=get_context("spawn")) as a,
              ProcessPoolExecutor(max_workers=1,mp_context=get_context("spawn")) as b):
            pid1, turn = a.submit(worker,db,"start").result()
            pid2, _ = b.submit(worker,db,"resume",turn).result()
            assert pid1!=pid2 and a.submit(worker,db,"replay",turn).result()[1]==409
            print("A9 worker1 -> worker2 confirmed, repeat 409")
            assert a.submit(worker,db,"point").result()[1]==b.submit(worker,db,"point").result()[1]
            print("E1 two workers, same turn, 29,803.10 kW")
