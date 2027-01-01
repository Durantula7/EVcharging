"""Host-side coverage checks. A successful probe attests keys, never measurement values."""
from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.agents.query.access_paths import hbase_required_metadata_columns
from app.config import get_settings
from app.data_sources.coverage import DAYS, DIRECTORY, endpoints, snapshot

def source_snapshot_id(root=None):
    """Fingerprint the host raw-data snapshot shared by every historical loader.

    Uses relative path, byte size and nanosecond mtime for each DIM/ODS file so
    every process derives the same cheap provenance token without hashing 3 GB+
    of CSV content. A changed file list or file metadata changes the token.
    """
    base = Path(root) if root is not None else Path(get_settings().resolved_raw_data_dir)
    if not base.is_dir():
        return None
    rows = []
    for sub in ("dim", "ods"):
        folder = base / sub
        if not folder.is_dir():
            continue
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            try:
                stat = path.stat()
            except OSError:
                continue
            rows.append([path.relative_to(base).as_posix(), stat.st_size, stat.st_mtime_ns])
    if not rows:
        return None
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


# Coverage verification is a host-side batch check, not a user query budget.
HIVE_COVERAGE_TIMEOUT_SEC = 300
# Spark JDBC rewrites of the ADS tables can leave MySQL/InnoDB flushing dirty
# pages while setup re-verifies the full 3.36M-row dws_panel panel. The user
# query budget stays 10s; only this host-side audit gets a generous timeout.
MYSQL_COVERAGE_TIMEOUT_SEC = 120
# Keep the host-side history audit small enough to run alongside the other local services.
HIVE_PROBE_SETTINGS = (
    "SET hive.tez.auto.reducer.parallelism=false",
    "SET hive.exec.reducers.max=1",
    "SET hive.exec.reducers.bytes.per.reducer=1073741824",
    "SET tez.grouping.max-size=1073741824",
)


def sql_tables(fetch, *, source="mysql"):
    """Use the common cpw_app projection. A seven-day total cannot prove a single day."""
    # Per-day cardinalities follow setup.ps1 ($DimRules, $CoverageRules);
    # sql/serving/01_schema_cpw_app.sql defines each daily business key.
    tables = {}
    for name, count in (("dim_grid", 28110), ("dim_pile_info", 56708),
                        ("dim_station_info", 11401), ("dim_grid_pile_profile", 24416)):
        actual, = fetch(f"SELECT COUNT(*) FROM {name}")
        tables[name] = dict.fromkeys(DAYS, True) if actual[0] == count else {}
    for name, key, count in (
            ("ads_kpi", "1", 1), ("ads_district_supply", "district", 16),
            ("ads_street_daily", "CONCAT(district, '|', street)", 226),
            ("ads_grid_heatmap", "grid_id", 28110), ("ads_grid_gap", "grid_id", 28110),
            ("ads_pile_structure", "group_key", 4), ("ads_quality", "metric_key", 16)):
        rows = fetch(f"SELECT `date`, COUNT(*), COUNT(DISTINCT {key}) FROM {name} GROUP BY `date`")
        tables[name] = {str(d): True for d, n, keys in rows if str(d) in DAYS and n == keys == count}
    panel = defaultdict(list)
    if source == "hive":
        # One day per query keeps the Tez job to a single map/reducer and avoids
        # exhausting memory while the rest of the local stack is running.
        for day in DAYS:
            rows = fetch(
                f"SELECT grid_id FROM dws_panel WHERE `date` = '{day}' "
                "GROUP BY grid_id HAVING COUNT(*)=96 AND COUNT(DISTINCT slot)=96 "
                "AND MIN(slot)=1 AND MAX(slot)=96"
            )
            panel[day] = [str(row[0]) for row in rows if row[0]]
    else:
        rows = fetch("SELECT `date`, grid_id FROM dws_panel GROUP BY `date`, grid_id "
                     "HAVING COUNT(*)=96 AND COUNT(DISTINCT slot)=96 AND MIN(slot)=1 AND MAX(slot)=96")
        for day, grid in rows:
            if str(day) in DAYS and grid:
                panel[str(day)].append(str(grid))
    tables["dws_panel"] = panel
    return tables


