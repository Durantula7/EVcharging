"""M1 E/F/I controls. Subcommands "live", "replay", "snapshot". See sources.md."""
from replay_sources import LOCAL_PORT, LocalBroker, RealtimeService, local_settings, publish
import asyncio
from datetime import datetime, timedelta
import json
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.agents.hive.mysql_ro import AgentPorts
from app.agents.llm import LLMClient
from app.agents.orchestrator import AgentOrchestrator
from app.agents.settings import AgentSettings
from app.agents.storage import get_chat_history_store
from app.api.v1 import forecast, realtime
from app.config import get_settings
from app.data_sources.mysql_repo import MySQLRepository
from app.schemas.chat import ChatTurnRequest

DAY, ST = "2026-09-07", "长海路街道"
Q = dict(E1="杨浦区 2026-09-07 18:00 的历史充电负荷是多少？", E2="2026-09-07 18:00 的历史车流量是多少？",
         E3="2026-09-07 18:00 的实时车流量是多少？", E4="长海路街道最新充电负荷是多少",
         E5="长海路街道最新实时充电负荷是多少", F1="杨浦区长海路街道 2026-09-07 18:00 的预测负荷是多少？",
         F2="杨浦区长海路街道 2026-09-07 18:00 的整日盲测预测负荷是多少？", F3a="那15分钟滚动呢", F3b="那浦东新区呢",
         F4="杨浦区长海路街道 2026-09-07 18:00 的整日盲测有过载风险吗？",
         F5="杨浦区长海路街道 2026-09-07 的整日盲测预测负荷曲线", F8="2026-09-07 18:00 全市预测负荷",
         A1="长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？",
         A4="长海路街道最新负荷比前五天同期怎样？", yes="需要", no="不用")
STREET = dict(district="杨浦区", street=ST)
TIME = dict(date=DAY, slot=73)
app = FastAPI()
app.include_router(realtime.router, prefix="/api/v1")
app.include_router(forecast.router, prefix="/api/v1")
client = TestClient(app)


def log(name, **kwargs):
    print(json.dumps(dict(test=name, **kwargs), default=str, ensure_ascii=False), flush=True)


def api(path, status=200, **params):
    result = client.get("/api/v1/" + path, params=params)
    if result.status_code != status:
        raise AssertionError((path, result.status_code, result.text[:300]))
    return result.json()


def realtime_api(label, expected=None, slot=None):
    p = dict(date=DAY, slot=slot) if slot else {}
    views = {v: api("realtime/" + v, **(p if v != "timeseries" else {}))
             for v in ("overview", "heatmap", "alerts", "timeseries")}
    states = {k: v["meta"]["stream_state"] for k, v in views.items()}
    overview = views["overview"]["data"]
    assert views["alerts"]["data"]["window"] == overview.get("window")
    metrics = {m: v["value"] for m, v in overview["metrics"].items()}
    if overview.get("window"):
        assert metrics["load_ratio"] is not None
        if not slot and overview["window"]["phase"] == "final":
            ratio = api("realtime/timeseries", metric="load_ratio", limit=1)["data"]["points"][-1]
            assert abs(ratio["value"] - metrics["load_ratio"]) < 1e-9
    series = views["timeseries"]["data"]
    heat = views["heatmap"]["data"]
    log(label, states=states, connection=overview["connection"], window=overview.get("window"),
        metrics=metrics, diff=overview["comparison"], alerts=views["alerts"]["data"]["total"],
        map_grids=heat.get("total_count"), trend=(series["points"] or [None])[-1])
    if expected:
        for k, v in views.items():
            if k == "timeseries" and slot:
                continue
            assert states[k] == expected and v["meta"]["stale"] == (expected == "stale")
            assert v["meta"].get("run_id") == overview["connection"].get("run_id")
        if expected == "waiting":
            assert not overview["window"] and not any(x is not None for x in metrics.values())
            assert not series["points"] and not views["alerts"]["data"]["items"]
            assert not heat.get("items") and not heat.get("total_count")
    return overview


def parity(repo, slot):
    ws = datetime.fromisoformat(DAY) + timedelta(minutes=(slot - 1) * 15)
    select = "SELECT grid_id,charge_load_kw,veh_count,charging_veh_count,missing_power,missing_vehicle FROM "
    rt = repo.fetch_all(select + "rt_grid_15min WHERE window_start=%s", (ws,))
    off = repo.fetch_all(select + "dws_panel WHERE date=%s AND slot=%s", (DAY, slot))
    assert len(rt) == len(off) == 5000
    a, b = [{r.pop("grid_id"): r for r in rows} for rows in (rt, off)]
    assert set(a) == set(b)
    err = {}
    for field in next(iter(a.values())):
        assert all((a[g][field] is None) == (b[g][field] is None) for g in a)
        diff = [a[g][field] - b[g][field] for g in a if a[g][field] is not None]
        err[field] = dict(max=max(map(abs, diff)), total=sum(diff), valid=len(diff))
    log(f"E8-{slot}", rows=len(rt), differences=err)
    assert all(abs(r["total"]) < .0001 and r["max"] < .0001 for r in err.values())


