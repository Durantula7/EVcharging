"""Replay-paced demo assets: compressed SQL pair, reset helper, generator CLI guards."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GEN = REPO_ROOT / "realtime" / "gen_10s_stream.py"


def _load_reset_module():
    path = REPO_ROOT / "infra" / "realtime" / "reset_realtime.py"
    spec = importlib.util.spec_from_file_location("reset_realtime_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _non_comment_sql(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line.rstrip() for line in lines if not line.lstrip().startswith("--"))


class RealtimeReplayAssetsTest(unittest.TestCase):
    def test_compressed_sql_differs_from_realtime_only_in_cumulate_step(self) -> None:
        real = _non_comment_sql(REPO_ROOT / "infra" / "flink" / "window.sql")
        comp = _non_comment_sql(REPO_ROOT / "infra" / "flink" / "window-compressed.sql")
        self.assertEqual(real.count("CUMULATE("), 2)
        self.assertEqual(comp.count("CUMULATE("), 2)
        # Flink's SECOND interval literal only allows 2 digits, so the compressed SQL uses
        # INTERVAL '5' MINUTE (300s) for the CUMULATE step.
        normalized = "\n".join(
            line.replace("INTERVAL '5' MINUTE, INTERVAL '15' MINUTE", "INTERVAL '30' SECOND, INTERVAL '15' MINUTE")
            if "CUMULATE(" in line
            else line
            for line in comp.splitlines()
        )
        self.assertEqual(real, normalized)
        # TUMBLE (final windows) and watermark stay 15-minute / 30-second in both variants.
        for sql in (real, comp):
            self.assertEqual(sql.count("TABLE(TUMBLE("), 2)
            self.assertIn("TABLE(TUMBLE(TABLE cpw_power_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))", sql)
            self.assertIn("TABLE(TUMBLE(TABLE cpw_vehicle_events, DESCRIPTOR(rowtime), INTERVAL '15' MINUTE))", sql)
            self.assertEqual(sql.count("WATERMARK FOR rowtime AS rowtime - INTERVAL '30' SECOND"), 2)
            # Watermark correctness: never exclude a partition via source idle-timeout.
            self.assertNotIn("table.exec.source.idle-timeout", sql)
            # Charging ratio is part of the §6.2 aggregation schema (vehicle rows; power rows NULL).
            self.assertEqual(sql.count("charge_ratio  DOUBLE"), 2)
            self.assertEqual(sql.count("AS charge_ratio"), 4)
            # No double-counting of idle-timeout retries or incomplete tick batches is masked here.

    def test_compose_mounts_both_window_sql_files(self) -> None:
        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("/opt/flink/sql/window.sql:ro", compose)
        self.assertIn("/opt/flink/sql/window-compressed.sql:ro", compose)
        self.assertIn("KAFKA_LOG_RETENTION_HOURS: 168", compose)

    def test_kafka_fast_topic_layout_matches_init_script(self) -> None:
        path = REPO_ROOT / "infra" / "realtime" / "kafka_topics_ok.py"
        spec = importlib.util.spec_from_file_location("kafka_topics_ok_test", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.TOPIC_LAYOUT, {
            "cpw-vehicle": 6, "cpw-power": 6, "cpw-window-agg": 6, "cpw-alert": 3,
            "cpw-pile": 1, "cpw-window-partial": 1, "cpw-heartbeat": 1,
        })
        init_sh = (REPO_ROOT / "infra" / "realtime" / "init_kafka_topics.sh").read_text(encoding="utf-8")
        for topic, parts in module.TOPIC_LAYOUT.items():
            self.assertIn(f"{topic}:{parts}", init_sh)

    def test_start_ps1_defaults_to_full_realtime_1x_and_reset_switches(self) -> None:
        text = (REPO_ROOT / "start.ps1").read_text(encoding="utf-8-sig")
        self.assertIn('[string]$RealtimeSlots = "1-96"', text)
        # Plan A: full realtime stack is ON by default; contract 1x real tick is the default mode.
        self.assertIn("[switch]$WithRealtime", text)
        self.assertIn("[switch]$NoRealtime", text)
        self.assertIn("[double]$RealtimeSlotSeconds = 0", text)
        self.assertIn('[string]$Page = "realtime"', text)
        self.assertIn("$useRealtime = -not $NoRealtime", text)
        self.assertIn("if ($SkipDocker -and -not $explicitWithRealtime)", text)
        self.assertIn('$wantBackendSource = ($useRealtime -and $Page -eq "realtime")', text)
        self.assertIn('-not $SkipDocker -and $Page -in @("chat", "history", "realtime") -and $mysqlConn -eq $true', text)
        self.assertIn("import_bundle.py", text)
        self.assertIn("[switch]$ResumeReplay", text)
        self.assertIn("[switch]$ResetRealtimeRules", text)
        self.assertNotIn("KeepRealtimeRules", text)
        self.assertIn("/opt/flink/sql/window-compressed.sql", text)
        self.assertIn("/opt/flink/sql/window.sql", text)
        self.assertIn("reset_realtime.py", text)
        self.assertIn("kafka_topics_ok.py", text)
        self.assertIn("--reset-rules", text)
        self.assertIn("--stop-file", text)
        # Backend/frontend are started and the browser is opened before the blocking Flink reset/submit step.
        self.assertLess(text.index("Start-Process $frontendUrl"), text.index("Submit-FlinkWindowSql $flinkWindowSql"))
        self.assertLess(text.index("if ($useRealtime) {"), text.index("if ($useRealtime -and $realtimeReady) {"))
        # Native stderr warnings from Docker/Java must not abort start.ps1 under PS 5.1 Stop mode.
        self.assertIn("function Invoke-NativeText", text)
        self.assertIn("function Invoke-NativeToFile", text)
        self.assertNotIn("docker compose exec -T jobmanager /opt/flink/bin/sql-client.sh", text)

    def test_generator_cli_exposes_compressed_flags_and_validates_compact_ticks(self) -> None:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        help_res = subprocess.run(
            [sys.executable, "-B", str(GEN), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30,
        )
        self.assertEqual(help_res.returncode, 0, help_res.stderr)
        self.assertIn("--slot-seconds", help_res.stdout)
        self.assertIn("--compact-ticks", help_res.stdout)

        bad = subprocess.run(
            [sys.executable, "-B", str(GEN), "--dry-run", "--slot-seconds", "10", "--compact-ticks", "7"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("--compact-ticks", bad.stderr + bad.stdout)

    def test_reset_helper_clears_run_tables_and_preserves_rules_by_default(self) -> None:
        mod = _load_reset_module()
        self.assertEqual(
            set(mod.RESET_TABLES),
            {"rt_grid_15min", "rt_grid_15min_partial", "rt_pile_15min", "rt_alert", "rt_stream_state"},
        )
        self.assertEqual({r[0] for r in mod.RULE_DEFAULTS}, {"R-OVERLOAD", "R-CITY-PEAK", "R-MISSING", "R-UTIL-LOW"})

        class FakeRepo:
            def __init__(self) -> None:
                self.counts = {t: 3 for t in mod.RESET_TABLES}
                self.executed: list[str] = []

            def fetch_one(self, sql, params=()):
                if sql.startswith("SELECT COUNT(*)"):
                    return {"n": self.counts[sql.split(" FROM ")[1].strip()]}
                return None

            def fetch_all(self, sql, params=()):
                return [{"rule_id": r[0], "threshold": r[1], "enabled": r[4]} for r in mod.RULE_DEFAULTS]

            def execute(self, sql, params=()):
                self.executed.append(sql)
                if sql.startswith("DELETE FROM "):
                    self.counts[sql.split("DELETE FROM ")[1].strip()] = 0
                return 1

        repo = FakeRepo()
        summary = mod.reset_realtime_state(repo)
        self.assertTrue(all(v == 0 for v in summary["remaining"].values()))
        self.assertTrue(all(v == 3 for v in summary["deleted"].values()))
        self.assertFalse(summary["reset_rules"])
        # p1 thresholds are dashboard configuration and must survive replay resets by default.
        self.assertFalse(any(s.startswith("INSERT INTO rt_rule_config") for s in repo.executed))

        repo2 = FakeRepo()
        mod.reset_realtime_state(repo2, reset_rules=True)
        self.assertTrue(all(v == 0 for v in repo2.counts.values()))
        upserts = [s for s in repo2.executed if s.startswith("INSERT INTO rt_rule_config")]
        self.assertEqual(len(upserts), 4)
        self.assertIn("ON DUPLICATE KEY UPDATE threshold=VALUES(threshold)", upserts[0])


if __name__ == "__main__":
    unittest.main()
