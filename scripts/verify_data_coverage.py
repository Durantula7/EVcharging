"""Verify one configured store with read-only queries and publish only on this host."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

from infra.etl.coverage_manifest import loading, publish, source_snapshot_id  # noqa: E402


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("mysql", "hive", "hbase"))
    parser.add_argument("--state", choices=("loading", "failed"), help="Withdraw coverage for an external load")
    parser.add_argument("--spark-batch", help="Hive batch recorded by setup.ps1 before a successful full ADS sync")
    parser.add_argument("--snapshot-id", help="Explicit upstream snapshot fingerprint (defaults to the local raw data)")
    args = parser.parse_args()
    sid = args.snapshot_id or source_snapshot_id()
    if args.state:
        publish(args.source, args.state, snapshot_id=sid)
    else:
        with loading(args.source, spark_batch=args.spark_batch, snapshot_id=sid):
            pass
