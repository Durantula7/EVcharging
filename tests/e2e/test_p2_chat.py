"""Real Vite -> FastAPI NDJSON -> Unified LangGraph -> SamplePorts -> SQLite E2E verification."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.getenv("P2_E2E") != "1", reason="set P2_E2E=1 to launch Vite, API and Chromium"),
]
ROOT = Path(__file__).resolve().parents[2]
FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _stop(process):
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=12)


@pytest.fixture(params=["normal", "forecast_timeout"])
def services(request, tmp_path_factory):
    with ExitStack() as stack:
        temp = tmp_path_factory.mktemp("p2-e2e")
        api_port, vite_port = _port(), _port()
        history = temp / "history.sqlite"
        env = dict(
            os.environ,
            LLM_ENABLED="false",
            CHAT_SAMPLE_PORTS="all",
            APP_ENV="development",
            CHAT_SAMPLE_SCENARIO=request.param,
            CHAT_HISTORY_DB_PATH=str(history),
            VITE_API_BASE_URL=f"http://127.0.0.1:{api_port}",
            MYSQL_HOST="127.0.0.1",
            MYSQL_PORT=str(_port()),
            HBASE_ENABLED="false",
            HIVE_ENABLED="false",
            PYTHONUTF8="1",
        )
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
        page.screenshot(path=folder / f"{title}.png", full_page=True, animations="disabled")


def _ask(page, text):
    page.get_by_label("输入问题").fill(text)
    with page.expect_response(
        lambda r: r.url.endswith("/api/v1/chat/turn") and r.request.method == "POST"
    ) as response:
        page.get_by_label("发送问题").click()
    r = response.value
    assert r.ok and "ndjson" in r.headers["content-type"]
    events = [json.loads(line) for line in r.body().decode().splitlines() if line]
    assert [e["type"] for e in events if e["type"] in ("final", "error")] == ["final"]
    return r.request.post_data_json, events[-1]["data"]


@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
def test_p2_backend_browser(services, width, height):
    from playwright.sync_api import expect, sync_playwright

    url, history, scenario = services
    narrow = width < 700
    name = f"{scenario}-{width}"
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=width, height=height), accept_downloads=True)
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
            expect(page.get_by_label("输入问题")).to_be_visible()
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
            expect(page.locator(".output-summary")).to_contain_text("4.04%")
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
