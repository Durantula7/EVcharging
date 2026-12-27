"""Unit tests for BE-M1: 6-gate sqlglot AST guard, catalog, AgentSettings, LLM probe, AgentPorts & probe CLI."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pymysql

from pymysql.cursors import DictCursor

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.guard import WHITELIST_TABLES, validate_sql_ast  # noqa: E402
from app.agents.hive.mysql_ro import (  # noqa: E402
    AgentPorts,
    DataSourceTimeoutError,
    DataSourceUnavailableError,
    _bind_sql_params,
)
from app.agents.hive.probe import main as probe_main  # noqa: E402
from app.agents.hive.probe import run_probe  # noqa: E402
from app.agents.llm import (  # noqa: E402
    FALLBACK_NOTICE,
    LLMClient,
    generate_json,
    probe_json_mode,
    reset_llm_capability_cache,
)
from app.agents.semantic.catalog import TABLE_CATALOG, TABLE_COLUMNS  # noqa: E402
from app.agents.settings import AgentSettings, get_agent_settings  # noqa: E402
from app.schemas.chat import (  # noqa: E402
    ChartHighlight,
    ChartSpec,
    ChatTurnData,
    ChatTurnRequest,
    ClarifyOption,
    ClarifyPayload,
    ResultTable,
    SemanticMetric,
    SemanticSummary,
    StageStep,
    TableColumn,
    VerifyCheck,
)


class CatalogTests(unittest.TestCase):
    def test_exact_18_tables_and_rt_rule_config_updated_at(self) -> None:
        self.assertEqual(len(WHITELIST_TABLES), 18)
        self.assertEqual(len(TABLE_CATALOG), 18)
        self.assertEqual(set(TABLE_COLUMNS.keys()), set(WHITELIST_TABLES))
        self.assertIn("updated_at", TABLE_COLUMNS["rt_rule_config"])
        self.assertIn("charge_load", TABLE_COLUMNS["ads_forecast"])
        self.assertIn("placeholder", TABLE_COLUMNS["ads_forecast_series"])
        self.assertIn("baseline_wape", TABLE_COLUMNS["ads_forecast_metrics"])


class SixGateAstGuardTests(unittest.TestCase):
    def test_check1_single_statement_and_no_comments(self) -> None:
        self.assertFalse(validate_sql_ast("").allowed)
        self.assertFalse(validate_sql_ast("   ").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id FROM dim_grid; SELECT date FROM ads_kpi").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id FROM dim_grid;;").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id FROM dim_grid -- comment").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id /* c */ FROM dim_grid").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id /**/ FROM dim_grid").allowed)
        self.assertFalse(validate_sql_ast("SELECT grid_id FROM dim_grid # hash comment").allowed)

        # Single trailing semicolon and '#' inside string literal are valid
        res = validate_sql_ast("SELECT grid_id FROM dim_grid WHERE district = '#safe';")
        self.assertTrue(res.allowed, res.reason)

    def test_check2_select_only_root_and_subqueries(self) -> None:
        for bad in (
            "INSERT INTO ads_kpi (date) VALUES ('2026-09-07')",
            "UPDATE rt_rule_config SET threshold = 0.1",
            "DELETE FROM rt_alert",
            "DROP TABLE dim_grid",
            "CREATE TABLE evil (id INT)",
            "ALTER TABLE dim_grid ADD COLUMN x INT",
            "TRUNCATE TABLE ads_kpi",
            "SELECT grid_id FROM dim_grid UNION SELECT grid_id FROM ads_grid_heatmap",
            "WITH u AS (SELECT grid_id FROM dim_grid UNION SELECT grid_id FROM ads_grid_heatmap) SELECT grid_id FROM u",
        ):
            res = validate_sql_ast(bad)
            self.assertFalse(res.allowed, f"Should reject: {bad}")

    def test_check3_18_table_whitelist_and_ctes(self) -> None:
        for bad in (
            "SELECT user FROM mysql.user",
            "SELECT table_name FROM information_schema.tables",
            "SELECT * FROM performance_schema.threads",
            "SELECT * FROM sys.version",
            "SELECT id FROM unknown_table",
            "SELECT 1",
        ):
            res = validate_sql_ast(bad)
            self.assertFalse(res.allowed, f"Should reject: {bad}")

        cte_sql = (
            "WITH cte AS (SELECT grid_id, district FROM cpw_app.dim_grid) "
            "SELECT district, COUNT(*) AS cnt FROM cte GROUP BY district ORDER BY cnt DESC"
        )
        res = validate_sql_ast(cte_sql)
        self.assertTrue(res.allowed, res.reason)
        self.assertIn("LIMIT 500", res.rewritten_sql or "")

        # Tableless CTE and CTE shadowing a whitelisted table must both be rejected
        self.assertFalse(validate_sql_ast("WITH c AS (SELECT 1 AS x) SELECT x FROM c").allowed)
        self.assertFalse(validate_sql_ast("WITH dim_grid AS (SELECT 1 AS x) SELECT x FROM dim_grid").allowed)

    def test_join_using_and_exists_all_and_window_qualify_distinct_on(self) -> None:
        # JOIN ... USING (...) must validate Identifier list cleanly
        res_using_ok = validate_sql_ast(
            "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b USING (grid_id)"
        )
        self.assertTrue(res_using_ok.allowed, res_using_ok.reason)
        self.assertFalse(
            validate_sql_ast(
                "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b USING (secret_col)"
            ).allowed
        )
        self.assertFalse(
            validate_sql_ast(
                "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b USING (district)"
            ).allowed
        )

        # Valid correlated EXISTS passes; bypass vectors inside EXISTS / ALL / ANY fail
        self.assertTrue(
            validate_sql_ast(
                "SELECT g.grid_id FROM dim_grid g "
                "WHERE EXISTS (SELECT 1 FROM dws_panel p WHERE p.grid_id = g.grid_id)"
            ).allowed
        )
        for bad in (
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT secret_col FROM ads_grid_heatmap)",
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT * FROM dim_grid)",
            "SELECT grid_id FROM dim_grid WHERE grid_id = ALL (SELECT secret_col FROM ads_grid_heatmap)",
            "SELECT grid_id FROM dim_grid WHERE grid_id = ANY (SELECT secret_col FROM ads_grid_heatmap)",
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT grid_id FROM dim_grid UNION SELECT grid_id FROM ads_grid_heatmap)",
            "SELECT grid_id, ROW_NUMBER() OVER w AS rn FROM dim_grid WINDOW w AS (ORDER BY secret_col)",
            "SELECT grid_id FROM dim_grid QUALIFY ROW_NUMBER() OVER (ORDER BY grid_id) = 1",
            "SELECT DISTINCT ON (district) grid_id FROM dim_grid",
        ):
            res = validate_sql_ast(bad)
            self.assertFalse(res.allowed, f"Should reject: {bad}")

    def test_check4_column_whitelist_aliases_joins_and_star(self) -> None:
        # Allowed contract cases
        self.assertTrue(validate_sql_ast("SELECT rule_id, updated_at FROM rt_rule_config").allowed)
        self.assertTrue(
            validate_sql_ast("SELECT\n  COUNT(*)\nFROM rt_alert\nWHERE created_at IS NOT NULL").allowed
        )
        # SELECT * / t.* forbidden
        self.assertFalse(validate_sql_ast("SELECT * FROM dim_grid").allowed)
        self.assertFalse(validate_sql_ast("SELECT g.* FROM dim_grid g").allowed)
        # Unknown column rejected
        self.assertFalse(validate_sql_ast("SELECT secret_col FROM dim_grid").allowed)
        # Multi-table JOIN: qualified column must belong to that table's alias
        self.assertFalse(
            validate_sql_ast(
                "SELECT a.pile_id FROM dim_grid a JOIN ads_grid_heatmap b ON a.grid_id = b.grid_id"
            ).allowed
        )
        # Multi-table JOIN: valid qualified & unqualified columns + GROUP BY / HAVING / ORDER BY alias
        join_sql = (
            "SELECT a.district, SUM(b.energy_kwh) AS total_kwh "
            "FROM dim_grid a "
            "JOIN ads_grid_heatmap b ON a.grid_id = b.grid_id "
            "WHERE b.date = :p1 "
            "GROUP BY a.district "
            "HAVING total_kwh > :p2 "
            "ORDER BY total_kwh DESC"
        )
        res = validate_sql_ast(join_sql)
        self.assertTrue(res.allowed, res.reason)
        self.assertIn(":p1", res.rewritten_sql or "")
        self.assertIn(":p2", res.rewritten_sql or "")

    def test_check5_forbidden_functions_vars_into_locks_and_joins(self) -> None:
        for bad in (
            "SELECT SLEEP(5) FROM dim_grid",
            "SELECT BENCHMARK(1000, 1) FROM dim_grid",
            "SELECT LOAD_FILE('/etc/passwd') FROM dim_grid",
            "SELECT GET_LOCK('a', 1) FROM dim_grid",
            "SELECT RELEASE_LOCK('a') FROM dim_grid",
            "SELECT SYSDATE() FROM dim_grid",
            "SELECT USER() FROM dim_grid",
            "SELECT CURRENT_USER() FROM dim_grid",
            "SELECT DATABASE() FROM dim_grid",
            "SELECT SCHEMA() FROM dim_grid",
            "SELECT VERSION() FROM dim_grid",
            "SELECT UUID_SHORT() FROM dim_grid",
            "SELECT @x := 1 FROM dim_grid",
            "SELECT @@version FROM dim_grid",
            "SELECT grid_id INTO @x FROM dim_grid",
            "SELECT grid_id FROM dim_grid INTO OUTFILE '/tmp/evil.csv'",
            "SELECT grid_id FROM dim_grid FOR UPDATE",
            "SELECT grid_id FROM dim_grid LOCK IN SHARE MODE",
            "SELECT a.grid_id FROM dim_grid a, ads_grid_heatmap b",
            "SELECT a.grid_id FROM dim_grid a CROSS JOIN ads_grid_heatmap b",
            "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b",
        ):
            res = validate_sql_ast(bad)
            self.assertFalse(res.allowed, f"Should reject: {bad}")

    def test_check6_limit_injection_and_clamping(self) -> None:
        # Non-aggregate gets LIMIT 500
        res1 = validate_sql_ast("SELECT grid_id, district FROM dim_grid")
        self.assertTrue(res1.allowed)
        self.assertIn("LIMIT 500", res1.rewritten_sql or "")

        # GROUP BY gets LIMIT 500
        res2 = validate_sql_ast("SELECT district, COUNT(*) AS c FROM dim_grid GROUP BY district")
        self.assertTrue(res2.allowed)
        self.assertIn("LIMIT 500", res2.rewritten_sql or "")

        # Oversized LIMIT clamped down to 500
        res3 = validate_sql_ast("SELECT grid_id FROM dim_grid LIMIT 9999")
        self.assertTrue(res3.allowed)
        self.assertIn("LIMIT 500", res3.rewritten_sql or "")
        self.assertNotIn("9999", res3.rewritten_sql or "")

        # Small LIMIT preserved
        res4 = validate_sql_ast("SELECT grid_id FROM dim_grid LIMIT 10")
        self.assertTrue(res4.allowed)
        self.assertIn("LIMIT 10", res4.rewritten_sql or "")

        # Scalar aggregate without GROUP BY does not require LIMIT
        res5 = validate_sql_ast("SELECT COUNT(*) AS cnt FROM dim_pile_info")
        self.assertTrue(res5.allowed)
        self.assertNotIn("LIMIT", res5.rewritten_sql or "")

        # Non-positive LIMIT rejected
        self.assertFalse(validate_sql_ast("SELECT grid_id FROM dim_grid LIMIT 0").allowed)


class AgentSettingsTests(unittest.TestCase):
    def tearDown(self) -> None:
        get_agent_settings.cache_clear()

    def test_deepseek_alias_resolution_ignores_change_me(self) -> None:
        cfg = AgentSettings(
            _env_file=None,
            llm_enabled=True,
            llm_api_key="CHANGE_ME",
            llm_base_url="https://api.openai.com/v1",
            llm_model="",
            deepseek_api_key="sk-ds-test",
            deepseek_base_url="https://api.deepseek.com/v1",
            deepseek_model="deepseek-chat",
        )
        self.assertEqual(cfg.llm_api_key, "sk-ds-test")
        self.assertEqual(cfg.llm_base_url, "https://api.deepseek.com/v1")
        self.assertEqual(cfg.llm_model, "deepseek-chat")
        self.assertEqual(cfg.chat_turn_timeout_sec, 60)
        self.assertEqual(cfg.chat_max_concurrency, 4)
        self.assertEqual(cfg.chat_default_mode, "strict")
        self.assertEqual(cfg.nl2sql_max_rows, 500)
        self.assertAlmostEqual(cfg.forecast_overload_ratio, 0.9)
        self.assertAlmostEqual(cfg.forecast_queue_ratio, 0.8)

    def test_explicit_llm_fields_win_over_deepseek_fallback(self) -> None:
        cfg = AgentSettings(
            _env_file=None,
            llm_enabled=True,
            llm_api_key="sk-primary",
            llm_base_url="https://custom.llm.local/v1",
            llm_model="custom-model",
            deepseek_api_key="sk-ds",
            deepseek_base_url="https://api.deepseek.com/v1",
            deepseek_model="deepseek-chat",
        )
        self.assertEqual(cfg.llm_api_key, "sk-primary")
        self.assertEqual(cfg.llm_base_url, "https://custom.llm.local/v1")
        self.assertEqual(cfg.llm_model, "custom-model")


class LLMProbeAndJsonTests(unittest.TestCase):
    def tearDown(self) -> None:
        reset_llm_capability_cache()

    def test_disabled_or_placeholder_key_graceful_fallback(self) -> None:
        self.assertEqual(FALLBACK_NOTICE, "未使用模型，按规则生成")

        async def run() -> None:
            cap_disabled = await probe_json_mode(LLMClient(enabled=False, api_key="sk-123"))
            self.assertTrue(cap_disabled.probed)
            self.assertFalse(cap_disabled.available)
            self.assertFalse(cap_disabled.json_mode_supported)

            cap_placeholder = await probe_json_mode(LLMClient(enabled=True, api_key="CHANGE_ME"))
            self.assertTrue(cap_placeholder.probed)
            self.assertFalse(cap_placeholder.json_mode_supported)

            out = await generate_json("sys", "usr", client=LLMClient(enabled=False))
            self.assertIsNone(out)

        asyncio.run(run())

    def test_probe_json_mode_caches_success_and_handles_network_failure(self) -> None:
        async def run() -> None:
            # 1. Success path with cached probe
            mock_oai = MagicMock()
            mock_oai.chat.completions.create = AsyncMock(
                return_value=SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
                )
            )
            mock_oai.close = AsyncMock()
            client_ok = LLMClient(
                enabled=True,
                base_url="https://api.example.com/v1",
                model="deepseek-flash",
                api_key="sk-valid",
            )
            with patch("app.agents.llm.AsyncOpenAI", return_value=mock_oai):
                cap1 = await probe_json_mode(client_ok)
                cap2 = await probe_json_mode(client_ok)
                self.assertTrue(cap1.json_mode_supported)
                self.assertEqual(cap1, cap2)
                self.assertEqual(mock_oai.chat.completions.create.await_count, 1)
                call_kwargs = mock_oai.chat.completions.create.call_args.kwargs
                self.assertGreaterEqual(call_kwargs["max_tokens"], 512)
                self.assertIn('{"ok": true}', call_kwargs["messages"][1]["content"])

                res = await generate_json("sys", "usr", client=client_ok)
                self.assertEqual(res, {"ok": True})

            # 2. Failure path (network/timeout/unsupported) never raises
            reset_llm_capability_cache()
            mock_fail = MagicMock()
            mock_fail.chat.completions.create = AsyncMock(side_effect=RuntimeError("conn refused"))
            mock_fail.close = AsyncMock()
            client_bad = LLMClient(
                enabled=True,
                base_url="https://api.example.com/v1",
                model="deepseek-flash",
                api_key="sk-bad",
            )
            with patch("app.agents.llm.AsyncOpenAI", return_value=mock_fail):
                cap_fail = await probe_json_mode(client_bad)
                self.assertTrue(cap_fail.probed)
                self.assertFalse(cap_fail.json_mode_supported)
                res_fail = await generate_json("sys", "usr", client=client_bad)
                self.assertIsNone(res_fail)

        asyncio.run(run())


class AgentPortsAndProbeTests(unittest.TestCase):
    def test_param_binding_mapping_and_sequence(self) -> None:
        sql = "SELECT charge_load_kw FROM dws_panel WHERE date = :p1 AND slot = :p2 AND note != '18:00'"
        bsql, bparams = _bind_sql_params(sql, {"p1": "2026-09-07", "p2": 73})
        self.assertEqual(
            bsql,
            "SELECT charge_load_kw FROM dws_panel WHERE date = %(p1)s AND slot = %(p2)s AND note != '18:00'",
        )
        self.assertEqual(bparams, {"p1": "2026-09-07", "p2": 73})

        bsql2, bparams2 = _bind_sql_params(sql, ["2026-09-07", 73])
        self.assertEqual(
            bsql2,
            "SELECT charge_load_kw FROM dws_panel WHERE date = %s AND slot = %s AND note != '18:00'",
        )
        self.assertEqual(bparams2, ("2026-09-07", 73))

    def test_bind_sql_params_mogrify_percent_literals(self) -> None:
        class DummyConn:
            encoding = "utf8mb4"

            def escape(self, obj, mapping=None):
                if isinstance(obj, str):
                    return "'" + obj.replace("'", "\\'") + "'"
                return str(obj)

        cursor = DictCursor(DummyConn())

        sql_fmt = (
            "SELECT DATE_FORMAT(rt.window_start, '%Y-%m-%d') AS date "
            "FROM rt_grid_15min rt WHERE rt.grid_id = :p1"
        )
        bsql1, bparams1 = _bind_sql_params(sql_fmt, {"p1": "125_120"})
        mogrified1 = cursor.mogrify(bsql1, bparams1)
        self.assertIn("'%Y-%m-%d'", mogrified1)
        self.assertIn("'125_120'", mogrified1)

        sql_like = "SELECT grid_id FROM dim_grid WHERE street LIKE '%长海%' AND district = :p1"
        bsql2, bparams2 = _bind_sql_params(sql_like, ["杨浦区"])
        mogrified2 = cursor.mogrify(bsql2, bparams2)
        self.assertIn("'%长海%'", mogrified2)
        self.assertIn("'杨浦区'", mogrified2)

        sql_no_params = "SELECT DATE_FORMAT(rt.window_start, '%Y-%m-%d') AS date FROM rt_grid_15min rt"
        bsql3, bparams3 = _bind_sql_params(sql_no_params, ())
        self.assertEqual(bparams3, ())
        self.assertEqual(cursor.mogrify(bsql3, None), sql_no_params)

    def test_offline_unavailable_and_timeout_errors_never_fabricate_rows(self) -> None:
        cfg = AgentSettings(_env_file=None, mysql_host="127.0.0.1", mysql_port=3306)
        ports = AgentPorts(settings=cfg)

        async def run() -> None:
            with self.assertRaises(DataSourceUnavailableError):
                await ports.select("hive", "SELECT grid_id FROM dim_grid")

            with self.assertRaises(PermissionError):
                await ports.select("mysql", "SELECT * FROM mysql.user")

            with patch(
                "app.agents.hive.mysql_ro.pymysql.connect",
                side_effect=pymysql.err.OperationalError(1045, "Access denied"),
            ):
                with self.assertRaises(DataSourceUnavailableError):
                    await ports.select("mysql", "SELECT grid_id FROM dim_grid")
                with self.assertRaises(DataSourceUnavailableError):
                    await ports.grid_get("125_120")
                with self.assertRaises(DataSourceUnavailableError):
                    await ports.street_scan("杨浦区", "长海路街道", "2026-09-07")
                with self.assertRaises(DataSourceUnavailableError):
                    await ports.realtime_read("overview")
                with self.assertRaises(DataSourceUnavailableError):
                    await ports.forecast_read("heatmap", {"date": "2026-09-07", "slot": 73})

            with patch(
                "app.agents.hive.mysql_ro.pymysql.connect",
                side_effect=pymysql.err.OperationalError(3024, "Query execution was interrupted"),
            ):
                with self.assertRaises(DataSourceTimeoutError):
                    await ports.select("mysql", "SELECT grid_id FROM dim_grid")

            # SQL execution errors (e.g. errno=1055 ONLY_FULL_GROUP_BY, 1054 unknown column) must NOT be misclassified as unavailable
            from app.agents.hive.mysql_ro import SqlExecutionError

            with patch(
                "app.agents.hive.mysql_ro.pymysql.connect",
                side_effect=pymysql.err.OperationalError(
                    1055,
                    "Expression #1 of ORDER BY clause is not in GROUP BY clause",
                ),
            ):
                with self.assertRaises(SqlExecutionError) as ctx_1055:
                    await ports.select("mysql", "SELECT grid_id FROM dim_grid")
                self.assertNotIsInstance(ctx_1055.exception, DataSourceUnavailableError)
                self.assertIn("1055", str(ctx_1055.exception))

            with patch(
                "app.agents.hive.mysql_ro.pymysql.connect",
                side_effect=pymysql.err.ProgrammingError(1054, "Unknown column 'bad' in 'field list'"),
            ):
                with self.assertRaises(SqlExecutionError) as ctx_1054:
                    await ports.select("mysql", "SELECT grid_id FROM dim_grid")
                self.assertNotIsInstance(ctx_1054.exception, DataSourceUnavailableError)
                self.assertIn("1054", str(ctx_1054.exception))

        asyncio.run(run())

    def test_forecast_read_falls_back_to_grid_slot_mean_when_placeholder_0_empty(self) -> None:
        cfg = AgentSettings(_env_file=None)
        ports = AgentPorts(settings=cfg)
        executed_sqls: list[str] = []

        def fake_exec(sql: str, params=(), *, timeout_s: int = 10):
            executed_sqls.append(sql)
            if "FROM ads_forecast" in sql:
                return [], 1.0
            return [
                {
                    "target_slot": 73,
                    "grid_id": "125_120",
                    "district": "杨浦区",
                    "street": "长海路街道",
                    "lng": 121.516325,
                    "lat": 31.324477,
                    "predicted_charge_load_kw": 120.5,
                    "predicted_charging_veh_count": 4.2,
                    "capacity_kw": 240.0,
                    "pile_count": 6,
                }
            ], 2.5

        async def run() -> None:
            with patch.object(ports, "_execute_ro_sync", side_effect=fake_exec):
                res = await ports.forecast_read("heatmap", {"date": "2026-09-07", "slot": 73})
                self.assertEqual(res["mode"], "real")
                self.assertIn("历史同段均值基线", res["source"])
                self.assertEqual(len(res["rows"]), 1)
                self.assertEqual(res["rows"][0]["model_name"], "grid_slot_mean")
                self.assertFalse(res["rows"][0]["placeholder"])
                self.assertTrue(any("ads_forecast" in s for s in executed_sqls))
                self.assertTrue(any("dws_panel" in s and "dim_pile_info" in s for s in executed_sqls))

        asyncio.run(run())

    def test_probe_handles_unreachable_and_writes_clean_json(self) -> None:
        cfg = AgentSettings(_env_file=None, mysql_host="127.0.0.1", mysql_port=3306)
        with patch(
            "app.agents.hive.probe.pymysql.connect",
            side_effect=pymysql.err.OperationalError(1045, "Access denied for user 'cpw_ro'"),
        ):
            report = run_probe(cfg)
            self.assertFalse(report["connected"])
            self.assertEqual(report["status"], "unavailable")
            self.assertEqual(report["error"]["errno"], 1045)

        out_file = BACKEND_DIR.parent / "tmp" / "test_probe_unit.json"
        try:
            with patch(
                "app.agents.hive.probe.pymysql.connect",
                side_effect=pymysql.err.OperationalError(2003, "Can't connect"),
            ):
                rc = probe_main(["--json", str(out_file)])
                self.assertEqual(rc, 0)
                parsed = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(parsed["status"], "unavailable")
                self.assertFalse(parsed["connected"])
        finally:
            if out_file.exists():
                out_file.unlink()


class ChatSchemaExtensionTests(unittest.TestCase):
    def test_backward_compatibility_and_highlight_from_alias(self) -> None:
        req = ChatTurnRequest(session_id="s1", message="test")
        self.assertEqual(req.mode, "strict")
        self.assertIsNone(req.parent_turn_id)
        self.assertIsNone(req.resume)

        hl = ChartHighlight(field="slot", from_=69, to=80, label="故障窗口")
        dumped_hl = hl.model_dump()
        self.assertEqual(dumped_hl["from"], 69)
        self.assertEqual(dumped_hl["to"], 80)

        hl2 = ChartHighlight.model_validate({"field": "slot", "from": 69, "to": 80, "label": "故障窗口"})
        self.assertEqual(hl2.from_, 69)

        data = ChatTurnData(
            session_id="s1",
            turn_id="t1",
            answer="ok",
            status="clarify",
            clarify=ClarifyPayload(
                question="请选择口径",
                reason="负荷歧义",
                slot="metric",
                options=[ClarifyOption(id="daily", label="日均功率", hint="ads_district_supply")],
            ),
            table=ResultTable(
                columns=[TableColumn(key="slot", label="时段", role="time")],
                rows=[{"slot": 73}],
                row_count=1,
            ),
            chart_spec=ChartSpec(mark="line", encoding={"x": "slot", "y": "charge_load_kw"}, highlights=[hl]),
            semantic=SemanticSummary(
                metrics=[SemanticMetric(key="charge_load_kw", label="充电负荷", unit="kW")],
                tables=["dws_panel"],
            ),
            steps=[StageStep(stage="understand", status="ok", elapsed_ms=1.2)],
            checks=[VerifyCheck(name="no_nan", passed=True)],
        )
        dumped = data.model_dump()
        self.assertEqual(dumped["chart_spec"]["highlights"][0]["from"], 69)
        self.assertEqual(dumped["status"], "clarify")


if __name__ == "__main__":
    unittest.main()
