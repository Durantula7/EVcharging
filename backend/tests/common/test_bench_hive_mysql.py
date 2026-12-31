"""Benchmark harness bookkeeping: warm-ups must never enter median/P95 samples."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
_SPEC = importlib.util.spec_from_file_location("bench_hive_mysql", ROOT / "scripts" / "bench_hive_mysql.py")
bench = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bench
assert _SPEC.loader is not None
_SPEC.loader.exec_module(bench)


class _FakePool:
    def __init__(self, *args, **kwargs):
        pass

    def close(self):
        pass


def test_warmup_samples_are_recorded_but_excluded_from_statistics(monkeypatch):
    calls = {"mysql": 0, "hive": 0}

    def reader(engine):
        def run(*args, **kwargs):
            calls[engine] += 1
            elapsed = 9999.0 if calls[engine] == 1 else float(10 * (calls[engine] - 1))
            return [{"value": 1}], elapsed, elapsed + 1.0
        return run

    monkeypatch.setattr(bench, "get_agent_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(bench, "HiveSessionPool", _FakePool)
    monkeypatch.setattr(bench, "read_mysql", reader("mysql"))
    monkeypatch.setattr(bench, "read_hive_bench", reader("hive"))
    report = bench.run_suite(start="2026-09-01", end="2026-09-07", warmups=1, runs=2,
                             timeout_s=5, query_ids={"grid_curve"})
    query = report["queries"][0]
    assert query["matched"] is True
    for engine in ("mysql", "hive"):
        assert query["warmup_ms"][engine] == [9999.0]
        assert query["engines"][engine]["samples_ms"] == [10.0, 20.0]
        assert query["engines"][engine]["median_ms"] == 15.0
        assert query["engines"][engine]["p95_ms"] == 20.0
        assert query["engines"][engine]["errors"] == []
    assert calls == {"mysql": 3, "hive": 3}
