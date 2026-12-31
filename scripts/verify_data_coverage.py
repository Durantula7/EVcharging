"""Verify one configured store with read-only queries and publish only on this host."""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

from infra.etl.coverage_manifest import loading, publish  # noqa: E402


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("mysql", "hive", "hbase"))
    parser.add_argument("--state", choices=("loading", "failed"), help="Withdraw coverage for an external load")
    parser.add_argument("--spark-batch", help="Hive batch recorded by setup.ps1 before a successful full ADS sync")
    args = parser.parse_args()
    if args.state:
        publish(args.source, args.state)
    else:
        with loading(args.source, spark_batch=args.spark_batch):
            pass