class AuditPorts(AgentPorts):
    async def select(self, engine, sql, *args, **kwargs):
        self.calls.append([engine, sql[:96]])
        return await super().select(engine, sql, *args, **kwargs)

    async def realtime_read(self, kind, filters=None):
        self.calls.append(["realtime", kind, filters])
        return await super().realtime_read(kind, filters)

    async def forecast_read(self, kind, filters=None):
        self.calls.append(["forecast", kind, filters])
        return await super().forecast_read(kind, filters)


async def ask(key, sid=None, *, fixed=False, divert=False):
    q = Q[key]
    settings = AgentSettings(llm_enabled=False, hive_enabled=False, hbase_enabled=False)
    assert settings.mysql_port == get_settings().mysql_port
    assert settings.mysql_ro_user == "cpw_ro" and str(get_chat_history_store().db_path) == ":memory:"
    ports = AuditPorts(settings)
    ports.calls = []
    prompts = []

    async def decide(system, payload, purpose):
        prompts.append(purpose)
        if purpose == "data_plan":
            return dict(tool="query_standard_metric", arguments=dict(
                metric="charge_load_kw" if key == "E1" else "veh_count", group_by=["slot"]))
        assert purpose == "main"
        observations = payload["observations"]
        if not observations or (divert and len(prompts) == 2 and not ports.calls):
            if key in ("E1", "E2") or divert and len(prompts) == 1:
                tool = "query_data"
                args = dict(scope={**TIME, **({"district": "杨浦区"} if key == "E1" else {})})
            else:
                tool = "compare_realtime_load"
                args = dict(scope=TIME if key == "E3" else STREET, metric="veh_count" if key == "E3" else "charge_load_kw",
                            window_mode="fixed" if key == "E3" else "latest", sample_policy="daily" if key == "A4" else "current")
            return dict(action="call", calls=[dict(tool=tool, arguments=dict(objective=q, **args))])
        ok = [c for c in observations if c["status"] in ("ok", "partial")]
        return dict(action="answer", answer="\n".join(c["answer"] for c in ok) or "无可用结果",
                    refs=[c["result_id"] for c in ok])

    agent = AgentOrchestrator(ports=ports, settings=settings, llm_client=LLMClient(enabled=False),
                              decide=decide if fixed or divert else None)
    data = (await agent.handle_turn(ChatTurnRequest(contract_version=2, session_id=sid or key, message=q))).data
    cards = []
    for c in data.outputs:
        card = c.model_dump(mode="json")
        table = card.get("table") or {}
        rows = table.get("rows", [])
        cards.append(dict(facts=c.facts, link=card.get("link"), chart=card.get("chart_type"),
                          table_count=len(rows), row=rows[0] if rows else None, window=card.get("window")))
    log(key, sid=sid, decision="divert" if divert else "fixed" if fixed else "offline",
        status=data.status, q=q, reads=data.usage.reads, calls=ports.calls, prompts=prompts, text=data.answer, cards=cards)
    if key == "E3" and settings.mysql_port == 3306 and data.status == "boundary":
        assert len(ports.calls) == 1 and ports.calls[0][0] == "realtime" and "未改用" in data.answer
        return data
    assert data.status == "answered", key
    if key == "no":
        assert not ports.calls and not cards
        return data
    card = cards[0]
    link, row, facts = card["link"], card["row"], card["facts"]
    if key in ("E1", "E2"):
        assert link["page"] == "history" and link["slot"] == 73 and facts["data_freshness"]["channel"] == "history"
        assert ("29,803.10" if key == "E1" else "333,959") in data.answer
    elif key in ("E3", "E4", "E5"):
        assert [r[0] for r in ports.calls] == ["realtime"] and link["page"] == "realtime"
        assert facts["data_freshness"]["channel"] == "realtime"
        if key == "E3":
            assert row["observed_count"] == 4134 and row["observed_vehicle_count"] == 4761
            assert row["missing_power_count"] == 866 and row["missing_vehicle_count"] == 239
            assert row["online_pile_count"] == 45652 and row["veh_count"] == 333959 and link["slot"] == 73
        elif settings.mysql_port == LOCAL_PORT:
            assert link["slot"] == 96 and link["street"] == ST and "508.30" in data.answer
    elif key.startswith("F"):
        exp = "blind" if key in ("F2","F4","F5") or key == "F3b" and sid == "blind" else "rolling"
        assert [r[0] for r in ports.calls] == ["forecast"] and link["experiment"] == exp
        assert link["slot"] == (0 if key == "F5" else 73) and facts["forecast_context"]["experiment"] == exp
        if key == "F3b":
            assert link["scope"] == "district" and link["focus"] == "浦东新区" and not link["street"]
            assert round(row["predicted_kw"],2) == (26325.91 if exp == "blind" else 26530.93)
        elif key == "F4":
            assert card["table_count"] == 40 and facts["queue_count"] == 1 and facts["overload_count"] == 0
        elif key == "F5":
            assert card["table_count"] == 96 and card["chart"] == "line"
        elif key == "F8":
            assert row["valid_count"] == 4132 and round(row["predicted_kw"],2) == 201916.41
        else:
            assert link["street"] == ST and card["chart"] == "single" and row["valid_count"] == 37
            assert round(row["predicted_kw"],2) == (5934.15 if exp == "blind" else 5980.37)
    elif key in ("A1", "A4", "yes"):
        delta, reads = {"A1": (-13.56,1), "A4": (-7.37,2), "yes": (-12.49,1)}[key]
        assert facts["change_pct"] == delta and len(ports.calls) == reads
        if key == "yes":
            assert facts["common_count"] == 38 and ports.calls[0][0] == "mysql"
    return data


