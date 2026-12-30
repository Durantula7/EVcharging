"""Browser integration for built UI + real P2 API, isolated from production services.

Build frontend first. Requires Python Playwright and Chromium or Edge. Dashboard
endpoints serve v12 fixtures and record query parameters, never reading live data.
Pass --retry-only to exercise just the dropped-response replay against temporary SQLite.
"""
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright, expect
import uvicorn


FRONTEND = Path(__file__).resolve().parents[1]
DIST = FRONTEND / "dist"
DAY = "2026-09-07"


def make_server(calls):
    sys.path.insert(0, str(FRONTEND.parent / "backend"))
    from app.agents.settings import AgentSettings
    from app.agents.orchestrator import AgentOrchestrator
    from app.agents.local_ports import SamplePorts
    from app.api.v1 import chat

    agent = AgentOrchestrator(ports=SamplePorts(), settings=AgentSettings(llm_enabled=False))
    chat.get_default_orchestrator = lambda: agent
    app = FastAPI()
    app.include_router(chat.router, prefix="/api/v1")
    fixtures = json.loads((FRONTEND / "src/mocks/v12.json").read_text(encoding="utf-8"))

    @app.get("/api/v1/{path:path}")
    async def dashboard(path: str, request: Request):
        query = dict(request.query_params)
        calls.append((path, query))
        key = path.split("/grid/")[0] + "/grid/{grid_id}" if "/grid/" in path else path
        data = fixtures["GET /" + key].copy()
        meta = dict(request_id="browser-test", status="ok", source="fixture", mode="replay", stale=False)
        if path.startswith("forecast/"):
            experiment = query.get("experiment", "rolling")
            meta.update(batch_id="sample-20260907", experiment=experiment)
        if path.startswith("realtime/"):
            state = "review" if query.get("slot") else "running"
            meta.update(run_id="browser-test", stream_state=state)
            if path == "realtime/overview":
                data["connection"] = {**data["connection"], "state": state, "live_state": "running"}
                if query.get("slot") == "73":
                    data["window"] = dict(slot=73, start=DAY+"T18:00:00+08:00", end=DAY+"T18:15:00+08:00", phase="final")
        if path.endswith("/heatmap"):
            data.update(date=query.get("date", DAY), slot=int(query.get("target_slot", query.get("slot", data["slot"]))),
                        metric=query["metric"])
            if "from_date" in query:
                data["date_range"] = [query["from_date"], query["to_date"]]
        return dict(meta=meta, data=data)

    app.mount("/assets", StaticFiles(directory=DIST / "assets"))

    @app.get("/{path:path}")
    async def index(path: str):
        return FileResponse(DIST / "index.html")

    return app


