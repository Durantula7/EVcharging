"""Vite -> FastAPI NDJSON -> Main + Data Agent -> SamplePorts or live MySQL -> SQLite."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import ExitStack
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

from scripts.p2_live_deepseek import stream_matches

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.getenv("P2_E2E") != "1", reason="set P2_E2E=1 to launch Vite, API and Chromium"),
]
ROOT = Path(__file__).resolve().parents[2]
FIRST = "看长海路街道 9 月 7 日全天负荷"
SECOND = "这里最新的负荷比前五天同期怎样？下个时段有风险吗？"
THIRD = "只比较六天都有记录的网格呢？"
ONLINE_SAMPLE = os.getenv("P2_E2E_ONLINE_SAMPLE") == "1"
LIVE_DEEPSEEK = os.getenv("P2_E2E_LIVE_DEEPSEEK") == "1"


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
    live = request.param == "live_deepseek"
    if live and not LIVE_DEEPSEEK:
        pytest.skip("set P2_E2E_LIVE_DEEPSEEK=1 to call DeepSeek and read MySQL")
    if online and not ONLINE_SAMPLE:
        pytest.skip("set P2_E2E_ONLINE_SAMPLE=1 to call the configured model with synthetic data")
    with ExitStack() as stack:
        temp = tmp_path_factory.mktemp("p2-e2e")
        api_port, vite_port = _port(), _port()
        history = temp / "history.sqlite"
        env = dict(
            os.environ,
            LLM_ENABLED="true" if online or live else "false",
            APP_ENV="development",
            CHAT_HISTORY_DB_PATH=str(history),
            VITE_API_BASE_URL=f"http://127.0.0.1:{api_port}",
            HBASE_ENABLED="false",
            HIVE_ENABLED="false",
            PYTHONUTF8="1",
        )
        if not live:
            scenario = "normal" if online else "hive_timeout" if request.param == "mixed" else request.param
            env.update(CHAT_SAMPLE_PORTS="all", CHAT_SAMPLE_SCENARIO=scenario,
                       MYSQL_HOST="127.0.0.1", MYSQL_PORT=str(_port()))
        if online:
            assert not history.exists()
            env.update(LLM_SESSION_ID=uuid4().hex, RAW_DATA_DIR=str(temp / "empty"))
        for name, port, folder, args in [
            (
                "api",
                api_port,
                ROOT,
                [sys.executable, "-B", str(Path(__file__).with_name("p2_chat_api.py")), request.param, str(api_port)],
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
                stdout=subprocess.DEVNULL if live else stack.enter_context(log.open("wb")),
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stack.callback(_stop, process)
            for _ in range(240):
                if process.poll() is not None:
                    if live:
                        pytest.fail(f"{name} exited. Check DeepSeek, MySQL, P2_E2E_ENV_FILE and dependencies.")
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


def _ask(page, text, *, online_case=None, live=False):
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
    req = r.request.post_data_json
    assert stream_matches(events, req, r.headers.get("x-request-id"))
    assert req["contract_version"] == 2
    assert set(req) <= {"session_id","client_turn_id","message","context","focus_ref","contract_version"}
    assert 8 <= len(req["client_turn_id"]) <= 80
    if live:
        assert events[-1]["meta"]["mode"] == "real" and not events[-1]["meta"].get("placeholder")
    page.wait_for_function("window.replyTiming.done !== undefined")
    if os.getenv("P2_SCREENSHOTS"):
        Path(os.environ["P2_SCREENSHOTS"]).mkdir(parents=True,exist_ok=True)
        timing = page.evaluate("window.replyTiming")
        data = events[-1]["data"]
        record = dict(question=text, width=page.viewport_size["width"], first_ms=timing["first"],
                      done_ms=timing["done"], status=data["status"])
        if online_case or live:
            record.update(case=online_case, source="MySQL" if live else "SamplePorts", partial_ms=timing.get("partial"),
                          model_usage=data.get("usage"), answer=data.get("answer"))
        file = "live-timings.ndjson" if live else "sample-timings.ndjson"
        with (Path(os.environ["P2_SCREENSHOTS"]) / file).open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
    return req, events[-1]["data"]


def _saved_turns(history, session_id):
    with sqlite3.connect(history) as db:
        rows = db.execute("SELECT result_json FROM chat_turns WHERE session_id=? ORDER BY turn_index",
                          (session_id,)).fetchall()
    return [json.loads(row[0]) for row in rows]


@pytest.mark.parametrize("services", ["normal"], indirect=True)
def test_p2_hbase_evidence(services):
    """Receipts must match the exact point key or scan prefix sent by FastAPI."""
    from playwright.sync_api import expect, sync_playwright

    url, _, _ = services
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=1440, height=940))
        try:
            page.goto(url)
            for question, field, label, key in [
                ("用 HBase 查杨浦区长海路街道 9 月 7 日全天负荷", "row_prefix", "扫描前缀", "杨浦区|长海路街道|2026-09-07|"),
                ("用 HBase 查询网格 125_120 9 月 7 日 18 点充电负荷", "rowkey", "行键", "125_120|2026-09-07|73"),
            ]:
                _, data = _ask(page, question)
                trace, = data["outputs"][0]["trace"]
                assert trace["engine"] == "hbase" and trace["params"][field] == key
                assert trace["read_id"] == data["read_log"][0]["read_id"] and data["usage"]["reads"] == 1
                turn = page.locator(".timeline-turn").last
                turn.locator(".steps-collapsed-pill").click()
                expect(turn.locator(".read-log")).to_contain_text(label + " " + key)
                page.get_by_role("tab", name="SQL 与口径").click()
                evidence = page.locator(".evidence-embedded")
                expect(evidence).to_contain_text(label + " " + key)
                expect(evidence).to_contain_text("执行日志 · 1 次读取")
                expect(evidence.locator(".sql-code")).to_have_count(0)
        finally:
            browser.close()


@pytest.mark.parametrize("services", ["hive_timeout", "mixed"], indirect=True)
def test_p2_hive_switch(services):
    """Exercise a single failed card and a mixed result through the same browser controls."""
    from playwright.sync_api import expect, sync_playwright

    url, history, scenario = services
    mixed = scenario == "mixed"
    question = ("杨浦区9月7日历史充电量只用 Hive 查，浦东新区9月7日18点的滚动预测负荷。"
                if mixed else "用 Hive 查询 9月1日全市车流量的总量")
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=390, height=844) if mixed else dict(width=1440, height=940))
        page.set_default_timeout(15000)
        panel = page.get_by_label("澄清确认")
        composer = page.get_by_label("输入问题")
        try:
            page.goto(url)
            expect(composer).to_be_visible(timeout=30000)
            for action in ("decline", "confirm", "cancel"):
                if action != "decline":
                    page.get_by_label("新对话", exact=True).click()
                _, first = _ask(page, question)
                assert first["status"] == ("partial" if mixed else "clarify")
                assert first["clarify"]["slot"] == "source_fallback"
                assert any(o["status"] == "unavailable" for o in first["outputs"])
                assert sorted(r["engine"] for r in first["read_log"]) == (["forecast", "hive"] if mixed else ["hive"])
                # Show both the result and prompt immediately without a reload.
                expect(panel).to_be_visible()
                expect(composer).to_be_disabled()
                expect(page.locator(".timeline-turn")).to_have_count(1)
                expect(page.get_by_label("补充说明")).to_have_count(0)
                if mixed:
                    expect(page.get_by_test_id("inline-output-tabs")).to_be_visible()
                    expect(page.locator(".turn-status")).to_contain_text("部分完成")
                elif action == "decline":
                    page.get_by_role("tab", name="SQL 与口径").click()
                    evidence = page.locator(".evidence-embedded")
                    expect(evidence).to_contain_text("读取未成功")
                    expect(evidence).to_contain_text(first["outputs"][0]["trace"][0]["summary"])
                if action == "confirm":
                    page.reload()
                    expect(panel).to_be_visible(timeout=30000)
                    expect(page.locator(".timeline-turn")).to_have_count(1)
                    _shot(page, f"{scenario}-restored")
                if action == "cancel":
                    with page.expect_response("**/chat/turns/" + first["turn_id"]) as response:
                        panel.locator(".cancel-pause").click()
                    assert response.value.ok
                    assert not response.value.json()["data"]["turn"]["result"].get("clarify")
                else:
                    choice = "switch_mysql" if action == "confirm" else "keep_hive"
                    option = next(o for o in first["clarify"]["options"] if o["id"] == choice)
                    with page.expect_response("**/api/v1/chat/turn") as response:
                        panel.get_by_role("button", name=option["label"]).click()
                    assert response.value.ok
                    req = response.value.request.post_data_json
                    assert req["followup" if mixed else "resume"] == {"turn_id":first["turn_id"], "choice_id":choice}
                    assert ("client_turn_id" in req) == mixed and "focus_ref" not in req
                    assert ("resume" in req) != mixed and req["message"] == option["label"]
                    events = [json.loads(line) for line in response.value.body().splitlines() if line]
                    assert stream_matches(events, req, response.value.headers.get("x-request-id"))
                    result = events[-1]["data"]
                    assert (result["turn_id"] != first["turn_id"]) == mixed
                    assert result["status"] == "answered"
                    if action == "confirm":
                        assert [(r["engine"], r["status"]) for r in result["read_log"]] == [("mysql", "ok")]
                        assert ("杨浦区" if mixed else "车流量") in result["answer"]
                    else:
                        assert result["usage"]["reads"] == 0 and not result["read_log"]
                expect(composer).to_be_enabled()
                expect(panel).to_have_count(0)
                saved = _saved_turns(history, first["session_id"])
                assert len(saved) == (2 if mixed and action != "cancel" else 1)
                if mixed:
                    assert saved[0]["status"] == "partial" and saved[0]["outputs"] == first["outputs"]
                page.reload()
                expect(page.locator(".timeline-turn")).to_have_count(len(saved), timeout=30000)
                expect(composer).to_be_enabled()
                expect(panel).to_have_count(0)
        finally:
            browser.close()


def _verified_models(history, data, offset=0):
    usage = data["usage"]
    assert {"main", "data_plan"} <= set(usage["stages"]) and not usage["failures"]
    lines = history.with_suffix(".models").read_text(encoding="utf-8").splitlines()
    models = [json.loads(line) for line in lines[offset:]]
    assert len(models) == usage["calls"] == len(usage["stages"])
    assert all(m.startswith("deepseek-") for m in models)
    assert all(not card["facts"].get("data_fallback") for card in data["outputs"])
    assert all(s["mode"] == "real" for c in data["outputs"] for s in c["sources"] + c["evidence"])
    assert _saved_turns(history, data["session_id"]) == [data]
    return models


@pytest.mark.parametrize("services", ["live_deepseek"], indirect=True)
def test_p2_live_deepseek_mysql(services):
    """Opt in with P2_E2E=1 P2_E2E_LIVE_DEEPSEEK=1 and optional P2_E2E_ENV_FILE."""
    from playwright.sync_api import expect, sync_playwright

    url, history, _ = services
    expected = int(history.with_suffix(".total").read_text(encoding="utf-8"))
    assert expected > 0
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=1440, height=940))
        page.set_default_timeout(65000)
        # Keep this isolated process limited to chat. No P1 dashboard data or writes.
        page.route("**/api/v1/**", lambda route: (
            route.continue_() if urlparse(route.request.url).path.startswith("/api/v1/chat/") else route.abort()
        ))
        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            _, data = _ask(page, "上海市总共有多少根充电桩", live=True)
            assert data["status"] == "answered" and not data["unmet"]
            models = _verified_models(history, data)
            assert [(r["engine"], r["status"]) for r in data["read_log"]] == [("mysql", "ok")]
            card, = data["outputs"]
            assert card["status"] == "ok" and card["sources"]
            assert card["table"]["rows"] == [{"pile_count": expected}]
            answer = page.get_by_test_id("turn-full-answer")
            expect(answer).to_be_visible()
            assert str(expected) in answer.inner_text().replace(",", "")
            trace, = card["trace"]
            assert trace["read_id"] == data["read_log"][0]["read_id"] and trace["engine"] == "mysql"
            page.locator(".steps-collapsed-pill").click()
            expect(page.locator(".read-log")).to_contain_text("本轮实际读取 1 次")
            page.get_by_role("tab", name="SQL 与口径").click()
            expect(page.locator(".ev-read > b")).to_contain_text("MySQL")
            expect(page.locator(".ev-read > .sql-code")).to_have_text(trace["sql"])
            _shot(page, "live-deepseek-mysql")
            print("DeepSeek / MySQL", dict(models=models, stages=data["usage"]["stages"], piles=expected,
                                         timing_ms=page.evaluate("window.replyTiming")), flush=True)
            page.reload()
            expect(answer).to_be_visible()
            assert str(expected) in answer.inner_text().replace(",", "")
            expect(page.locator(".timeline-turn")).to_have_count(1)

            # The isolated live process deliberately disables the optional Hive
            # connector. The comparison must keep the single real MySQL receipt.
            page.get_by_label("新对话", exact=True).click()
            _, pair = _ask(page, "用 MySQL 和 Hive 对账，9月7日全市18点的充电负荷是否一致？", live=True)
            pair_models = _verified_models(history, pair, offset=len(models))
            print("DeepSeek / Hive disabled", dict(models=pair_models, stages=pair["usage"]["stages"],
                                                   timing_ms=page.evaluate("window.replyTiming")), flush=True)
            assert pair["status"] == "partial" and pair["usage"]["reads"] == 1
            assert [r["engine"] for r in pair["read_log"]] == ["mysql"]
            receipts = {o["trace"][0]["engine"]: o for o in pair["outputs"]}
            assert receipts["mysql"]["status"] == "ok" and receipts["hive"]["status"] == "unavailable"
            failed = receipts["hive"]["trace"][0]
            assert failed["status"] == "failed" and not failed.get("read_id")
            tabs = page.locator(".output-summary .choices")
            expect(tabs).to_contain_text("MySQL")
            expect(tabs).to_contain_text("Hive")
            tabs.get_by_role("button", name="Hive").click()
            page.get_by_role("tab", name="SQL 与口径").click()
            expect(page.locator(".evidence-embedded")).to_contain_text(failed["summary"])
            page.locator(".steps-collapsed-pill").click()
            expect(page.locator(".read-log")).to_contain_text("本轮实际读取 1 次")
            expect(page.locator(".read-log")).not_to_contain_text("Hive")
            _shot(page, "live-hive-disabled")
        finally:
            browser.close()


@pytest.mark.parametrize("services", ["live_deepseek"], indirect=True)
@pytest.mark.parametrize("question,partition,entity,groups,n", [
    ("9月1日至7日，每天充电量最高的三个街道分别是哪些？给出各自的电量。", "date", "street", 7, 3),
    ("9月7日各区充电量最高的两个网格分别是哪些？列出电量。", "district", "grid_id", 16, 2),
], ids=["daily-streets", "district-grids"])
def test_p2_live_deepseek_partition(services, question, partition, entity, groups, n):
    """Check every rank against the independent history APIs and follow a non-first row."""
    from playwright.sync_api import expect, sync_playwright

    url, history, _ = services
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None))
        page = browser.new_page(viewport=dict(width=1440, height=940))
        page.set_default_timeout(65000)
        try:
            page.goto(url)
            _, data = _ask(page, question, live=True)
            models = _verified_models(history, data)
            assert data["status"] == "answered" and not data["unmet"]
            assert [(r["engine"], r["status"]) for r in data["read_log"]] == [("mysql", "ok")]
            card, = data["outputs"]
            assert card["status"] == "ok" and card["sources"] and card["evidence"]
            assert card["semantic"]["query_spec"]["partition_by"] == [partition]
            table = card["table"]
            rows = table["rows"]
            assert not table["truncated"] and table["row_count"] == len(rows) == groups * n
            columns = [c["key"] for c in table["columns"]]
            assert columns[:2] == [partition, "group_rank"] and columns[-2:] == [entity, "energy_kwh"]
            main = page.locator(".canvas-stage .data-table tbody tr")
            expect(main).to_have_count(len(rows))
            expect(page.locator(".inline-table tbody tr")).to_have_count(len(rows))
            expect(page.locator(".jump-btn")).to_be_disabled()
            expect(page.locator(".question-map")).to_have_count(0)
            cells = main.evaluate_all("rows => rows.map(r => Array.from(r.cells, c => c.innerText.trim()))")
            for row, rendered in zip(rows, cells, strict=True):
                assert rendered[:-1] == [str(row[k]) for k in columns[:-1]]
                expected = Decimal(str(round(row["energy_kwh"], 8))).quantize(Decimal(".01"), ROUND_HALF_UP)
                assert Decimal(rendered[-1].replace(",", "")) == expected
            _shot(page, "rank-" + partition)

            target = rows[n + 1]
            day = target.get("date") or card["window"]["date"]
            with page.expect_response("**/history/heatmap?*") as response:
                main.nth(n + 1).locator(".locate-row").click()
            heat = response.value.json()
            assert heat["meta"]["mode"] == "real" and not heat["meta"]["placeholder"]
            city = heat["data"]
            assert city["date"] == day and not city.get("date_range") and city["metric"] == "energy_kwh"
            assert city["returned_count"] == city["total_count"] == len(city["points"])
            assert any(p[entity] == target[entity] and (not target.get("district") or p["district"] == target["district"])
                       for p in city["points"])
            expect(page.locator(".locate-row[aria-current=location]")).to_have_count(1)
            expect(page.locator(".map-override-bar")).to_contain_text(target[entity])
            expect(page.locator(".question-map .map-caption")).to_contain_text(day)
            caption = ".map-caption" if entity == "street" else ".map-note"
            expect(page.locator(".question-map " + caption)).to_contain_text(target[entity])
            expect(page.locator(".question-map")).to_be_in_viewport()
            _shot(page, "rank-map-" + partition)

            reference = defaultdict(list)
            if partition == "date":
                for i in range(1, groups + 1):
                    date = f"2026-09-0{i}"
                    reply = page.request.get(url.split("/chat")[0] + "/api/v1/history/rankings",
                                             params=dict(date=date, kind="street", limit=n)).json()
                    assert reply["meta"]["mode"] == "real" and reply["data"]["metric"] == "energy_kwh"
                    reference[date] = [(p["name"], p["value"]) for p in reply["data"]["items"]]
            else:
                for point in city["points"]:
                    if point["value"] is not None:
                        reference[point["district"]].append((point["grid_id"], point["value"]))
                for values in reference.values():
                    values.sort(key=lambda pair: (-pair[1], pair[0]))
            assert len(reference) == groups
            assert [(r[partition], r["group_rank"]) for r in rows] == [
                (group, rank) for group in dict.fromkeys(r[partition] for r in rows) for rank in range(1, n + 1)]
            for row in rows:
                key, value = reference[row[partition]][row["group_rank"] - 1]
                assert row[entity] == key and row["energy_kwh"] == pytest.approx(value, rel=0, abs=1e-6)

            page.locator(".jump-btn").click()
            page.wait_for_url("**/history**")
            route = parse_qs(urlparse(page.url).query)
            assert route["date"] == [day] and route["metric"] == ["energy_kwh"] and route["slot"] == ["0"]
            assert "from_date" not in route and "to_date" not in route
            assert route["street" if entity == "street" else "grid"] == [target[entity]]
            if target.get("district"):
                assert route["focus"] == [target["district"]]
            page.locator(".chat-link").click()
            page.wait_for_url("**/chat")
            expect(page.locator(".map-override-bar")).to_contain_text(target[entity])
            expect(main).to_have_count(len(rows))
            page.reload()
            expect(main).to_have_count(len(rows), timeout=30000)
            expect(page.locator(".jump-btn")).to_be_disabled()
            print("DeepSeek / MySQL ranks", partition, len(rows), models, data["usage"]["stages"], flush=True)
        finally:
            browser.close()


@pytest.fixture(scope="session")
def online_artifacts():
    root = ROOT / "tmp" / "p2-dual-e2e"
    root.mkdir(parents=True, exist_ok=True)
    folder = tempfile.mkdtemp(prefix="online-sample-", dir=root)
    print("Online SamplePorts browser artifacts:", folder, flush=True)
    return folder


@pytest.mark.skipif(not ONLINE_SAMPLE, reason="online model smoke test requires P2_E2E_ONLINE_SAMPLE=1")
@pytest.mark.parametrize("case", ["B01", "O01", "window", "diagnosis"])
@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
@pytest.mark.parametrize("services", ["online_sample"], indirect=True)
def test_p2_online_sample_browser(services, case, width, height, online_artifacts, monkeypatch):
    """P2_E2E=1 P2_E2E_ONLINE_SAMPLE=1 pytest tests/e2e/test_p2_chat.py -k online_sample_browser -s"""
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.setenv("P2_SCREENSHOTS", online_artifacts)
    url, history, _ = services
    if case == "diagnosis":
        question = FIRST
    elif case == "window":
        question = "9 月 7 日 17:00 到 19:45 这段时间，全市负荷有没有异常？与前几天同一时段比较，并看看网侧缺测情况。"
    else:
        question = "上海市总共有多少根充电桩" if case == "B01" else "日充电量最高的五个街道"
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
            assert data["usage"]["calls"] > 0
            assert any(p["actor"] == "main" for p in data["progress"])
            assert history.exists()
            assert data["outputs"] and all(o["status"] == "ok" for o in data["outputs"])
            if case == "diagnosis":
                _, diagnosis = _ask(page, "只用这条曲线做一次异常诊断，哪里值得注意？", online_case=case)
                assert diagnosis["status"] == "answered", diagnosis["answer"]
                assert diagnosis["usage"]["reads"] == 0
            if width < 700:
                page.locator(".mobile-switcher button").nth(1).click()
            expect(page.locator(".output-summary")).to_contain_text("样例")
            _shot(page, f"{case}-{width}-result")
        finally:
            browser.close()


@pytest.mark.parametrize("width,height", [(1440, 940), (390, 844)])
@pytest.mark.parametrize("services", ["normal", "forecast_timeout"], indirect=True)
def test_p2_backend_browser(services, width, height):
    from playwright.sync_api import expect, sync_playwright

    url, history, scenario = services
    name = f"{scenario}-{width}"
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        context = browser.new_context(viewport=dict(width=width, height=height), accept_downloads=True)
        page = context.new_page()
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def switch(tab):
            if width < 700:
                page.locator(".mobile-switcher button").nth(tab).click()

        def check_width():
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors, errors

        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            _shot(page, name + "-welcome")
            check_width()

            req, first = _ask(page, FIRST)
            assert first["outputs"][0]["table"]["row_count"] == 96
            assert "focus_ref" not in req and first["usage"]["calls"] == 0
            expect(page.get_by_test_id("turn-full-answer").last).to_be_visible()
            expect(page.get_by_test_id("inline-compact-table").last).to_be_visible()
            page.locator(".steps-collapsed-pill").last.click()
            expect(page.locator(".model-summary")).to_contain_text("模型请求 0 次")
            expect(page.locator(".step-list")).not_to_contain_text("Agent")
            switch(1)
            expect(page.locator(".output-summary")).to_contain_text("样例")
            _shot(page, name + "-curve")
            check_width()
            switch(0)

            req, second = _ask(page, SECOND)
            assert "focus_ref" not in req
            daily, risk = second["outputs"]
            assert daily["facts"]["change_pct"] == -4.04
            expect(page.get_by_test_id("inline-output-tabs").last).to_be_visible()
            if scenario == "forecast_timeout":
                assert second["status"] == "partial" and second["unmet"]
                expect(page.locator(".turn-status").last).to_contain_text("部分完成")
            else:
                assert second["status"] == "answered"
            switch(1)
            tabs = page.locator(".output-summary .choices button")
            tabs.first.click()
            expect(page.locator(".conclusion-text")).to_contain_text("4.04%")
            tabs.last.click()
            if scenario == "forecast_timeout":
                assert risk["status"] in ("timeout","unavailable")
                expect(page.get_by_role("button", name="基于此结果追问")).to_have_count(0)
                expect(page.locator(".jump-btn")).to_be_disabled()
            else:
                assert risk["link"]["page"] == "forecast" and risk["link"]["slot"] == 80
                expect(page.locator(".jump-btn")).to_be_enabled()
            tabs.first.click()
            page.get_by_role("tab", name="SQL 与口径").click()
            expect(page.locator(".evidence-embedded .sql-code").first).to_be_visible()
            page.evaluate("""() => Object.defineProperty(navigator,'clipboard',{configurable:true,
                value:{writeText:async s => { window.copiedSQL = s; }}})""")
            page.locator(".evidence-embedded button.copy").click()
            page.wait_for_function("window.copiedSQL && /select/i.test(window.copiedSQL)")
            with page.expect_response("**/chat/turns/" + second["turn_id"]):
                page.locator(".evidence-actions .fav-btn").click()
            expect(page.locator(".evidence-actions .fav-btn")).to_have_attribute("aria-pressed", "true")
            _shot(page, name + "-evidence")
            check_width()

            # An explicit reference survives changing tabs. Cancelling it does not send a request.
            page.get_by_role("button", name="基于此结果追问").click()
            expect(page.locator(".context-note")).to_contain_text(daily["title"])
            page.get_by_role("button", name="取消引用").click()
            expect(page.locator(".context-note")).to_have_count(0)
            switch(1)
            page.get_by_role("button", name="基于此结果追问").click()
            req, third = _ask(page, THIRD)
            assert req["focus_ref"] == {"turn_id":second["turn_id"],"result_id":daily["result_id"]}
            assert third["outputs"][0]["facts"]["change_pct"] == 1.56
            switch(1)
            expect(page.locator(".result-workbench")).to_contain_text("1.56%")
            _shot(page, name + "-common")
            check_width()
            with sqlite3.connect(history) as db:
                assert db.execute("SELECT COUNT(*) FROM chat_turns WHERE session_id=?", (req["session_id"],)).fetchone()[0] == 3
                assert db.execute("SELECT favorite FROM chat_turns WHERE turn_id=?", (second["turn_id"],)).fetchone()[0] == 1
            # The fixed cohort inherits the latest realtime anchor. A fully
            # historical comparison (without a live anchor) remains in history.
            assert third["outputs"][0]["facts"]["data_freshness"]["channel"] == "realtime"
            assert third["outputs"][0]["link"]["page"] == "realtime"
            page.locator(".jump-btn").click()
            page.wait_for_url("**/realtime**")
            route = parse_qs(urlparse(page.url).query)
            assert "79" in route.get("slot", []) and "长海路街道" in route.get("street", [])
            page.locator(".chat-link").click()
            page.wait_for_url("**/chat")
            saved = page.evaluate("JSON.parse(localStorage.getItem('evcharging.ui.a1'))")
            assert saved["focusStreet"] == "长海路街道" and saved["slot"] == 79
            with page.expect_request("**/api/v1/realtime/overview?*") as restored:
                page.get_by_label("返回大屏", exact=True).click()
            page.wait_for_url("**/realtime")
            assert saved["slot"] == page.evaluate("JSON.parse(localStorage.getItem('evcharging.ui.a1')).slot")
            restored_query = parse_qs(urlparse(restored.value.url).query)
            assert restored_query["scope"] == ["street"] and restored_query["id"] == ["长海路街道"]
            assert restored_query["slot"] == ["79"] and restored_query["date"] == ["2026-09-07"]
            page.goto(url)
            expect(page.locator(".timeline-turn")).to_have_count(3, timeout=30000)
            switch(0)
            req, count = _ask(page, "上海市总共有多少根充电桩")
            assert "focus_ref" not in req and not req.get("context")
            assert count["outputs"][0]["table"]["rows"] == [{"pile_count":250}]
            if scenario == "normal":
                for _ in range(7):
                    _, greeting = _ask(page, "你好")
                    assert greeting["status"] == "answered"
                _, ranking = _ask(page, "日充电量最高的五个街道")
                page.reload()
                expect(page.locator(".timeline-turn")).to_have_count(12,timeout=30000)
                req, previous = _ask(page, "它们昨天呢")
                assert "focus_ref" not in req
                order = lambda result: [r["street"] for r in result["outputs"][0]["table"]["rows"]]
                assert order(ranking) == order(previous) and len(order(previous)) == 5
                page.reload()
                expect(page.locator(".timeline-turn")).to_have_count(13,timeout=30000)
                expect(page.locator(".timeline-turn .fav-btn.saved").first).to_have_attribute("aria-pressed", "true")
            check_width()

            page.get_by_label("新对话", exact=True).click()
            _, paused = _ask(page, "杨浦区")
            assert paused["status"] == "clarify"
            page.reload()
            expect(page.get_by_label("澄清确认")).to_be_visible(timeout=30000)
            page.get_by_label("补充说明").fill("充电桩数")
            with page.expect_response("**/api/v1/chat/turn") as response:
                page.locator(".pause-submit").click()
            assert response.value.request.post_data_json["resume"] == {"turn_id":paused["turn_id"],"text":"充电桩数"}
            assert "client_turn_id" not in response.value.request.post_data_json
            resumed = json.loads(response.value.body().decode().splitlines()[-1])["data"]
            assert resumed["turn_id"] == paused["turn_id"] and resumed["status"] == "answered"
            expect(page.get_by_label("输入问题")).to_be_enabled()
            check_width()

            # Both browser tabs hold the same pending clarification.
            page.get_by_label("新对话", exact=True).click()
            _, paused = _ask(page, "杨浦区")
            other = context.new_page()
            other.on("pageerror",lambda error:errors.append(str(error)))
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
                expect(other.locator(".pause-panel")).to_have_count(0)
                check_width()
            except Exception:
                print("Second tab:",other.locator("body").inner_text()[-800:])
                _shot(other, name + "-second-tab")
                raise
            finally:
                other.close()
        except Exception:
            _shot(page, name + "-failure")
            print("Page errors", errors, "URL",page.url,"Visible text",page.locator("body").inner_text()[-950:])
            raise
        finally:
            browser.close()


@pytest.mark.parametrize("services", ["normal"], indirect=True)
@pytest.mark.parametrize("width,height", [(1440,940),(390,844)])
def test_p2_interrupt_and_archive(services,width,height):
    """Delay a real terminal event on the client side, then browse a prior-format SQLite record."""
    from playwright.sync_api import expect, sync_playwright

    url, history, _ = services
    with sync_playwright() as pw:
        channel = os.getenv("P2_BROWSER_CHANNEL", "msedge" if os.name == "nt" else None)
        browser = pw.chromium.launch(channel=channel, headless=True)
        page = browser.new_page(viewport=dict(width=width,height=height))
        page.set_default_timeout(10000)
        try:
            page.goto(url)
            expect(page.get_by_label("输入问题")).to_be_visible(timeout=30000)
            # No synthetic answer or fabricated read. Only the final line is held back.
            page.evaluate(r"""() => {
                const original = window.fetch.bind(window);
                let delay = true;
                window.fetch = async (url,options) => {
                  const response = await original(url,options);
                  if (!delay || !String(url).endsWith('/chat/turn')) return response;
                  delay = false;
                  const rows = (await response.text()).trim().split('\n');
                  const final = rows.pop();
                  const body = new ReadableStream({
                    start(controller) {
                      const encode = s => new TextEncoder().encode(s+'\n');
                      controller.enqueue(encode(rows.join('\n')));
                      window.releaseFinal = () => {
                        try { controller.enqueue(encode(final)); controller.close(); } catch {}
                      };
                    }
                  });
                  return new Response(body,{headers:response.headers});
                };
            }""")
            page.get_by_label("输入问题").fill(FIRST)
            page.get_by_label("发送问题").click()
            expect(page.get_by_test_id("verified-answer")).to_contain_text("96")
            page.get_by_role("button", name="停止生成").click()
            expect(page.locator(".turn-status")).to_contain_text("部分完成")
            expect(page.get_by_test_id("turn-full-answer")).to_contain_text("96")
            page.get_by_label("新对话", exact=True).click()
            _, result = _ask(page,"上海市总共有多少根充电桩")
            page.evaluate("window.releaseFinal()")
            expect(page.locator(".timeline-turn")).to_have_count(1)
            expect(page.locator(".timeline-turn")).to_contain_text("250")
            with sqlite3.connect(history) as db:
                old = dict(result["outputs"][0])
                old["output_id"] = old.pop("result_id")
                legacy = json.dumps(dict(answer=result["answer"], outputs=[old]), ensure_ascii=False)
                stamp = "2026-01-01T00:00:00"
                db.execute("INSERT INTO chat_sessions (session_id,title,created_at,updated_at) VALUES (?,?,?,?)",
                           ("archive","旧版会话",stamp,stamp))
                db.execute("""INSERT INTO chat_turns
                  (turn_id,session_id,turn_index,question,date,status,result_json,favorite,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?)""",
                  ("old-turn","archive",1,"查全市充电桩数量","2026-09-07","answered",legacy,1,stamp,stamp))
            page.reload()
            page.get_by_test_id("session-switcher").click()
            page.locator(".session-pick").filter(has_text="旧版会话").click()
            expect(page.locator(".context-note")).to_contain_text("历史会话仅供查看")
            expect(page.get_by_label("输入问题")).to_have_count(0)
            expect(page.locator(".timeline-turn")).to_contain_text("250")
            expect(page.locator(".timeline-turn .fav-btn")).to_be_disabled()
            expect(page.locator(".reference")).to_have_count(0)
            _shot(page, f"archive-{width}")
            page.get_by_role("button", name="复制问题并新建会话").click()
            expect(page.get_by_label("输入问题")).to_have_value("查全市充电桩数量")
            expect(page.locator(".timeline-turn")).to_have_count(0)
        finally:
            browser.close()
