"""Host-side coverage checks. A successful probe attests keys, never measurement values."""
from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from app.config import get_settings
from app.data_sources.coverage import DAYS, DIRECTORY, endpoints, snapshot

# Coverage verification is a host-side batch check, not a user query budget.
HIVE_COVERAGE_TIMEOUT_SEC = 300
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
    for name in ("street_daily", "street_15min", "grid_latest", "grid_15min"):
        table = f"{namespace}:{name}"
        tables[name] = {}
        if table.encode() not in names:
            continue
        timed = name.endswith("_15min")
        flags = [b"d:missing_power", b"d:missing_vehicle", b"d:missing_pile"] if name == "grid_15min" else []
        columns = [b"d:date", *flags] + ([b"d:slot"] if timed else [])
        seen = defaultdict(lambda: defaultdict(int))
        for key, cells in conn.table(table).scan(columns=columns, batch_size=1000):
            day = cells.get(b"d:date", b"").decode()
            if day not in DAYS or any(cells.get(flag) not in (b"0", b"1") for flag in flags):
                continue
            raw_slot = cells.get(b"d:slot", b"")
            slot = int(raw_slot) if timed and raw_slot.isdigit() else (0 if timed else 1)
            suffix = (f"|{day}" if name != "grid_latest" else "") + (f"|{slot:02d}" if timed else "")
            raw = key.decode()
            if not raw.endswith(suffix) or not 1 <= slot <= 96:
                continue
            seen[day][raw.removesuffix(suffix)] |= 1 << (slot - 1)
        mask = (1 << 96) - 1 if timed else 1
        for day, rows in seen.items():
            complete = [key for key, bits in rows.items() if key and bits == mask]
            if name == "grid_15min":
                tables[name][day] = complete
            elif len(complete) == len(rows) == (28110 if name == "grid_latest" else 226):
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
                                 connect_timeout=5, read_timeout=10, charset="utf8mb4")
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
                sql = sql.replace("SELECT ", "SELECT /*+ MAX_EXECUTION_TIME(10000) */ ", 1)
            cur.execute(sql)
            return cur.fetchall()
        return sql_tables(fetch, source=source)


def publish(source, state, *, directory=DIRECTORY, batch=None, tables=None, spark_batch=None):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{source}.json"
    record = dict(version=1, source=source, endpoint=endpoints()[source], batch=batch or uuid4().hex,
                  state=state, checked_at=datetime.now(timezone.utc).isoformat(), tables=tables or {})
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
def loading(source, directory=DIRECTORY, *, verify=True, spark_batch=None):
    """Invalidate before any writes, then verify the actual persisted scope."""
    batch = publish(source, "loading", directory=directory)
    try:
        yield
        if not verify:
            return
        tables = probe(source)
    except BaseException:
        publish(source, "failed", directory=directory, batch=batch)
        raise
    publish(source, "verified", directory=directory, batch=batch, tables=tables, spark_batch=spark_batch)
    print(f"[coverage] {source} batch={batch} days={ {k: len(v) for k, v in tables.items()} }", flush=True)
