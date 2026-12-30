"""M1 real browser checks. Run from repository root after building frontend/dist.

Only loopback MySQL, the project's read-only account, READ ONLY transactions,
temporary chat SQLite, offline Agent decisions, and a separate ephemeral HTTP port.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pymysql
import uvicorn
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "frontend" / "dist"
sys.path.insert(0, str(ROOT / "backend"))
DAY = "2026-09-07"
WEEK = ["2026-09-01", DAY]
YP, STREET = "杨浦区", "长海路街道"
QUESTIONS = {
    "A1": "长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？",
    "A9": "杨浦区 2026-09-07 傍晚负荷为什么偏低？",
    "G1": "杨浦区 2026-09-07 18:00 的历史充电负荷是多少？",
    "G2": "全市有多少根充电桩？",
    "E3": "2026-09-07 18:00 的实时车流量是多少？",
    "E4": "长海路街道最新充电负荷是多少",
    "F1": "杨浦区长海路街道 2026-09-07 18:00 的预测负荷是多少？",
    "F2": "杨浦区长海路街道 2026-09-07 18:00 的整日盲测预测负荷是多少？",
    "F5": "杨浦区长海路街道 2026-09-07 的整日盲测预测负荷曲线",
    "G5": "9月7日傍晚负荷为何异常？",
    "G6": "2026-09-07 全市充电负荷曲线",
    "G6b": "2026-09-06 全市充电负荷曲线",
    "H1": "2026-09-07 浦东新区充电量前5的街道",
    "H2": "9月1日到9月7日全市充电量前10的街道",
    "H3a": "9月1日到9月7日杨浦区日均负载率是多少？",
    "H3b": "2026年9月1日至9月7日杨浦区负载率超过1%的网格有几个",
    "H3c": "2026-09-07 全市车流量是多少？",
    "H3d": "2026-09-07 全市车流量最高的时段",
    "D1": "上海市各行政区充电桩数量最多的是哪个区？",
}


def setup(state):
    if "--isolated-replay" in sys.argv:
        sys.path.insert(0, str(ROOT / "docs/p2-redesign/m1"))
        from replay_sources import local_settings
        local_settings()
        from app.config import get_settings
        get_settings.cache_clear()
    os.environ.update(LLM_ENABLED="false", CHAT_SAMPLE_PORTS="", HIVE_ENABLED="false", HBASE_ENABLED="false",
                      CHAT_HISTORY_DB_PATH=str(Path(state) / "history.sqlite"), REALTIME_ALERT_PUBLISH_ENABLED="false")
    from app.config import Settings

    settings = Settings()
    assert settings.mysql_host in ("127.0.0.1", "localhost", "::1")
    assert settings.mysql_ro_user and settings.mysql_ro_user != "root"
    # Some read endpoints instantiate the default repository. Restrict those
    # connections to exactly the same account as the Agent's read-only port.
    os.environ.update(MYSQL_USER=settings.mysql_ro_user, MYSQL_PASSWORD=settings.mysql_ro_password)
    connect = pymysql.connect

    def readonly(**params):
        assert params.get("user") == settings.mysql_ro_user
        assert params.get("host") == settings.mysql_host
        return connect(**params, init_command="SET SESSION TRANSACTION READ ONLY")

    pymysql.connect = readonly
    from app.agents.orchestrator import get_default_orchestrator
    from app.agents.hive.mysql_ro import AgentPorts
    from app.data_sources.mysql_repo import MySQLRepository

    agent = get_default_orchestrator()
    assert not agent.settings.llm_enabled and type(agent.ports) is AgentPorts
    assert Path(agent.settings.chat_history_db_path).parent == Path(state)
    db = MySQLRepository(readonly=True)
    record = db.fetch_one("SELECT @@session.transaction_read_only ro, COUNT(*) AS n FROM dim_grid")
    assert record["ro"] and record["n"] == 28110, record
    print("readonly=True, dim_grid=28110, offline=True", flush=True)
    return db


def browser(db):
    from app.main import create_app
    app = create_app()

    @app.middleware("http")
    async def read_only(request, call_next):
        path = request.url.path
        if request.method != "GET" and not (
            request.method == "POST" and path == "/api/v1/chat/turn" or
            request.method == "PATCH" and path.startswith("/api/v1/chat/turns/")
        ):
            return Response(status_code=405)
        return await call_next(request)

    app.mount("/assets", StaticFiles(directory=DIST / "assets"))

    @app.get("/{path:path}")
    async def index(path: str):
        return FileResponse(DIST / "index.html")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base = "http://127.0.0.1:" + str(sock.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                edge = pw.chromium.launch(channel="msedge" if sys.platform == "win32" else None,
                                          headless=True, args=["--disable-background-networking"])
                try:
                    page = edge.new_page(viewport={"width": 1550, "height": 940}, service_workers="block")
                    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                               else route.abort())
                    check(page, base, db)
                finally:
                    edge.close()
        finally:
            server.should_exit = True
            worker.join(5)


def check(page, base, db):
    failures, errors, calls = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(7000)
    expect.set_options(timeout=5500)

    # Attribute the response to the action that issued its request. Remounting
    # a view can leave an earlier alert request in flight across a mode switch.
    requests = set()
    page.on("request", requests.add)

    def capture(response):
        if response.request not in requests:
            return
        url = urlsplit(response.url)
        if url.path.startswith("/api/v1/"):
            calls.append((url.path[len("/api/v1/"):], dict((k, v[0]) for k, v in parse_qs(url.query).items()), response))

    page.on("response", capture)
    # This pass-through hook records text actually painted on the chart canvas.
    page.add_init_script("""(() => {
      const fill = CanvasRenderingContext2D.prototype.fillText;
      CanvasRenderingContext2D.prototype.fillText = function (value, ...rest) {
        if (this.canvas.closest('.canvas-stage')) {
          (this.canvas.labels ??= new Set()).add(value);
        }
        return fill.call(this, value, ...rest);
      };
    })()""")
    page.goto(base + "/chat")
    draft = page.locator("textarea")
    latest = page.locator(".timeline-turn.latest")
    table = page.locator(".evidence-tabs-panel .data-table")
    map_tab = page.get_by_role("tab", name="地理分布")
    caption = page.locator(".question-map .map-caption")
    canvas = page.locator(".canvas-stage .plot canvas").first
    chart = page.locator(".canvas-stage .sr-table")

    def read(path, **params):
        end = time.monotonic() + 12
        while time.monotonic() < end:
            for name, q, response in reversed(calls):
                if name == path and all(q.get(k) == str(v) for k, v in params.items()):
                    assert response.ok, (name, response.status, q)
                    return response.json()
            page.wait_for_timeout(50)
        raise AssertionError((path, params, [q for name, q, _ in calls if name == path]))

    def send(name, *, fresh=True):
        if urlsplit(page.url).path != "/chat":
            page.goto(base + "/chat")
        if fresh:
            page.get_by_role("button", name="新对话", exact=True).click()
        draft.fill(QUESTIONS[name])
        calls.clear()
        requests.clear()
        with page.expect_response("**/api/v1/chat/turn", timeout=30000) as res:
            draft.press("Enter")
        final = json.loads(res.value.body().splitlines()[-1])
        assert final["type"] == "final", final["type"]
        turn = final["data"]
        assert turn["usage"]["calls"] == 0, "model must stay disabled"
        return turn

    def ask(name):
        turn = send(name)
        expect(latest).to_contain_text(QUESTIONS[name])
        expect(draft).to_be_enabled()
        assert turn["status"] == "answered", turn["answer"][:105]
        output = turn["outputs"][0]
        assert output["status"] == "ok" and output["table"]["rows"]
        assert all(s["mode"] not in ("mock", "placeholder") for s in output["sources"])
        return turn, output

    def reuse():
        original = send("A1")
        expect(latest).to_contain_text("13.56%")
        repeated = send("A1", fresh=False)
        assert repeated["status"] == original["status"] == "answered"
        assert repeated["session_id"] == original["session_id"]
        output = repeated["outputs"][0]
        assert output["facts"]["reused_from"] == dict(turn_id=original["turn_id"],
                                                      result_id=original["outputs"][0]["result_id"])
        expect(latest).to_contain_text("复用上次核验结果")
        expect(latest).to_contain_text("13.56%")
        latest.locator(".steps-collapsed-pill").click()
        record = latest.locator(".step-item").filter(has_text="复用上次历史结果")
        expect(record).to_contain_text(re.compile("mysql", re.I))
        expect(record).to_contain_text("无需重新读取")
        return "prior result linked, mysql reuse visible"

    def authorize(choice):
        paused = send("A9")
        assert paused["status"] == "clarify" and not paused["outputs"]
        panel = page.get_by_label("澄清确认")
        expect(panel).to_contain_text("是否改查全市")
        page.reload()
        expect(panel).to_contain_text(QUESTIONS["A9"])
        expect(panel.locator(".pause-chip")).to_have_count(2)
        calls.clear()
        requests.clear()
        if choice == "cancel":
            with page.expect_response("**/chat/turns/" + paused["turn_id"]) as changed:
                panel.locator(".cancel-pause").click()
            assert changed.value.ok and changed.value.request.post_data_json.get("cancel_pause")
        else:
            title = "改查全市" if choice == "city" else "不扩大范围"
            with page.expect_response("**/api/v1/chat/turn",timeout=30000) as changed:
                panel.get_by_role("button",name=title).click()
            req = changed.value.request.post_data_json
            assert req["resume"] == dict(turn_id=paused["turn_id"],choice_id=choice)
            assert "client_turn_id" not in req
            result = json.loads(changed.value.body().splitlines()[-1])["data"]
            assert result["turn_id"] == paused["turn_id"]
            assert result["status"] == "answered", result["answer"][:100]
            assert not result["usage"]["calls"]
            if choice == "city":
                assert len(result["outputs"]) == 1
                expect(latest).to_contain_text("206,474.23")
            else:
                assert not result["outputs"]
                expect(latest).to_contain_text("未读取全市数据")
        expect(panel).to_have_count(0)
        expect(draft).to_be_enabled()
        assert sum(name == "chat/turn" for name, _, _ in calls) == int(choice != "cancel")
        page.reload()
        expect(draft).to_be_enabled()
        expect(page.locator(".timeline-turn")).to_have_count(1)
        expect(latest).to_contain_text(QUESTIONS["A9"])
        expect(panel).to_have_count(0)
        return choice + ", reload single turn, input ready"

    def details(n):
        page.get_by_role("tab", name="数据明细").click()
        expect(table.locator("tbody tr")).to_have_count(n)
        return table.locator("thead th").all_text_contents()

    def check_headers(headers, cols):
        assert len(headers) == len(cols)
        for actual, col in zip(headers, cols):
            assert re.search(r"[\u4e00-\u9fff]", col["label"]), col
            unit = "%" if col.get("unit") == "ratio" else col.get("unit")
            expected = col["label"] + (" (" + unit + ")" if unit else "")
            assert actual.strip() == expected, (actual, expected)

    def badge(o):
        label = o["facts"]["data_freshness"]["badge"]
        for node in (latest.locator(".trust-badge"), page.locator(".output-summary .origin"),
                     page.locator(".header-badges")):
            expect(node).to_contain_text(label)
        page.get_by_role("tab", name="SQL 与口径").click()
        expect(page.locator(".scope-evidence h4").first).to_contain_text(label)
        return label

    def scalar():
        _, output = ask("G1")
        assert badge(output) == "历史离线数据"
        expect(latest.locator(".inline-kpi-strip")).to_contain_text("29,803.1")
        headers = details(1)
        for node in (latest.locator(".inline-table-box"), table):
            for value in (DAY, "18:00", YP, "29,803.1", "kW"):
                expect(node).to_contain_text(value)
        assert [s.strip().split(" ")[0] for s in headers] == ["日期", "时段", "行政区", "充电负荷"], headers
        return headers

    def piles():
        _, output = ask("G2")
        expect(latest.locator(".inline-kpi-strip")).to_contain_text("56,708")
        expect(latest.locator(".inline-kpi-strip")).to_contain_text("根")
        expect(latest.locator(".inline-table-box")).to_have_count(0)
        headers = details(1)
        assert len(headers) == 1 and output["table"]["rows"]  == [{"pile_count": 56708}]
        expect(table).to_contain_text("56,708")
        return headers

    def realtime(key):
        _, output = ask(key)
        label = badge(output)
        state = output["facts"]["data_freshness"]["stream_state"]
        if key == "E4" and state == "running":
            assert label == "实时流"
        if key == "E3":
            assert output["link"]["slot"] == 73
            row = output["table"]["rows"][0]
            assert abs(row["veh_count"] - 333959) < .0001 and round(row["charge_load_kw"]) == 170906
            assert row["missing_power_count"] == 866 and row["missing_vehicle_count"] == 239
        headers = details(1)
        counts = output["table"]["rows"][0]
        check_headers(headers, output["table"]["columns"])
        for key, unit in [("observed_count","个"), ("veh_count","辆"), ("charge_load_kw","kW"),
                          ("missing_power_count","条"), ("missing_vehicle_count","条"),
                          ("online_pile_count","根"), ("observed_vehicle_count","个")]:
            assert next(col for col in output["table"]["columns"] if col["key"] == key)["unit"] == unit
        return [label, state, counts["slot"], counts["charge_load_kw"], counts["veh_count"], headers]

    def forecast_headers(key):
        _, output = ask(key)
        headers = details(1)
        check_headers(headers, output["table"]["columns"])
        cols = {c["key"]: c for c in output["table"]["columns"]}
        for k, unit in (("expected_count","个"), ("valid_count","个"), ("prediction_only_count","个"),
                        ("error_kw","kW"), ("relative_error","ratio")):
            assert cols[k]["unit"] == unit and cols[k]["label"] != k
        row = output["table"]["rows"][0]
        assert row["valid_count"] == 37 and row["expected_count"] == 40 and row["actual_kw"] == 4777
        assert round(row["predicted_kw"],2) == (5980.37 if key == "F1" else 5934.15)
        assert round(row["forecast_total_kw"],2) == (6574.63 if key == "F1" else 6523.82)
        return headers

    def old_view():
        turn, o = ask("F1")
        response = page.request.patch(base + "/api/v1/chat/turns/" + turn["turn_id"], data={
            "view":{"selectedOutputId":o["result_id"], "outputs":{o["result_id"]:{"mark":"area"}}}})
        assert response.ok
        page.reload()
        expect(latest).to_contain_text(QUESTIONS["F1"])
        expect(page.locator(".canvas-stage .kpi-card")).to_be_visible()
        expect(canvas).to_have_count(0)
        page.get_by_test_id("config-popover-btn").click()
        active = page.locator(".mark-tile:enabled").evaluate_all("els => els.map(e=>e.dataset.mark)")
        quick = page.locator("[data-mark-quick]:enabled").evaluate_all("els => els.map(e=>e.dataset.markQuick)")
        assert set(active) == {"kpi","table"} and set(quick) <= set(active), (active,quick)
        page.keyboard.press("Escape")
        return [active,quick]

    def curve():
        _, o = ask("F5")
        assert o["chart_spec"]["mark"] == "line"
        assert all(o["link"].get(k)==v for k,v in dict(slot=0, scope="street", street=STREET, experiment="blind").items())
        headers = details(96)
        check_headers(headers, o["table"]["columns"])
        assert "全量" in "".join(headers)
        expect(chart.locator("tbody tr")).to_have_count(96)
        series = chart.locator("thead th").all_text_contents()[1:]
        rows = o["table"]["rows"]
        assert sum(r["valid_count"] for r in rows) == 3760
        assert sum(r["expected_count"] for r in rows) == 3840
        expect(chart.locator("tbody tr").nth(72)).to_contain_text("5,934.15")
        expect(chart.locator("tbody tr").nth(72)).not_to_contain_text("6,523.82")
        expect(table.locator("tbody tr").nth(72)).to_contain_text("6,523.82")
        assert series == ["实际负荷","预测负荷"], series
        assert not o["map_spec"], o["map_spec"]
        return [series, len(rows), len(headers)]

    def diagnostic():
        _, o = ask("G5")
        expect(page.get_by_test_id("baseline-fallback-badge")).to_have_count(0)
        assert "206,474.23" in o["answer"]
        assert not o["facts"].get("data_fallback")
        return "diagnostic baseline without forecast downgrade"

    def fault():
        labels = []
        for key in ("G6","G6b"):
            _, o = ask(key)
            assert o["chart_spec"]["mark"] == "line"
            expect(canvas).to_be_visible()
            expect(chart.locator("tbody tr")).to_have_count(96)
            page.wait_for_function("() => document.querySelector('.canvas-stage canvas')?.labels?.size > 3")
            labels.append(canvas.evaluate("node=>Array.from(node.labels).filter(t=>t.includes('故障窗口'))"))
        assert labels[0] and not labels[1], labels
        return labels

    def ranked(key):
        _, o = ask(key)
        rows = o["table"]["rows"]
        spec = o["map_spec"]
        assert o["chart_spec"]["mark"] == "bar_horizontal" and o["chart_spec"]["encoding"]["x"] == "street"
        assert spec["date"] == DAY and not spec["slot"] and spec["metric"] == "energy_kwh" and spec["mode"] == "grid"
        details(len(rows))
        expected = (["41,174.03","33,063.38","29,742.85","27,354.73","25,599.28"]
                    if key == "H1" else ["495,763.03","466,909.95"])
        for i, amount in enumerate(expected):
            expect(table.locator("tbody tr").nth(i)).to_contain_text(amount)
        expect(map_tab).to_be_visible()
        map_tab.click()
        if key == "H1":
            assert spec["focus"] == "浦东新区" and not spec["date_range"]
            assert [r["street"] for r in rows] == ["张江镇","高桥镇","三林镇","康桥镇","高东镇"]
            assert all(abs(r["energy_kwh"]-expected) <= .00501 for r,expected in
                       zip(rows,[41174.03,33063.38,29742.85,27354.73,25599.28])), rows
            expect(caption).to_contain_text("浦东新区")
            q = {}
        else:
            assert len(rows) == 10 and rows[0]["street"] == "桃浦镇" and rows[1]["street"] == STREET
            assert abs(rows[0]["energy_kwh"]-495763.025) < .0001 and abs(rows[1]["energy_kwh"]-466909.95) < .005
            assert spec["date_range"] == WEEK
            q = {"from_date": WEEK[0], "to_date": DAY}
        data = read("history/heatmap", date=DAY, metric="energy_kwh", slot=0, **q)["data"]
        assert data["points"]
        expect(page.locator(".question-map .map-note")).to_contain_text("个网格")
        expect(canvas).to_be_visible()
        box = canvas.bounding_box()
        canvas.click(position={"x": box["width"]*.45, "y": 12+(box["height"]-42)/(2*len(rows))})
        expect(caption).to_contain_text(rows[0]["street"])
        if key == "H2":
            expect(caption).to_contain_text(" 至 ".join(WEEK))
        focused = sum(1 for p in data["points"] if p["street"] == rows[0]["street"] and p["district"] == rows[0]["district"])
        assert focused > 0
        expect(page.locator(".question-map .map-note")).to_contain_text(f"{focused:,} 个网格")
        page.get_by_role("button",name="显示全市").click()
        expect(caption).to_contain_text("上海市")
        expect(page.locator(".question-map .map-note")).to_contain_text(f'{len(data["points"]):,} 个网格')
        return [rows[0], focused, len(data["points"])]

    def no_map(key):
        _, output = ask(key)
        assert not output.get("map_spec"), output.get("map_spec")
        expect(map_tab).to_have_count(0)
        expect(page.locator(".question-map")).to_have_count(0)
        return output["table"]["rows"][0]

    def winner():
        _, output = ask("D1")
        assert output["map_spec"]["focus"] == "浦东新区"
        assert output["table"]["rows"][0]["pile_count"] == 17754
        map_tab.click()
        read("history/heatmap", metric="pile_count", date=DAY, slot=0)
        expect(caption).to_contain_text("浦东新区")
        expect(page.locator(".question-map .map-note")).to_contain_text("个网格")

    def switch_tabs():
        ask("H2")
        tabs = page.locator(".evidence-segmented [role=tab]")
        expect(tabs).to_have_count(3)
        for i in range(12):
            tabs.nth(i%3).click()
        map_tab.click()
        expect(page.locator(".question-map .map-note")).to_contain_text("个网格")
        expect(page.locator(".question-map canvas").first).to_be_visible()
        expect(caption).to_contain_text(" 至 ".join(WEEK))
        no_map("H3c")
        return "12 changes, visible map, cleared"

    def heatmap():
        url = base + "/api/v1/history/heatmap"
        q = dict(date=DAY, from_date=WEEK[0], to_date=DAY, metric="energy_kwh", slot=0, mode="grid", limit=100)
        response = page.request.get(url, params=q)
        assert response.status == 200
        data = response.json()["data"]
        assert data["date"] == DAY and data["date_range"] == WEEK and len(data["points"]) == 100
        ids = [p["grid_id"] for p in data["points"]]
        values = db.fetch_all("SELECT grid_id, SUM(energy_kwh) total FROM ads_grid_heatmap "
                              "WHERE date BETWEEN %s AND %s AND grid_id IN (" + ",".join(["%s"]*len(ids)) +
                              ") GROUP BY grid_id", tuple(WEEK+ids))
        totals = {r["grid_id"]:r["total"] for r in values}
        assert len(totals) == len(ids)
        for p in data["points"]:
            total = totals[p["grid_id"]]
            assert total == p["value"] or abs(float(total)-p["value"]) < .005, (total,p["value"])
        for error in ({k:v for k,v in q.items() if k != "to_date"}, {**q,"slot":73}):
            res = page.request.get(url,params=error)
            assert res.status == 422 and res.json()["error"]["message"]
        return [200,len(totals),422,422]

    def forecast():
        results = []
        direct = base + "/forecast?date=2026-09-07&slot=73&experiment=blind&focus=杨浦区&street=长海路街道"
        calls.clear()
        requests.clear()
        page.goto(direct)
        batches = []
        seen = {}

        def verify(mode):
            area = dict(scope="street", id=STREET, experiment=mode, date=DAY)
            overview = read("forecast/overview", **area, slot=72)
            series = read("forecast/series", **area)
            alerts = read("forecast/alerts", **area, target_slot=73, from_slot=73)
            expected = "41.94%" if mode == "blind" else "42.09%"
            expect(page.locator(".scores b").first).to_have_text(expected)
            expect(page.locator(".mode [aria-pressed=true]")).to_contain_text("盲测" if mode=="blind" else "滚动")
            expect(page.locator(".controls .time")).to_contain_text(DAY)
            expect(page.locator(".controls .time")).to_contain_text("18:00")
            label = page.locator(".scope strong").inner_text()
            assert STREET in label
            warnings = overview["data"]["warnings"]
            assert len(warnings)==4 and warnings[0]["target_slot"]==73
            totals = []
            for index,w in enumerate(warnings):
                totals.append((w["overload_count"], w["queue_count"]))
                expect(page.locator(".windows button").nth(index)).to_contain_text(
                    f'过载 {w["overload_count"]} · 排队风险 {w["queue_count"]}')
            items = alerts["data"]["items"]
            expect(page.locator(".alerts .event")).to_have_count(len(items))
            for index,item in enumerate(items):
                event = page.locator(".alerts .event").nth(index)
                expect(event).to_contain_text(item["grid_id"])
                expect(event).to_contain_text("过载" if item["rule_id"]=="F-OVERLOAD" else "排队")
            alert_ids = {r["alert_id"] for r in items}
            assert not alert_ids.intersection(seen.get("blind" if mode=="rolling" else "rolling", set()))
            seen[mode] = alert_ids
            page.locator('[data-view="map"]').click()
            heat = read("forecast/heatmap", date=DAY, experiment=mode, target_slot=73)
            batch = overview["meta"]["batch_id"]
            for value in (overview,series,alerts,heat):
                assert value["meta"]["experiment"] == mode and value["meta"]["batch_id"] == batch and batch
                assert not value["meta"]["placeholder"]
            batches.append(batch)
            wrong = [(name, q) for name,q,_ in calls if name in
                     ("forecast/overview","forecast/series","forecast/alerts","forecast/heatmap")
                     and q.get("experiment")!=mode]
            assert not wrong, wrong
            result = [mode,label,expected,totals,len(items)]
            print("forecast", result, flush=True)
            results.append(result)
            page.locator('[data-view="overview"]').click()

        verify("blind")
        calls.clear()
        requests.clear()
        page.locator(".mode button").last.click()
        verify("rolling")
        for _ in range(2):
            ask("F1")
            calls.clear()
            requests.clear()
            page.locator(".jump-btn").click()
            page.wait_for_url("**/forecast?*")
            query = parse_qs(urlsplit(page.url).query)
            assert all(query.get(k)==[v] for k,v in dict(scope="street", focus=YP, street=STREET,
                       date=DAY, slot="73",experiment="rolling").items())
            verify("rolling")
        assert all(YP in entry[1] for entry in results), "missing district in forecast heading"
        return "4 visits and mode-specific delivery"

    def archive():
        import sqlite3
        _, o = ask("G2")
        o["output_id"] = o.pop("result_id")
        o.pop("facts",None)
        with sqlite3.connect(os.environ["CHAT_HISTORY_DB_PATH"]) as local:
            for mode in ("real","replay"):
                o["sources"][0]["mode"] = mode
                body = json.dumps(dict(answer=o["answer"], outputs=[o]), ensure_ascii=False)
                stamp = "2026-01-01T00:00:00"
                local.execute("INSERT INTO chat_sessions(session_id,title,created_at,updated_at) VALUES(?,?,?,?)",
                              (mode,"旧版会话"+mode,stamp,stamp))
                local.execute("""INSERT INTO chat_turns
                  (turn_id,session_id,turn_index,question,date,status,result_json,favorite,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?)""", ("old-"+mode,mode,1,QUESTIONS["G2"],DAY,"answered",body,1,stamp,stamp))
        page.reload()
        for mode,label in (("real","实际数据源"),("replay","业务回放")):
            page.get_by_test_id("session-switcher").click()
            page.locator(".session-pick").filter(has_text="旧版会话"+mode).click()
            expect(page.locator(".context-note")).to_contain_text("历史会话仅供查看")
            expect(latest.locator(".trust-badge")).to_contain_text(label)
            expect(page.locator(".header-badges")).to_contain_text(label)
            expect(page.locator(".output-summary .origin")).to_contain_text(label)
            expect(page.locator(".reference")).to_have_count(0)
            expect(latest).to_contain_text("56,708")
        page.get_by_role("button",name="复制问题并新建会话").click()
        return "two local read-only archives"

    def live():
        calls.clear()
        requests.clear()
        page.goto(base + "/realtime?scope=city")
        overview = read("realtime/overview", scope="city")
        state = overview["meta"]["stream_state"]
        frame = overview["data"]["window"]
        print("realtime",state,frame and frame["slot"],flush=True)
        assert state in ("running","completed","stale") and frame
        title = page.locator(".window-panel h2 small")
        label = {"running":"实时流","completed":"回放已结束","stale":"断流"}[state]
        expect(title).to_contain_text(label)
        expect(page.locator(".map-info")).to_contain_text(label)
        assert overview["meta"]["stale"] == (state=="stale")
        events = read("realtime/alerts", scope="city")
        assert events["data"]["window"] == frame
        ticks = page.locator(".ticks svg rect")
        expect(ticks.last).to_have_attribute("aria-label", re.compile("^"+frame["start"][11:16]))
        assert ticks.count() <= 12
        if frame["phase"] == "provisional":
            assert events["data"]["total"] == 0
            expect(page.locator(".events .event")).to_have_count(0)
            expect(page.locator(".summary")).to_contain_text("当前窗口 · 未结束")
        if "--isolated-replay" in sys.argv:
            assert frame["slot"] == 96
            values = {k:r["value"] for k,r in overview["data"]["metrics"].items()}
            print("I6", values, flush=True)
            for k,v in [("charge_load_kw",27743.9),("veh_count",135622),("charging_veh_count",10694),
                        ("online_pile_count",54574),("alert_count",181)]:
                assert abs(values[k]-v) < .0001
            assert state=="completed" and not overview["meta"]["stale"]
            page.get_by_role("button",name="同窗对照").click()
            for val in ("27,743.9", "135,622", "10,694"):
                expect(page.locator(".dialog table")).to_contain_text(val)
            page.get_by_label("关闭",exact=True).click()
            expect(page.locator(".window-panel .summary")).to_contain_text("27,743.9")
            return [state, frame["slot"],overview["meta"]["stale"]]
        expect(page.locator(".ticks svg rect").first).to_be_visible()
        read("forecast/series",experiment="rolling")
        read("forecast/overview",experiment="rolling")
        expect(page.locator(".future .spark canvas").first).to_be_visible()
        expect(page.locator(".future .panel-title")).to_contain_text("滚动预测")
        page.locator(".ticks svg g:nth-last-child(2) rect").click()
        expect(title).to_contain_text("回看")
        expect(page.locator(".map-info")).to_contain_text("回看")
        page.locator("button.latest").click()
        expect(title).not_to_contain_text("回看")
        expect(title).to_contain_text(label)
        if frame["phase"] == "provisional":
            page.goto(base + f'/realtime?scope=city&date={frame["start"][:10]}&slot={frame["slot"]}')
            expect(ticks.last).to_have_attribute("aria-label", re.compile("^"+frame["start"][11:16]))
            expect(title).not_to_contain_text("回看")
            expect(page.locator(".summary")).to_contain_text("当前窗口 · 未结束")
        return [state,frame["slot"],frame["phase"]]

    def injected_view():
        # Only the browser's received response is modified. The database is
        # untouched. This is a UI fault-injection check, not a real outage.
        url = base + "/api/v1/chat/turn"

        def change(route):
            response = route.fetch()
            events = [json.loads(line) for line in response.body().splitlines()]
            out = events[-1]["data"]["outputs"][0]
            if route.request.post_data_json["message"] == QUESTIONS["F1"]:
                out["facts"]["data_fallback"] = {"kind":"forecast_baseline"}
            else:
                row = out["table"]["rows"][72]
                row.update(valid_count=0, paired_predicted_kw=None, actual_kw=None)
            route.fulfill(content_type="application/x-ndjson", body="".join(json.dumps(e)+"\n" for e in events))

        page.route(url, change)
        try:
            ask("F1")
            expect(page.get_by_test_id("baseline-fallback-badge")).to_contain_text("降级历史均值基线")
            ask("F5")
            details(96)
            expect(page.get_by_test_id("baseline-fallback-badge")).to_have_count(0)
            row = chart.locator("tbody tr").nth(72).locator("td")
            assert row.all_text_contents()[1:] == ["—","—"]
            expect(table.locator("tbody tr").nth(72)).to_contain_text("6,523.82")
        finally:
            page.unroute(url, change)
        return "controlled baseline + null pair"

    def lifecycle():
        # Existing rows intentionally remain in the envelope even in waiting.
        # Verify the client does not display those rows under a new run.
        url = base + "/api/v1/realtime/overview*"
        phase = "running"

        def replace_state(route):
            payload = route.fetch().json()
            payload["meta"].update(stream_state=phase, stale=phase=="stale")
            payload["data"]["connection"].update(state=phase,live_state=phase)
            route.fulfill(json=payload)

        page.route(url,replace_state)
        title = page.locator(".window-panel h2 small")
        summary = page.locator(".window-panel .summary b")
        try:
            page.goto(base + "/realtime?scope=city")
            expect(title).to_contain_text("实时流")
            expect(summary.first).to_contain_text("–")
            for phase,label in [("stale","断流"),("completed","回放已结束"),("waiting","等待数据"),("running","实时流")]:
                expect(title).to_contain_text(label, timeout=15000)
                expect(page.locator(".map-info")).to_contain_text(label)
                expect(page.locator(".frame.stale")).to_have_count(int(phase=="stale"))
                if phase=="waiting":
                    expect(summary.first).to_have_text("—")
                    expect(page.locator(".ticks svg rect")).to_have_count(0)
                    expect(page.locator(".events .event")).to_have_count(0)
                    expect(page.locator(".map-info")).to_contain_text("等待窗口")
                else:
                    expect(summary.first).to_contain_text("–")
                    expect(summary.last).not_to_have_text("—")
        finally:
            page.unroute(url, replace_state)
        return "controlled stale, completed, waiting and recovery"

    def missing_curve():
        key = db.fetch_one("SELECT grid_id FROM dws_panel WHERE date=%s AND charge_load_kw IS NULL "
                           "AND slot BETWEEN 69 AND 80 ORDER BY grid_id LIMIT 1", (DAY,))
        assert key
        grid = key["grid_id"]
        data = db.fetch_all("SELECT slot FROM dws_panel WHERE date=%s AND grid_id=%s AND charge_load_kw IS NULL",
                            (DAY,grid))
        QUESTIONS["gap"] = f"2026-09-07 网格 {grid} 的全天充电负荷曲线"
        _, out = ask("gap")
        rows = out["table"]["rows"]
        assert len(rows)==96, (grid,len(rows),len(data))
        for missing in data:
            i = missing["slot"]-1
            assert rows[i]["slot"] == i+1 and rows[i]["charge_load_kw"] is None
            expect(chart.locator("tbody tr").nth(i).locator("td").last).to_have_text("—")
        return [grid,len(data)]

    tests = {
        "A8":reuse, "A9":lambda:authorize("city"), "A9-cancel":lambda:authorize("cancel"),
        "A7-stop":lambda:authorize("stop"),
        "G6-gap":missing_curve, "G5-F5-controlled":injected_view, "I1-I4-I5-controlled":lifecycle,
        "G1":scalar, "G2":piles, "E4":lambda:realtime("E4"), "E3":lambda:realtime("E3"),
        "E6-review":lambda:realtime("early"), "E7":archive, "G3":old_view,
        "G4-F1":lambda:forecast_headers("F1"), "G4-F2":lambda:forecast_headers("F2"), "F5":curve,
        "G5":diagnostic, "G6":fault, "H1":lambda:ranked("H1"), "H2":lambda:ranked("H2"),
        **{key:lambda key=key:no_map(key) for key in ("H3a","H3b","H3c","H3d")},
        "D1":winner, "H4":switch_tabs, "H5":heatmap, "F6-F7":forecast, "I2-I3-I8":live,
    }
    QUESTIONS["early"] = "2026-09-07 01:15 的实时车流量是多少？"
    for name, test in tests.items():
        if "--isolated-replay" in sys.argv:
            if name not in ("E3","E4","I2-I3-I8"):
                continue
        elif name == "E3" and name not in sys.argv:
            print("E3 needs the published slot. Use E3 or --isolated-replay to check explicitly.",flush=True)
            continue
        elif len(sys.argv)>1 and name not in sys.argv[1:]:
            continue
        try:
            result = test()
            assert not errors, errors
            print("PASS",name,result,flush=True)
        except Exception as exc:
            import traceback
            failures.append(name)
            print("FAIL",name,traceback.extract_tb(exc.__traceback__)[-1].lineno,
                  str(exc)[:320].replace("\n"," "),flush=True)
            errors.clear()
            page.goto(base + "/chat")
    if failures:
        raise SystemExit("not accepted: " + ", ".join(failures))


def main():
    (ROOT / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="m1ui-", dir=ROOT / "tmp") as state:
        db = setup(state)
        try:
            browser(db)
        finally:
            db.close()


if __name__ == "__main__":
    main()