def check(page, url, calls):
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
    page.goto(url + "/chat")
    draft = page.locator("textarea")
    result = page.locator(".timeline-turn.latest")

    def ask(question, *, new=True):
        if new:
            page.get_by_role("button", name="新对话", exact=True).click()
        draft.fill(question)
        with page.expect_response(lambda r: r.url.endswith("/chat/turn")) as response:
            draft.press("Enter")
        assert response.value.ok, response.value.status
        expect(result).to_contain_text(question)
        expect(draft).to_be_enabled()
        assert not errors, errors

    def seen(path, **expected):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if any(name == path and all(q.get(k) == str(v) for k, v in expected.items()) for name, q in calls):
                return
            page.wait_for_timeout(50)
        raise AssertionError((path, expected, calls[-10:]))

    # Lose the response before even the start event reaches the browser, but
    # after the real API has committed. Retrying must return the original turn.
    turn_url = url + "/api/v1/chat/turn"
    sent, committed = [], []

    def interrupt_once(route):
        sent.append(route.request.post_data_json)
        if len(sent) == 1:
            response = route.fetch()
            committed.append(json.loads(response.body().splitlines()[-1])["data"])
            route.abort()
        else:
            route.continue_()

    page.route(turn_url, interrupt_once)
    draft.fill("全市有多少根充电桩？")
    draft.press("Enter")
    with page.expect_response(lambda r: r.url == turn_url) as replay:
        page.locator(".timeline-notice button").click()
    assert replay.value.ok and sent[0].get("client_turn_id") and sent[1] == sent[0]
    assert json.loads(replay.value.body().splitlines()[-1])["data"] == committed[0]
    page.unroute(turn_url, interrupt_once)
    expect(result.locator(".inline-kpi-strip")).to_contain_text("250")
    page.reload()
    expect(page.locator(".timeline-turn")).to_have_count(1)
    expect(result.locator(".inline-kpi-strip")).to_contain_text("250")
    assert not errors, errors
    print("PASS lost response before start, idempotent replay and single persisted turn")
    if "--retry-only" in sys.argv:
        return

    ask("全市有多少根充电桩？")
    expect(result.locator(".inline-kpi-strip")).to_contain_text("250")
    expect(result.locator(".inline-table-box")).to_have_count(0)
    expect(page.get_by_role("tab", name="地理分布")).to_have_count(0)
    print("PASS G2 pure scalar and H3 map exclusion")

    ask("9月7日18:00杨浦区负荷是多少？")
    expect(result.locator(".inline-kpi-strip")).to_contain_text("2,375")
    expect(result).to_contain_text("历史离线数据")
    expect(result.locator(".inline-table-box")).to_contain_text("18:00（第 73 段）")
    expect(result.locator(".inline-table-box")).to_contain_text("杨浦区")
    seen("history/heatmap", slot=73, metric="charge_load_kw")
    print("PASS G1 district single value, compact table, provenance and scoped map")

    ask("9月1日至7日全市充电量最高的十个街镇")
    tabs = page.locator(".evidence-segmented [role=tab]")
    expect(tabs).to_have_count(3)
    for i in range(12):
        tabs.nth(i % 3).click()
    tabs.first.click()
    seen("history/heatmap", from_date="2026-09-01", to_date=DAY, date=DAY, slot=0, metric="energy_kwh")
    expect(page.locator(".lazy-map-shell")).to_contain_text("2026-09-01 至 2026-09-07")
    # Click the first horizontal bar in the plotted ranking, then verify both
    # the map and the actual dashboard request keep the seven-day interval.
    rows = page.locator(".canvas-stage .sr-table tbody tr")
    expect(rows.first).to_contain_text("长海路街道")
    plot = page.locator(".canvas-stage .plot canvas").first
    expect(plot).to_be_visible()
    box = plot.bounding_box()
    plot.click(position={"x": box["width"] * .45, "y": 12 + (box["height"] - 42) / (2 * rows.count())})
    expect(page.locator(".map-caption")).to_contain_text("长海路街道")
    expect(page.locator(".map-caption")).to_contain_text("2026-09-01 至 2026-09-07")
    calls.clear()
    page.locator(".jump-btn").click()
    page.wait_for_url("**/history?*")
    seen("history/heatmap", from_date="2026-09-01", to_date=DAY, date=DAY, slot=0, metric="energy_kwh")
    expect(page.locator(".scope")).to_contain_text("长海路街道")
    page.go_back()
    expect(page.locator(".question-map")).to_be_visible()
    page.locator(".question-map").get_by_role("button", name="显示全市").click()
    expect(page.locator(".map-caption")).to_contain_text("上海市")
    ask("全市9月7日全天充电量是多少？")
    expect(tabs).to_have_count(2)
    expect(page.locator(".lazy-map-shell")).to_have_count(0)
    print("PASS H2/H3/H4 bar click, range jump, city reset, 12 tab changes and no stale map")

    ask("9月7日浦东新区充电量排名前五的街道")
    expect(result).to_contain_text("张江镇")
    page.locator(".evidence-segmented [role=tab]").first.click()
    expect(page.locator(".lazy-map-shell")).to_contain_text("浦东新区")
    print("PASS H1 single-day street ranking and district map")

    ask("9月7日18:00长海路街道实时车流量是多少？")
    expect(result).to_contain_text("回看")
    calls.clear()
    page.locator(".jump-btn").click()
    page.wait_for_url("**/realtime?*")
    for name in ("overview", "alerts", "timeseries"):
        seen("realtime/" + name, scope="street", id="长海路街道")
    seen("realtime/timeseries", metric="veh_count")
    seen("realtime/heatmap", metric="veh_count", slot=73, date=DAY)
    expect(page.locator(".window-panel")).to_contain_text("回看")
    print("PASS realtime street, metric and pinned review")

    page.goto(url + "/history?focus=杨浦区&street=长海路街道&grid=125_120&slot=73&metric=charge_load_kw")
    expect(page.locator(".scope")).to_contain_text("长海路街道")
    page.goto(url + "/chat")
    ask("全市9月7日全天充电量是多少？")
    calls.clear()
    page.locator(".jump-btn").click()
    page.wait_for_url("**/history?*")
    seen("history/heatmap", slot=0, metric="energy_kwh", date=DAY)
    expect(page.locator(".scope")).to_contain_text("全市")
    expect(page.locator(".location")).to_have_count(0)
    print("PASS REV-E4 explicit city resets historical focus and slot")

    page.goto(url + "/chat")
    for mode, name in (("blind", "盲测"), ("rolling", "滚动")):
        calls.clear()
        ask("2026年9月7日18:00长海路街道" + name + "预测负荷与实测差多少？")
        expect(result).to_contain_text(name)
        seen("forecast/heatmap", experiment=mode, target_slot=73)
        expect(page.locator(".question-map .map-note")).to_contain_text("个网格")
        calls.clear()
        page.locator(".jump-btn").click()
        page.wait_for_url("**/forecast?*")
        expect(page.locator(".scope")).to_contain_text("长海路街道")
        expect(page.locator(".controls .time")).to_contain_text("18:00")
        for key in ["overview", "series", "alerts"]:
            seen("forecast/" + key, scope="street", id="长海路街道", experiment=mode)
        seen("forecast/overview", slot=72)
        seen("forecast/alerts", target_slot=73, from_slot=73)
        page.locator('[data-view="map"]').click()
        seen("forecast/heatmap", experiment=mode, target_slot=73)
        if mode == "blind":
            page.locator(".mode button").last.click()
            expect(page.locator(".mode button").last).to_have_attribute("aria-pressed", "true")
            page.go_back()
            page.go_forward()
            expect(page.locator(".mode button").first).to_have_attribute("aria-pressed", "true")
        page.go_back()
        page.wait_for_url("**/chat")
        print("PASS F6 forecast street, all requests and mode", mode)

    ask("9月7日长海路街道全天盲测预测与实测对比曲线")
    expect(page.locator(".canvas-stage canvas").first).to_be_visible()
    expect(page.locator(".data-table-shell tbody tr")).to_have_count(96)
    print("PASS F5 full daily curve and detailed table")

    page.locator(".new-chat-btn").click()
    draft.fill("杨浦区")
    with page.expect_response(lambda r: r.url.endswith("/chat/turn")) as response:
        draft.press("Enter")
    expect(page.locator(".pause-panel")).to_be_visible()
    turn = json.loads(response.value.body().splitlines()[-1])["data"]
    # Simulate a second client completing this disposable session's pending action.
    cancelled = page.request.patch(url + "/api/v1/chat/turns/" + turn["turn_id"],
                                   data={"session_id":turn["session_id"], "cancel_pause":True})
    assert cancelled.ok
    page.locator(".pause-free input").fill("充电桩数量")
    page.locator(".pause-submit").click()
    expect(page.locator(".timeline-notice")).to_contain_text("PAUSE_EXPIRED")
    expect(draft).to_be_enabled()
    page.reload()
    expect(page.locator(".timeline-turn")).to_have_count(1)
    expect(page.locator(".pause-panel")).to_have_count(0)
    expect(draft).to_be_enabled()
    print("PASS REV-F1 stale clarification after concurrent cancellation, reload unlocked")

    page.locator(".session-trigger").click()
    entries = page.locator(".session-row")
    before = entries.count()
    assert before >= 3
    entries.nth(1).locator(".session-del").click()
    entries.nth(1).locator(".session-del").click()
    expect(entries).to_have_count(before - 2)
    page.reload()
    page.locator(".session-trigger").click()
    expect(entries).to_have_count(before - 2)
    page.locator(".session-trigger").click()
    print("PASS REV-F3 two session deletes survive reload")

    ask("全市有多少根充电桩？")
    for _ in range(9):
        ask("全市有多少根充电桩？", new=False)
    page.reload()
    expect(page.locator(".timeline-turn")).to_have_count(10)
    page.set_viewport_size({"width": 390, "height": 844})
    expect(draft).to_be_visible()
    page.locator('.mobile-switcher button').last.click()
    expect(page.locator(".canvas-stage")).to_be_visible()
    assert not errors, errors
    print("PASS 10-turn reload, narrow screen and no page errors")


def main():
    with TemporaryDirectory() as state, socket.socket() as sock:
        os.environ.update(CHAT_HISTORY_DB_PATH=str(Path(state)/"chat.sqlite"), LLM_ENABLED="false")
        calls = []
        sock.bind(("127.0.0.1", 0))
        base = "http://127.0.0.1:" + str(sock.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(make_server(calls), log_level="error", access_log=False))
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge" if sys.platform == "win32" else None,
                                             headless=True, args=["--disable-background-networking"])
                try:
                    page = browser.new_page(viewport={"width": 1550, "height": 940}, service_workers="block")
                    check(page, base, calls)
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            worker.join(5)


if __name__ == "__main__":
    main()