async def questions(label):
    for key in ("E3", "E4", "E5"):
        await ask(key, label+key)
    for key in ("E3", "E5"):
        await ask(key, label+"divert"+key, divert=True)
    await ask("A1", label+"a4")
    await ask("A4", label+"a4")
    for choice in ("yes", "no"):
        await ask("A4", label+choice, fixed=True)
        await ask(choice, label+choice)


async def isolated_run(fresh):
    local_settings()
    svc = RealtimeService()
    repo = svc.repo
    assert repo.settings.mysql_port == LOCAL_PORT
    if fresh:
        b = LocalBroker().run()
        run_id = b.signals[0]["run_id"]
        realtime_api("I1-cold", "waiting")
        svc.touch_heartbeat("started", run_id=run_id+"-a")
        first, *rest = b.windows.items()
        publish(svc, run_id+"-a", *first)
        svc.touch_heartbeat(run_id=run_id+"-a")
        realtime_api("I2-first", "running")
        time.sleep(9)
        realtime_api("I4-interrupted", "stale")
        svc.touch_heartbeat("started", run_id=run_id+"-b")
        realtime_api("I1-old", "waiting")
        for ws, batch in b.windows.items():
            log("publish", window=ws, **publish(svc, run_id+"-b", ws, batch))
        svc.touch_heartbeat(run_id=run_id+"-b")
        realtime_api("I2-running", "running")
        realtime_api("I3-review", "review", 73)
        realtime_api("I3-return", "running")
        await ask("E4", "running")
        signal = b.signals[-1]
        svc.touch_heartbeat("finished", run_id=run_id+"-b", last_end_ms=signal["last_end_ms"], window_count=3)
        time.sleep(9)
    realtime_api("I5-finished", "completed")
    for slot in (1, 73, 96):
        realtime_api("I6-"+str(slot), "completed" if slot == 96 else "review", slot)
        parity(repo, slot)
    log("I6-alerts", triggers=repo.fetch_all("SELECT rule_id,state,COUNT(*) n FROM rt_alert "
        "WHERE window_start='2026-09-07 23:45:00' GROUP BY rule_id,state"),
        rules=repo.fetch_all("SELECT rule_id,threshold,enabled FROM rt_rule_config"))
    expected = {r["grid_id"] for r in repo.fetch_all("""SELECT p.grid_id FROM dws_panel p
        JOIN (SELECT grid_id,SUM(rated_power_kw) cap FROM dim_pile_info GROUP BY grid_id) s USING(grid_id)
        WHERE p.date=%s AND p.slot=96 AND s.cap>0 AND p.charge_load_kw/s.cap>0.05""", (DAY,))}
    triggered = {r["grid_id"] for r in repo.fetch_all("""SELECT grid_id FROM rt_alert
        WHERE window_start='2026-09-07 23:45:00' AND rule_id='R-OVERLOAD'""")}
    opened = api("realtime/alerts", date=DAY, slot=96, state="open", limit=200)["data"]
    assert len(expected) == 181 and triggered == expected == {r["grid_id"] for r in opened["items"]}
    log("X05", expected=len(expected), triggered=len(triggered), opened=opened["total"])
    missing = api("forecast/overview", status=503, date=DAY, slot=72)
    log("F8-no-publish", status=503, msg=missing)
    await questions("snapshot")