def hbase_tables(conn, namespace="cpw"):
    names = set(conn.tables())
    tables = {}
    metadata_by_table = hbase_required_metadata_columns()
    expected_entities = {
        "grid_latest": 28110, "city_daily": 1, "city_15min": 1,
        "district_daily": 16, "district_15min": 16,
    }
    for name in ("street_daily", "street_15min", "grid_latest", "grid_15min",
                 "city_15min", "city_daily", "district_15min", "district_daily"):
        table = f"{namespace}:{name}"
        tables[name] = {}
        if table.encode() not in names:
            continue
        timed = name.endswith("_15min")
        flags = [b"d:missing_power", b"d:missing_vehicle", b"d:missing_pile"] if name == "grid_15min" else []
        metadata = [f"d:{column}".encode() for column in metadata_by_table.get(name, ())]
        columns = [b"d:date", *flags, *metadata] + ([b"d:slot"] if timed else [])
        seen = defaultdict(lambda: defaultdict(int))
        for key, cells in conn.table(table).scan(columns=columns, batch_size=1000):
            day = cells.get(b"d:date", b"").decode()
            if day not in DAYS or any(cells.get(flag) not in (b"0", b"1") for flag in flags):
                continue
            if metadata and any(cells.get(column) in (None, b"") for column in metadata):
                continue
            raw_slot = cells.get(b"d:slot", b"")
            slot = int(raw_slot) if timed and raw_slot.isdigit() else (0 if timed else 1)
            if not 1 <= slot <= 96:
                continue
            raw = key.decode()
            if name == "grid_latest":
                if not raw:
                    continue
                entity = raw
            elif name == "city_daily":
                if raw != day:
                    continue
                entity = "__city__"
            elif name == "city_15min":
                if raw != f"{day}|{slot:02d}":
                    continue
                entity = "__city__"
            else:
                suffix = f"|{day}" + (f"|{slot:02d}" if timed else "")
                if not raw.endswith(suffix):
                    continue
                entity = raw.removesuffix(suffix)
                if not entity:
                    continue
            seen[day][entity] |= 1 << (slot - 1)
        mask = (1 << 96) - 1 if timed else 1
        expected = expected_entities.get(name, 226)
        for day, rows in seen.items():
            complete = [key for key, bits in rows.items() if bits == mask]
            if name == "grid_15min":
                tables[name][day] = complete
            elif len(complete) == len(rows) == expected:
                tables[name][day] = True
    return tables


def probe(source):
    s = get_settings()
    if source == "hbase":
        import happybase
        with closing(happybase.Connection(s.hbase_thrift_host, port=s.hbase_thrift_port, timeout=30000)) as conn:
            return hbase_tables(conn, s.hbase_namespace)
    if source == "mysql":
        import pymysql
        client = pymysql.connect(host=s.mysql_host, port=s.mysql_port, database=s.mysql_database,
                                 user=s.mysql_ro_user, password=s.mysql_ro_password,
                                 connect_timeout=5,
                                 read_timeout=MYSQL_COVERAGE_TIMEOUT_SEC + 10, charset="utf8mb4")
    elif source == "hive":
        from app.agents.hive.warehouse import _connect
        from app.agents.settings import get_agent_settings
        cfg = get_agent_settings()
        # Host-side coverage checks aggregate the full history panel once and can exceed a
        # user-query Hive budget during startup; keep the socket/session cap generous.
        timeout = max(int(cfg.hive_query_timeout_sec or 30), HIVE_COVERAGE_TIMEOUT_SEC)
        client = _connect(cfg, timeout)
        client._hive_socket.setTimeout(timeout * 1000)
    else:
        raise ValueError("不支持核验该数据源。")
    with closing(client), closing(client.cursor()) as cur:
        if source == "hive":
            for statement in HIVE_PROBE_SETTINGS:
                cur.execute(statement)

        def fetch(sql):
            if source == "mysql":
                sql = sql.replace(
                    "SELECT ",
                    f"SELECT /*+ MAX_EXECUTION_TIME({MYSQL_COVERAGE_TIMEOUT_SEC * 1000}) */ ",
                    1,
                )
            cur.execute(sql)
            return cur.fetchall()
        return sql_tables(fetch, source=source)


def publish(source, state, *, directory=DIRECTORY, batch=None, tables=None, spark_batch=None, snapshot_id=None):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{source}.json"
    record = dict(version=1, source=source, endpoint=endpoints()[source], batch=batch or uuid4().hex,
                  state=state, checked_at=datetime.now(timezone.utc).isoformat(), tables=tables or {})
    sid = snapshot_id if snapshot_id is not None else source_snapshot_id()
    if sid:
        record["snapshot_id"] = str(sid)
    if source == "mysql" and spark_batch and spark_batch == snapshot(directory).batch("hive", "ads_kpi"):
        record["spark_batch"] = spark_batch
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        if batch and json.loads(path.read_text(encoding="utf-8"))["batch"] != batch:
            raise RuntimeError("覆盖核验期间已开始另一批装载，放弃旧批次。")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return record["batch"]


@contextmanager
def loading(source, directory=DIRECTORY, *, verify=True, spark_batch=None, snapshot_id=None):
    """Invalidate before any writes, then verify the actual persisted scope."""
    sid = snapshot_id if snapshot_id is not None else source_snapshot_id()
    batch = publish(source, "loading", directory=directory, snapshot_id=sid)
    try:
        yield
        if not verify:
            return
        if sid and source_snapshot_id() != sid:
            raise RuntimeError("上游数据在装载期间发生变化，拒绝发布覆盖证明。")
        tables = probe(source)
    except BaseException:
        publish(source, "failed", directory=directory, batch=batch, snapshot_id=sid)
        raise
    publish(source, "verified", directory=directory, batch=batch, tables=tables, spark_batch=spark_batch,
            snapshot_id=sid)
    print(f"[coverage] {source} batch={batch} days={ {k: len(v) for k, v in tables.items()} }", flush=True)
