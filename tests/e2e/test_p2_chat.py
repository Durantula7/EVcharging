"""Real Vite -> FastAPI NDJSON -> Unified LangGraph -> SamplePorts -> SQLite E2E verification."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.getenv("P2_E2E") != "1", reason="set P2_E2E=1 to launch Vite, API and Chromium"),
]
ROOT = Path(__file__).resolve().parents[2]
FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"
ONLINE_SAMPLE = os.getenv("P2_E2E_ONLINE_SAMPLE") == "1"


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _stop(process):
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=12)


@pytest.fixture
def services(request, tmp_path_factory):
    online = request.param == "online_sample"
    if online and not ONLINE_SAMPLE:
        pytest.skip("set P2_E2E_ONLINE_SAMPLE=1 to call the configured model with synthetic data")
    with ExitStack() as stack:
        temp = tmp_path_factory.mktemp("p2-e2e")
        api_port, vite_port = _port(), _port()
        history = temp / "history.sqlite"
        env = dict(
            os.environ,
            LLM_ENABLED="true" if online else "false",
            CHAT_SAMPLE_PORTS="all",
            APP_ENV="development",
            CHAT_SAMPLE_SCENARIO="normal" if online else request.param,
            CHAT_HISTORY_DB_PATH=str(history),
            VITE_API_BASE_URL=f"http://127.0.0.1:{api_port}",
            MYSQL_HOST="127.0.0.1",
            MYSQL_PORT=str(_port()),
            HBASE_ENABLED="false",
            HIVE_ENABLED="false",
            PYTHONUTF8="1",
        )
        if online:
            assert not history.exists()
            env.update(LLM_SESSION_ID=uuid4().hex, RAW_DATA_DIR=str(temp / "empty"))
        for name, port, folder, args in [
            (
                "api",
                api_port,
                ROOT,
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--app-dir",
                    "backend",
                    "--lifespan",
                    "off",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(api_port),
                ],
            ),
            (
                "vite",
                vite_port,
                ROOT / "frontend",
                [
                    shutil.which("node"),
                    "node_modules/vite/bin/vite.js",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(vite_port),
                    "--strictPort",
                ],
            ),
        ]:
            log = temp / f"{name}.log"
            process = subprocess.Popen(
                args,
                cwd=folder,
                env=env,
                stdout=stack.enter_context(log.open("wb")),
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stack.callback(_stop, process)
            for _ in range(240):
                if process.poll() is not None:
                    pytest.fail(log.read_text(encoding="utf8", errors="replace")[-1500:])
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail(f"{name} did not start")
        yield f"http://127.0.0.1:{vite_port}/chat?source=backend", history, request.param


def _shot(page, title):
    if os.getenv("P2_SCREENSHOTS"):
        folder = Path(os.environ["P2_SCREENSHOTS"])
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=folder / f"{title}.png", animations="disabled", timeout=20000)


def _ask(page, text, *, online_case=None):
    page.get_by_label("输入问题").fill(text)
    page.get_by_label("发送问题").evaluate(
        """button => button.addEventListener('click', () => {
          const start = performance.now();
          const previous = new Set(document.querySelectorAll('.timeline-turn'));
          window.replyTiming = {};
          function measure() {
            const partial = document.querySelector('[data-testid="verified-answer"] .streaming-answer-body');
            const current = [...document.querySelectorAll('.timeline-turn')].find(t => !previous.has(t));
            const final = current?.querySelector('.card-answer, .direct-answer')
              ?? document.querySelector('.pause-question');
            const answer = partial ?? final;
            const rect = answer?.getBoundingClientRect();
            if (rect?.width && rect.bottom > 0 && rect.top < innerHeight && answer.innerText.trim()) {
              window.replyTiming.first ??= Math.round(performance.now() - start);
              if (partial) window.replyTiming.partial ??= window.replyTiming.first;
              if (final && !partial) {
                window.replyTiming.done = Math.round(performance.now() - start);
                return;
              }
            }
            if (performance.now() - start < 65000) requestAnimationFrame(measure);
          }
          requestAnimationFrame(measure);
        }, {once:true, capture:true})"""
    )
    with page.expect_response(
        lambda r: r.url.endswith("/api/v1/chat/turn") and r.request.method == "POST"
    ) as response:
        page.get_by_label("发送问题").click()
    r = response.value
    assert r.ok and "ndjson" in r.headers["content-type"]
    events = [json.loads(line) for line in r.body().decode().splitlines() if line]
    assert [e["type"] for e in events if e["type"] in ("final", "error")] == ["final"]
    page.wait_for_function("window.replyTiming.done !== undefined")
    if os.getenv("P2_SCREENSHOTS"):
        timing = page.evaluate("window.replyTiming")
        data = events[-1]["data"]
        record = dict(question=text, width=page.viewport_size["width"], first_ms=timing["first"],
                      done_ms=timing["done"], status=data["status"])
        if online_case:
            record.update(case=online_case, source="SamplePorts", partial_ms=timing.get("partial"),
                          model_usage=data.get("snapshot", {}).get("model_usage"), answer=data.get("answer"))
        with (Path(os.environ["P2_SCREENSHOTS"]) / "sample-timings.ndjson").open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    return r.request.post_data_json, events[-1]["data"]


@pytest.fixture(scope="session")
def online_artifacts():
    root = ROOT / "tmp" / "p2-react-e2e"
    root.mkdir(parents=True, exist_ok=True)
    folder = tempfile.mkdtemp(prefix="online-sample-", dir=root)
    print("Online SamplePorts browser artifacts:", folder, flush=True)
    return folder


@pytest.mark.skipif(not ONLINE_SAMPLE, reason="online model smoke test requires P2_E2E_ONLINE_SAMPLE=1")
@pytest.mark.parametrize("case", ["B01", "O01"])
@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
@pytest.mark.parametrize("services", ["online_sample"], indirect=True)
def test_p2_online_sample_browser(services, case, width, height, online_artifacts, monkeypatch):
    """P2_E2E=1 P2_E2E_ONLINE_SAMPLE=1 pytest tests/e2e/test_p2_chat.py -k online_sample_browser -s"""
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.setenv("P2_SCREENSHOTS", online_artifacts)
    url, history, _ = services
    checklist = json.loads((ROOT / "docs/p2-react/acceptance-40.json").read_text(encoding="utf8"))
    entry = next(e for e in checklist["cases"] if e["id"] == case)
    assert entry["source"] == "sample"
    question, = entry["messages"]
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=width, height=height))
        page.set_default_timeout(65000)
        # This page also requests a P1 overview. Keep that request away from any real port.
        page.route("**/api/v1/**", lambda route: (
            route.continue_() if urlparse(route.request.url).path.startswith("/api/v1/chat/")
            else route.fulfill(status=200, json={"data": {"kpis": []}})
        ))
        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            expect(page.locator(".timeline-turn")).to_have_count(0)
            req, data = _ask(page, question, online_case=case)
            _shot(page, f"{case}-{width}-answer")
            assert req["message"] == question
            assert data["status"] == "answered" and "未使用模型" not in data["answer"]
            usage = data["snapshot"]["model_usage"]
            assert "main_plan" in usage["stages"] and not usage.get("probe_failed")
            assert history.exists()
            with sqlite3.connect(history) as db:
                assert db.execute("SELECT session_id FROM chat_turns").fetchall() == [(req["session_id"],)]
            outputs = data["outputs"]
            assert outputs and all(item["status"] == "ok" for item in outputs)
            for item in outputs:
                assert item["sources"] and all(s["mode"] == "mock" for s in item["sources"])
            if width < 700:
                page.locator(".mobile-switcher button").nth(1).click()
            expect(page.locator(".output-summary")).to_contain_text("样例")
            _shot(page, f"{case}-{width}-result")
            if case == "B01":
                assert data["table"]["rows"] == [{"pile_count": 250}]
                assert "250" in data["answer"]
            else:
                changes = [o["facts"]["change_pct"] for o in outputs if "change_pct" in o["facts"]]
                assert changes == [-4.04, 1.56]
                assert len({item["title"] for item in outputs}) == len(outputs)
                assert "4.04%" in data["answer"] and "1.56%" in data["answer"]
                assert {task["batch_id"] for task in data["plan"]} == {1, 2}
                page.locator(".output-summary [data-output]").last.click()
                expect(page.locator(".result-workbench .conclusion-text")).to_contain_text("1.56%")
                _shot(page, f"{case}-{width}-common")
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
@pytest.mark.parametrize("services", ["normal", "forecast_timeout"], indirect=True)
def test_p2_backend_browser(services, width, height):
    from playwright.sync_api import expect, sync_playwright

    url, history, scenario = services
    narrow = width < 700
    name = f"{scenario}-{width}"
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        context = browser.new_context(viewport=dict(width=width, height=height), accept_downloads=True)
        page = context.new_page()
        page.set_default_timeout(9000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def switch(tab):
            if narrow:
                page.locator(".mobile-switcher button").nth(tab).click()

        def check_width():
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors, errors

        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            # Unified UX: NO ModeToggle (自动/严格) and NO .reply-target quote bar
            expect(page.get_by_role("button", name="自动", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="严格", exact=True)).to_have_count(0)
            expect(page.locator(".reply-target")).to_have_count(0)
            _shot(page, name + "-welcome")
            check_width()

            # Turn 1: Street 96-slot curve
            req, first = _ask(page, FIRST)
            assert "mode" not in req and "parent_turn_id" not in req and "parent_output_id" not in req
            assert first["table"]["row_count"] == 96
            expect(page.locator(".reply-target")).to_have_count(0)
            expect(page.get_by_test_id("turn-full-answer").last).to_be_visible()
            expect(page.get_by_test_id("inline-compact-table").last).to_be_visible()
            switch(1)
            expect(page.locator(".output-summary")).to_contain_text("样例")
            _shot(page, name + "-curve")
            switch(0)

            # Turn 2: Natural multi-source follow-up (comparison + forecast risk in parallel)
            if not narrow:
                page.evaluate(
                    """() => {
                    window.observed = {};
                    const monitor = new MutationObserver(() => {
                        const progress = document.querySelector('.stage-progress.live');
                        if (!progress) return;
                        if (progress.querySelectorAll('.stage-node.status-running').length >= 2)
                            window.observed.parallel = true;
                        if (document.querySelector('.output-summary .overview')?.innerText.includes('已返回 1 项'))
                            window.observed.early = true;
                    });
                    monitor.observe(document.body, {subtree: true, childList: true, attributes: true});
                    window.monitor = monitor;
                }"""
                )
            req, second = _ask(page, SECOND)
            assert "parent_turn_id" not in req and "parent_output_id" not in req and "mode" not in req
            assert second["outputs"][0]["facts"]["change_pct"] == -4.04
            expect(page.get_by_test_id("inline-output-tabs").last).to_be_visible()
            switch(1)
            expect(page.locator("[data-output=comparison]")).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".result-workbench .conclusion-text")).to_contain_text("4.04%")
            if not narrow:
                assert page.evaluate("() => { window.monitor.disconnect(); return window.observed }") == {
                    "parallel": True,
                    "early": True,
                }
                page.locator(".steps-collapsed-pill").last.click()
                expect(page.locator(".steps-expanded")).to_contain_text("B · 查询")
                expect(page.locator(".steps-expanded")).to_contain_text("E · 分析")
                page.locator(".steps-collapse-btn").click()
            expect(page.get_by_test_id("kpi-highlight-strip")).to_contain_text("前 5 天同期均值")
            expect(page.get_by_test_id("kpi-highlight-strip")).not_to_contain_text("全天峰值")
            _shot(page, name + "-comparison")
            page.locator("[data-output=risk]").click()
            expect(page.locator("[data-output=risk]")).to_have_attribute("aria-pressed", "true")
            _shot(page, name + "-risk")
            check_width()

            if scenario == "forecast_timeout":
                assert second["outputs"][1]["status"] == "unavailable"
                expect(page.locator("[data-output=risk]")).to_contain_text("不可用")
                expect(page.locator(".evidence-tabs-panel")).to_contain_text("超时")
                expect(page.locator(".jump-btn")).to_be_disabled()
                expect(page.get_by_test_id("export-menu-btn")).to_have_count(0)
                page.locator("[data-output=comparison]").click()
                expect(page.locator(".result-workbench")).to_contain_text("4.04%")
                return

            assert second["outputs"][1]["facts"]["overload_count"] == 0
            expect(page.get_by_test_id("kpi-highlight-strip")).to_contain_text("过载网格")
            page.get_by_role("tab", name="SQL 与口径").click()
            panel = page.locator(".evidence-tabs-panel")
            expect(panel).to_contain_text("sample-20260907")
            expect(panel).to_contain_text("19:45–20:00")
            expect(panel).not_to_contain_text("dws_panel")
            with page.expect_download() as risk_file:
                page.get_by_test_id("export-menu-btn").click()
                page.get_by_test_id("export-csv-btn").click()
            csv = risk_file.value.path().read_text(encoding="utf-8-sig")
            assert "100_122" in csv and "2026-09-02" not in csv
            _shot(page, name + "-risk-evidence")

            # Jump to P1 forecast dashboard preserves slot/focus/street linkage
            page.locator(".jump-btn").click()
            page.wait_for_url("**/forecast**")
            risk_route = parse_qs(urlparse(page.url).query)
            assert risk_route["slot"] == ["80"] and risk_route["focus"] == ["杨浦区"]
            assert risk_route["street"] == ["长海路街道"] and "grid" not in risk_route

            # Return & reload: persisted state intact, still no quote bar or mode toggle
            page.goto(url)
            page.reload()
            expect(page.locator(".reply-target")).to_have_count(0)
            expect(page.get_by_role("button", name="追问此项")).to_have_count(0)
            switch(1)
            expect(page.locator("[data-output=risk]")).to_have_attribute("aria-pressed", "true")
            page.locator("[data-output=comparison]").click()
            page.get_by_role("tab", name="SQL 与口径").click()
            expect(page.locator(".evidence-tabs-panel")).to_contain_text("dws_panel")
            expect(page.locator(".evidence-tabs-panel")).to_contain_text("每日有效网格")
            expect(page.locator(".evidence-tabs-panel")).not_to_contain_text("sample-20260907")
            page.get_by_text("绑定参数", exact=True).first.click()
            expect(page.locator(".ev-read details[open]")).to_contain_text("长海路街道")
            # Exercise the copy path without touching the operator's OS clipboard.
            page.evaluate("""Object.defineProperty(navigator,'clipboard',{configurable:true,
                value:{writeText: async sql => { window.testSql = sql; }}})""")
            page.locator(".evidence-embedded button.copy").click()
            copied_sql = page.evaluate("window.testSql")
            assert "长海路街道" in copied_sql and "dws_panel" in copied_sql
            assert "%s" not in copied_sql and ":street" not in copied_sql
            _shot(page, name + "-comparison-evidence")
            check_width()
            with page.expect_download() as info:
                page.get_by_test_id("export-menu-btn").click()
                page.get_by_test_id("export-csv-btn").click()
            assert "2026-09-02" in info.value.path().read_text(encoding="utf-8-sig")

            # Favorite turn 2
            page.locator(".evidence-actions .fav-btn").click()
            expect(page.locator(".evidence-actions .fav-btn")).to_have_attribute("aria-pressed", "true")

            # Turn 3: Natural common-grid follow-up via session memory (NO quote bar, NO parent_turn_id!)
            switch(0)
            req, third = _ask(page, THIRD)
            assert "parent_turn_id" not in req and "parent_output_id" not in req
            assert third["outputs"][0]["facts"]["change_pct"] == 1.56
            assert [t["tool"] for t in third["trace"] if t["status"] == "ok"] == ["hive_query"]
            switch(1)
            expect(page.locator(".result-workbench")).to_contain_text("1.56%")
            _shot(page, name + "-common")
            check_width()

            # SQLite persistence check (turns + evidence pool + favorite flag)
            with sqlite3.connect(history) as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM chat_turns WHERE session_id=?", (req["session_id"],)
                    ).fetchone()[0]
                    == 3
                )
                saved = json.loads(
                    db.execute(
                        "SELECT result_json FROM chat_turns WHERE turn_id=?", (third["turn_id"],)
                    ).fetchone()[0]
                )
                assert saved == third
                assert (
                    db.execute(
                        "SELECT favorite FROM chat_turns WHERE turn_id=?", (second["turn_id"],)
                    ).fetchone()[0]
                    == 1
                )
                assert (
                    db.execute(
                        "SELECT count(*) FROM chat_evidence WHERE session_id=?", (req["session_id"],)
                    ).fetchone()[0]
                    >= 3
                )

            page.locator(".jump-btn").click()
            page.wait_for_url("**/history**")
            route = parse_qs(urlparse(page.url).query)
            assert "79" in route.get("slot", []) and "长海路街道" in route.get("street", [])
            page.locator(".chat-link").click()
            page.wait_for_url("**/chat")
            view = """() => {
              const {date,slot,metric,focusDistrict,focusStreet} = JSON.parse(localStorage.getItem('evcharging.ui.a1'));
              return {date,slot,metric,focusDistrict,focusStreet};
            }"""
            saved = page.evaluate(view)
            assert saved["focusStreet"] == "长海路街道" and saved["slot"] == 79
            page.get_by_label("返回大屏", exact=True).click()
            page.wait_for_url("**/history")
            assert saved == page.evaluate(view)
            page.goto(url)

            # Clicking an older turn focuses right workbench without mutating/forking session memory
            if not narrow:
                page.locator(".timeline-turn .result-card").first.click()
                expect(page.locator(".result-workbench")).to_contain_text("96")
                _, repeat_common = _ask(page, "排除缺测影响后还在下降吗？只看这次对比，不更新窗口。")
                assert repeat_common["outputs"][0]["facts"]["change_pct"] == 1.56
                assert [t["tool"] for t in repeat_common["trace"] if t["status"] == "ok"] == []

            # New chat -> Clarify persistence + resume + cancel + clean topic switch
            page.get_by_label("新对话", exact=True).click()
            question = "杨浦区的负荷是多少"
            _, clarification = _ask(page, question)
            assert clarification["status"] == "clarify"
            expect(page.get_by_label("澄清确认")).to_be_visible()
            page.reload()
            expect(page.get_by_label("澄清确认")).to_be_visible()
            with page.expect_response("**/api/v1/chat/turn") as response:
                page.locator(".pause-chip").first.click()
            resumed = json.loads(response.value.body().decode().splitlines()[-1])["data"]
            assert resumed["turn_id"] == clarification["turn_id"]
            assert resumed["status"] == "answered"
            expect(page.locator(".reply-target")).to_have_count(0)

            page.get_by_label("输入问题").fill("长海路街道最新的负荷比过去五天同期如何？下一段有风险吗？")
            with page.expect_request("**/api/v1/chat/turn"):
                page.get_by_label("发送问题").click()
            page.locator(".cancel-btn").click()
            expect(page.get_by_text("已停止本次查询，可继续提问。")).to_be_visible()

            _, fresh = _ask(page, "上海市总共有多少根充电桩")
            assert fresh["table"]["rows"] == [{"pile_count": 250}]
            expect(page.get_by_test_id("inline-kpi-strip").last).to_be_visible()
            expect(page.locator(".reply-target")).to_have_count(0)
            check_width()

            # Both windows have the same SQLite pause. Cancelling must invalidate the other one.
            page.get_by_label("新对话", exact=True).click()
            _, paused = _ask(page, question)
            assert paused["status"] == "clarify"
            other = page.context.new_page()
            try:
                other.goto(url)
                expect(other.get_by_label("澄清确认")).to_be_visible(timeout=30000)
                with page.expect_response("**/chat/turns/" + paused["turn_id"]) as cancelled:
                    page.locator(".cancel-pause").click()
                assert cancelled.value.ok
                expect(page.locator(".pause-panel")).to_have_count(0)
                other.get_by_label("补充说明").fill("保留未发送的说明")
                with other.expect_response("**/api/v1/chat/turn") as stale:
                    other.locator(".pause-submit").click()
                assert stale.value.status == 409
                assert stale.value.json()["error"]["code"] == "PAUSE_EXPIRED"
                expect(other.get_by_label("输入问题")).to_have_value("保留未发送的说明")
                other.reload()
                expect(other.get_by_label("输入问题")).to_be_enabled(timeout=30000)
            finally:
                other.close()
        except Exception:
            _shot(page, name + "-failure")
            print(
                "Page errors",
                errors,
                "URL",
                page.url,
                "Visible text",
                page.locator("body").inner_text()[-900:],
            )
            raise
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
@pytest.mark.parametrize("services", ["normal"], indirect=True)
def test_p2_delayed_hybrid_stream(services, width, height):
    """Exercise the 22-event UI fixture separately from real FastAPI and SamplePorts."""
    from playwright.sync_api import expect, sync_playwright

    url, _, _ = services
    fixture = ROOT / "docs" / "p2-react" / "hybrid-turn.ndjson"
    events = [json.loads(row) for row in fixture.read_text(encoding="utf-8").splitlines() if row]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel=os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None),
            headless=True,
        )
        page = browser.new_page(viewport=dict(width=width, height=height))
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(9000)

        def switch(tab):
            if width < 700:
                page.locator(".mobile-switcher button").nth(tab).click()

        def ask(question):
            page.get_by_label("输入问题").fill(question)
            page.get_by_label("发送问题").click()

        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            page.evaluate(
                """events => {
                  const original = window.fetch;
                  let turn = 0;
                  window.fetch = (url, options) => {
                    if (url !== '/api/v1/chat/turn') return original(url, options);
                    const {session_id, message} = JSON.parse(options.body);
                    const turn_id = 'delayed-' + ++turn;
                    if (message === '重写') return Promise.resolve(Response.json({data:{
                      session_id, turn_id, answer:'样本范围会影响总量比较。', outputs:[], trace:[], sources:[],
                      status:'answered', chart_type:'none'
                    }}));
                    if (message === '并发请求') return Promise.resolve(Response.json({
                      error:{code:'SESSION_BUSY',message:'另一个窗口正在回答'}
                    }, {status:409}));
                    const rows = JSON.parse(JSON.stringify(events));
                    rows.forEach(e => Object.assign(e, {session_id,turn_id}));
                    Object.assign(rows.at(-1).data, {session_id,turn_id});
                    return Promise.resolve(new Response(new ReadableStream({
                      start(controller) {
                        const push = records => controller.enqueue(
                          new TextEncoder().encode(records.map(e => JSON.stringify(e)+'\\n').join(''))
                        );
                        push([...rows.slice(0,8), {type:'answer_delta',delta:'错误草稿 99%'}]);
                        window.secondBatch = () => push(rows.slice(8,-1));
                        window.finishTurn = () => {
                          if (controller.desiredSize !== null) {
                            try { push(rows.slice(-1)); controller.close(); } catch {}
                          }
                        };
                      }
                    }),{headers:{'Content-Type':'application/x-ndjson'}}));
                  };
                }""", events,
            )
            ask("比较两日充电量")
            first = page.get_by_test_id("verified-answer")
            expect(first).to_be_in_viewport()
            expect(first).to_contain_text("30 降至 20")
            expect(page.locator("body")).not_to_contain_text("99%")
            _shot(page, f"hybrid-{width}-first")
            page.evaluate("window.secondBatch()")
            expect(first).to_contain_text("15 增至 20")
            expect(page.locator(".stage-progress.live .stage-node")).to_have_count(9)
            expect(page.locator(".stage-progress.live")).to_contain_text("第 2 批")
            switch(1)
            expect(page.locator(".conclusion-text")).to_contain_text("30 降至 20")
            page.locator("[data-output=aligned_comparison]").click()
            expect(page.locator(".conclusion-text")).to_contain_text("15 增至 20")
            page.evaluate("window.finishTurn()")
            expect(page.locator("[data-output=aligned_comparison]")).to_have_attribute("aria-pressed", "true")
            switch(0)
            expect(page.get_by_test_id("turn-full-answer")).to_contain_text("方向相反")
            _shot(page, f"hybrid-{width}-final")
            ask("重写")
            expect(page.locator(".direct-answer")).to_contain_text("样本范围会影响总量比较")
            expect(page.locator(".timeline-turn.latest .steps-row")).to_have_count(0)
            switch(1)
            expect(page.locator(".conclusion-text")).to_contain_text("15 增至 20")
            page.locator("[data-output=out_daily]").click()
            expect(page.locator(".conclusion-text")).to_contain_text("30 降至 20")
            switch(0)
            expect(page.get_by_test_id("turn-full-answer")).to_contain_text("方向相反")
            ask("再比较一次")
            expect(first).to_be_in_viewport()
            page.locator(".cancel-btn").click()
            page.evaluate("window.finishTurn()")
            expect(page.locator(".timeline-turn.latest .interrupted-note")).to_be_visible()
            expect(page.get_by_test_id("turn-full-answer").last).not_to_contain_text("方向相反")
            ask("并发请求")
            expect(page.locator(".timeline-notice")).to_contain_text("另一个窗口")
            expect(page.get_by_label("输入问题")).to_have_value("并发请求")
            assert not errors, errors
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        finally:
            browser.close()
