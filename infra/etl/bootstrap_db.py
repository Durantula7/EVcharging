"""Bootstrap MySQL serving DB (Role B): execute serving schema, seed rt rules, create cpw_ro.

Usage (from repo root, venv):
    .\\.venv\\Scripts\\python.exe infra\\etl\\bootstrap_db.py
Root connection uses MYSQL_ROOT_PASSWORD (env > .env > change_me_dev).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pymysql
from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings  # noqa: E402


def _env_value(key: str, default: str) -> str:
    if os.environ.get(key):
        return os.environ[key]
    values = dotenv_values(REPO_ROOT / ".env")
    return str(values.get(key) or default)


def _split_sql(text: str) -> list[str]:
    statements: list[str] = []
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(buf).strip()
            if stmt:
                statements.append(stmt.rstrip(";"))
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        statements.append(tail.rstrip(";"))
    return statements


def main() -> None:
    settings = get_settings()
    root_password = _env_value("MYSQL_ROOT_PASSWORD", "change_me_dev")
    conn = pymysql.connect(
        host=settings.mysql_host,
        port=int(settings.mysql_port),
        user="root",
        password=root_password,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{settings.mysql_database}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cur.execute(f"USE `{settings.mysql_database}`")

            schema_file = REPO_ROOT / "sql" / "serving" / "01_schema_cpw_app.sql"
            for stmt in _split_sql(schema_file.read_text(encoding="utf-8")):
                cur.execute(stmt)
            print(f"[ok] schema applied: {schema_file.name}")

            seed_file = REPO_ROOT / "sql" / "serving" / "02_seed_rt_rules.sql"
            for stmt in _split_sql(seed_file.read_text(encoding="utf-8")):
                if stmt.upper().startswith("SET "):
                    continue
                cur.execute(stmt)
            print(f"[ok] seed applied: {seed_file.name}")

            ro_user = settings.mysql_ro_user
            ro_pass = settings.mysql_ro_password.replace("'", "''")
            cur.execute(f"CREATE USER IF NOT EXISTS '{ro_user}'@'%' IDENTIFIED BY '{ro_pass}'")
            cur.execute(f"ALTER USER '{ro_user}'@'%' IDENTIFIED BY '{ro_pass}'")
            cur.execute(f"GRANT SELECT ON `{settings.mysql_database}`.* TO '{ro_user}'@'%'")
            cur.execute("FLUSH PRIVILEGES")
            print(f"[ok] readonly account ensured: {ro_user} (SELECT only on {settings.mysql_database})")

            cur.execute("SHOW TABLES")
            tables = [str(r[0]) for r in cur.fetchall()]
            print(f"[ok] tables ({len(tables)}): {', '.join(tables)}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