async def live():
    s = get_settings()
    assert s.mysql_port == 3306 and s.mysql_ro_user == "cpw_ro" and s.mysql_host in {"127.0.0.1", "localhost"}
    s.mysql_user, s.mysql_password = s.mysql_ro_user, s.mysql_ro_password
    db = MySQLRepository(readonly=True)
    info = realtime_api("live")
    realtime_api("live-review", "review", 1)
    latest_final = db.fetch_one("SELECT MAX(window_start) ws FROM rt_grid_15min")["ws"]
    parity(db, latest_final.hour*4+latest_final.minute//15+1)
    for key in ("E1","E2","E3","E4","E5","F1","F2","F4","F5","F8"):
        await ask(key)
    for key in ("E1","E2"):
        await ask(key, "group"+key, fixed=True)
    for sid, keys in (("rolling", ("F2","F3a","F3b")), ("blind", ("F2","F3b"))):
        for key in keys:
            await ask(key, sid)
    forecast_api(db)


def forecast_api(db):
    log("F7-rules", rules=db.fetch_all("SELECT rule_id,threshold,enabled FROM forecast_rules"),
        ack=db.fetch_all("SELECT SUBSTRING_INDEX(alert_id,'.',2) m,COUNT(*) n FROM forecast_ack GROUP BY m"),
        metrics=db.fetch_all("SELECT * FROM ads_forecast_metrics WHERE date=%s", (DAY,)))
    ids = {}
    for exp in ("blind", "rolling", "blind"):
        params = dict(date=DAY, experiment=exp)
        s = dict(params, scope="street", id=ST)
        o = api("forecast/overview", slot=72, **s)
        curve = api("forecast/series", **s)
        heat = api("forecast/heatmap", target_slot=73, **params)
        alerts = api("forecast/alerts", from_slot=73, horizon=1, **s)
        city = api("forecast/overview", slot=72, **params)
        city_a = api("forecast/alerts", from_slot=73, horizon=1, limit=200, **params)
        full = api("forecast/series", **params)
        all_views = (o,curve,heat,alerts,city,city_a,full)
        assert all(r["meta"]["experiment"] == exp and r["meta"]["batch_id"] == o["meta"]["batch_id"] for r in all_views)
        assert not any(r["data"].get("placeholder") for r in all_views)
        street_cells = [r for r in heat["data"]["points"] if r["street"] == ST]
        paired = [r for r in street_cells if not r["prediction_only"]]
        p = curve["data"]["points"][72]
        assert len(street_cells) == 40 and len(paired) == 37 and abs(p["predicted_kw"]-sum(r["value"] for r in paired))<.001
        assert len(curve["data"]["points"]) == 96 and sum(r["valid_count"] for r in curve["data"]["points"]) == 3760
        assert sum(r["valid_count"] for r in full["data"]["points"]) == 462735
        warnings = city["data"]["warnings"][0]
        assert warnings["overload_count"]+warnings["queue_count"] == city_a["data"]["total"]
        current = {r["alert_id"] for r in city_a["data"]["items"]}
        if exp in ids:
            assert ids[exp] == current
        ids[exp] = current
        col = "blind_kw" if exp == "blind" else "charge_load"
        reference = db.fetch_one(f"SELECT COUNT(actual_kw) n,SUM(ABS({col}-actual_kw))/SUM(actual_kw) wape, "
            f"AVG(ABS({col}-actual_kw)) mae_kw, SQRT(AVG(POW({col}-actual_kw,2))) rmse_kw, "
            "MAX(placeholder) any_placeholder FROM ads_forecast WHERE data_date=%s", (DAY,))
        assert reference["n"] == 462735 and not reference["any_placeholder"]
        assert all(abs(reference[k]-o["data"]["metrics"][k]) < 1e-7 for k in ("mae_kw","wape","rmse_kw"))
        log("F6-F8",experiment=exp,batch=o["meta"]["batch_id"], street=p,
            scope=o["data"]["evaluation_scope"], matrix=o["data"]["metrics"], verify=reference,
            street_alarms=alerts["data"]["total"], city=full["data"]["points"][72], city_alarms=warnings,
            first_alert=next(iter(sorted(current)),None))
    assert not ids["blind"].intersection(ids["rolling"])
    missing = api("forecast/overview", date=DAY,slot=96,experiment="rolling")["data"]["warnings"]
    log("I8", cross_day=missing)
    assert all(r["quality"] == "missing" for r in missing)
    api("forecast/series", status=404,date="2026-09-08",experiment="rolling")


if __name__ == "__main__":
    if sys.argv[1:] == ["live"]:
        asyncio.run(live())
    elif sys.argv[1:] in (["replay"], ["snapshot"]):
        asyncio.run(isolated_run(sys.argv[1] == "replay"))
    else:
        raise SystemExit("live, replay, snapshot")
