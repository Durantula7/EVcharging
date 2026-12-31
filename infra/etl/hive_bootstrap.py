"""Local Hive bootstrap (Role B): execute sql/warehouse/*.sql via PyHive (HiveServer2 NOSASL).

Prereqs:
- docker compose --profile hive up -d hive  (apache/hive:4.1.0, embedded Derby, local FS)
- pip install pyhive thrift
- .env: HIVE_ENABLED=true, HIVE_HOST=127.0.0.1, HIVE_PORT=10010 (or 10000 if free)

Usage (from repo root):
    .\\.venv\\Scripts\\python.exe infra\\etl\\hive_bootstrap.py --files 01_ods.sql
    .\\.venv\\Scripts\\python.exe infra\\etl\\hive_bootstrap.py --files 01_ods.sql,02_ads.sql
    .\\.venv\\Scripts\\python.exe infra\\etl\\hive_bootstrap.py --query "SELECT COUNT(*) FROM cpw_ods.ods_power_15min"
"""

from __future__ import annotations

import argparse
import sys
import time
from contextlib import closing, nullcontext
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.config import get_settings  # noqa: E402
from infra.etl.coverage_manifest import loading  # noqa: E402


def split_sql(text: str) -> list[str]:
    statements: list[str] = []
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip().rstrip(";").strip()
            if stmt:
                statements.append(stmt)
            buf = []
    tail = "\n".join(buf).strip().rstrip(";").strip()
    if tail:
        statements.append(tail)
    return statements


def connect(settings):
    from pyhive import hive  # type: ignore

    return hive.Connection(
        host=settings.hive_host,
        port=int(settings.hive_port),
        username="root",
        database="default",
        auth="NOSASL",
    )


def run_statements(conn, statements: list[str], label: str = "") -> None:
    """Execute statements sequentially. Only query-like statements fetch rows; INSERT/DDL
    complete inside execute() and must not call fetchall() (Tez INSERT results can hang)."""
    for i, stmt in enumerate(statements, 1):
        head = " ".join(stmt.split())[:110]
        t0 = time.time()
        first = stmt.lstrip().split(None, 1)[0].upper() if stmt.strip() else ""
        cur = conn.cursor()
        try:
            cur.execute(stmt)
            rows = None
            if first in ("SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "SET", "USE", "WITH"):
                try:
                    rows = cur.fetchall()
                except Exception:  # noqa: BLE001
                    rows = None
            print(f"[hive {label} {i}/{len(statements)}] ok ({time.time()-t0:.1f}s) {head}", flush=True)
            if rows:
                print(f"    rows={rows[:5]}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[hive {label} {i}/{len(statements)}] FAILED: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
            print(f"    SQL: {head}", flush=True)
            raise
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", default="", help="Comma-separated SQL files under sql/warehouse/")
    ap.add_argument("--query", default="", help="Run a single SQL query and print rows")
    ap.add_argument("--sql-dir", default=str(REPO_ROOT / "sql" / "warehouse"))
    args = ap.parse_args()
    settings = get_settings()
    print(
        f"[hive] connecting {settings.hive_host}:{settings.hive_port} db={settings.hive_database} "
        f"(enabled={settings.hive_enabled})",
        flush=True,
    )
    files = [x.strip() for x in args.files.split(",") if x.strip()]
    writes = files or (args.query and not args.query.lstrip().lower().startswith(("select ", "show ", "describe ")))
    # Intermediate warehouse builds cannot certify the serving projection.
    guard = loading("hive", verify="07_cpw_app_views.sql" in files) if writes else nullcontext()
    with guard, closing(connect(settings)) as conn:
        for name in files:
            path = Path(args.sql_dir) / name
            stmts = split_sql(path.read_text(encoding="utf-8"))
            run_statements(conn, stmts, name)
        if args.query:
            run_statements(conn, [args.query.strip().rstrip(";")], "query")


if __name__ == "__main__":
    main()
