"""Spark 3.5.x JDBC sync: Hive ADS ORC tables (HDFS) -> MySQL cpw_app.ads_* (Role B, v1.2 §6.1).

Runs inside the `spark` Compose profile container (joins evcharging_default network so
`namenode`/`datanode` hostnames resolve):

    docker compose --profile spark run --rm spark \
      /opt/spark/bin/spark-submit --master local[2] --driver-memory 1g \
      --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar \
      /spark-sync/sync_hive_to_mysql.py

Reads Hive-partitioned ORC files directly from HDFS (no Hive metastore thrift dependency):
    hdfs://namenode:8020/cpw/warehouse/cpw_ads.db/<table>/dt=YYYYMMDD/*.orc

Idempotent write protocol (no whole-table TRUNCATE):
 1. Read Hive ADS ORC partitions and derive the MySQL `date` column from `dt`.
 2. Validate non-empty data, non-null keys and unique business keys.
 3. Load the DataFrame through Spark JDBC into a staging table created `LIKE` the target
    (same MySQL types and primary key; duplicate keys fail during staging).
 4. In one MySQL transaction, DELETE only target dates present in the staging table, INSERT
    all staging rows, verify per-date row counts match, then COMMIT.
 5. Drop the staging table. Re-running the same Hive snapshot is a no-op in row content;
    dates not present in Hive are left untouched.
"""

from __future__ import annotations

import os
import re
import sys
import time

from pyspark.sql import SparkSession, functions as F

HDFS_URI = os.environ.get("HDFS_URI", "hdfs://namenode:8020")
WAREHOUSE = f"{HDFS_URI}/cpw/warehouse/cpw_ads.db"
MYSQL_HOST = os.environ.get("MYSQL_HOST", "mysql")
MYSQL_PORT = os.environ.get("MYSQL_PORT", "3306")
MYSQL_DATABASE = os.environ.get("MYSQL_DATABASE", "cpw_app")
MYSQL_USER = os.environ.get("MYSQL_USER", "cpw_rw")
MYSQL_PASSWORD = os.environ.get("MYSQL_PASSWORD", "change_me_dev")
JDBC_URL = (
    f"jdbc:mysql://{MYSQL_HOST}:{MYSQL_PORT}/{MYSQL_DATABASE}"
    "?useSSL=false&allowPublicKeyRetrieval=true&rewriteBatchedStatements=true"
    "&characterEncoding=utf8&serverTimezone=Asia/Shanghai"
)

# Data columns in MySQL order (after the leading `date` column derived from Hive partition dt).
TABLES: dict[str, list[str]] = {
    "ads_kpi": [
        "energy_kwh", "peak_load_kw", "peak_slot", "load_ratio", "avg_charge_load_kw",
        "capacity_kw", "normal_capacity_kw", "pile_count", "normal_pile_count",
        "grid_count", "grid_with_pile_count", "district_count", "street_count",
        "outage_missing_rate_all", "outage_missing_rate_piled",
        "outage_missing_rate_all_observed",
    ],
    "ads_district_supply": ["district", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"],
    "ads_street_daily": ["district", "street", "energy_kwh", "pile_count", "capacity_kw", "load_ratio"],
    "ads_grid_heatmap": [
        "grid_id", "energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
        "avg_charging_veh_count", "pile_count", "capacity_kw", "valid_slots",
    ],
    "ads_grid_gap": ["grid_id", "gap_score", "idle_score", "demand_score", "supply_score", "pressure_score"],
    "ads_pile_structure": ["group_key", "pile_count", "capacity_kw", "count_share", "capacity_share"],
    "ads_quality": ["metric_key", "numerator", "denominator", "metric_value", "unit", "source_table", "note"],
}

# Business primary keys of cpw_app.ads_* (must match sql/serving/01_schema_cpw_app.sql).
KEYS: dict[str, list[str]] = {
    "ads_kpi": ["date"],
    "ads_district_supply": ["date", "district"],
    "ads_street_daily": ["date", "district", "street"],
    "ads_grid_heatmap": ["date", "grid_id"],
    "ads_grid_gap": ["date", "grid_id"],
    "ads_pile_structure": ["date", "group_key"],
    "ads_quality": ["date", "metric_key"],
}


def _ident(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"invalid SQL identifier: {name!r}")
    return f"`{name}`"


def _connect(spark: SparkSession):
    # `--jars` adds the connector to Spark's user classloader, not the JVM system classloader;
    # load it through the thread context classloader and call Driver.connect directly.
    jvm = spark._jvm
    loader = jvm.java.lang.Thread.currentThread().getContextClassLoader()
    driver = loader.loadClass("com.mysql.cj.jdbc.Driver").newInstance()
    props = jvm.java.util.Properties()
    props.setProperty("user", MYSQL_USER)
    props.setProperty("password", MYSQL_PASSWORD)
    return driver.connect(JDBC_URL, props)


def _execute(conn, sql: str) -> None:
    stmt = conn.createStatement()
    try:
        stmt.execute(sql)
    finally:
        stmt.close()


def _execute_update(conn, sql: str) -> int:
    stmt = conn.createStatement()
    try:
        return int(stmt.executeUpdate(sql))
    finally:
        stmt.close()


def _query_int(conn, sql: str) -> int:
    stmt = conn.createStatement()
    try:
        rs = stmt.executeQuery(sql)
        try:
            if not rs.next():
                raise RuntimeError(f"scalar query returned no rows: {sql}")
            return int(rs.getLong(1))
        finally:
            rs.close()
    finally:
        stmt.close()


def _sync_table(spark: SparkSession, table: str, cols: list[str]) -> tuple[int, int, float]:
    """Replace all dates present in the Hive snapshot atomically per table."""
    t0 = time.time()
    path = f"{WAREHOUSE}/{table}"
    try:
        raw = spark.read.option("basePath", path).orc(path)
    except Exception as exc:
        raise RuntimeError(f"{table}: cannot read Hive ORC at {path}: {exc}") from exc

    missing = [c for c in ["dt"] + cols if c not in raw.columns]
    if missing:
        raise RuntimeError(f"{table}: Hive source missing columns {missing}; got {raw.columns}")

    out = (
        raw.withColumn("date", F.to_date(F.col("dt").cast("string"), "yyyyMMdd"))
        .select(["date"] + cols)
    )
    keys = KEYS[table]

    out = out.persist()
    try:
        if out.filter(F.col("date").isNull()).limit(1).count() > 0:
            raise RuntimeError(f"{table}: Hive partition dt produced a NULL date; aborting")
        null_keys = F.lit(False)
        for key in keys:
            null_keys = null_keys | F.col(key).isNull()
        if out.filter(null_keys).limit(1).count() > 0:
            raise RuntimeError(f"{table}: NULL business key in {keys}; aborting")
        n = int(out.count())
        if n == 0:
            raise RuntimeError(f"{table}: 0 rows at {path}; refusing to replace MySQL data")
        duplicate = (
            out.groupBy(*keys).count().filter(F.col("count") > 1).limit(1).count()
        )
        if duplicate:
            raise RuntimeError(f"{table}: duplicate business key {keys} in Hive; aborting")
        date_count = int(out.select("date").distinct().count())

        target = _ident(table)
        stage_name = f"__spark_stage_{table}_{int(time.time() * 1000)}"
        stage = _ident(stage_name)
        all_cols = ["date"] + cols
        col_list = ", ".join(_ident(c) for c in all_cols)
        conn = _connect(spark)
        try:
            _execute(conn, f"DROP TABLE IF EXISTS {stage}")
            _execute(conn, f"CREATE TABLE {stage} LIKE {target}")
            (
                out.write.format("jdbc")
                .option("url", JDBC_URL)
                .option("dbtable", stage_name)
                .option("user", MYSQL_USER)
                .option("password", MYSQL_PASSWORD)
                .option("driver", "com.mysql.cj.jdbc.Driver")
                .option("batchsize", "2000")
                .mode("append")
                .save()
            )
            stage_rows = _query_int(conn, f"SELECT COUNT(*) FROM {stage}")
            if stage_rows != n:
                raise RuntimeError(
                    f"{table}: staging row count {stage_rows} != Hive row count {n}; aborting"
                )

            conn.setAutoCommit(False)
            try:
                delete_sql = (
                    f"DELETE t FROM {target} t "
                    f"INNER JOIN (SELECT DISTINCT {_ident('date')} FROM {stage}) s "
                    f"ON t.{_ident('date')} = s.{_ident('date')}"
                )
                _execute_update(conn, delete_sql)
                insert_sql = (
                    f"INSERT INTO {target} ({col_list}) "
                    f"SELECT {col_list} FROM {stage}"
                )
                inserted = _execute_update(conn, insert_sql)
                if inserted != n:
                    raise RuntimeError(
                        f"{table}: inserted {inserted} rows != expected {n}; rolling back"
                    )
                mismatch_sql = (
                    "SELECT COUNT(*) FROM ("
                    f"SELECT s.d AS d, s.c AS c, COALESCE(t.c, 0) AS tc "
                    f"FROM (SELECT {_ident('date')} AS d, COUNT(*) AS c FROM {stage} "
                    f"GROUP BY {_ident('date')}) s "
                    f"LEFT JOIN (SELECT {_ident('date')} AS d, COUNT(*) AS c FROM {target} "
                    f"GROUP BY {_ident('date')}) t ON s.d = t.d "
                    "WHERE COALESCE(t.c, 0) <> s.c"
                    ") mismatch_rows"
                )
                mismatches = _query_int(conn, mismatch_sql)
                if mismatches:
                    raise RuntimeError(
                        f"{table}: {mismatches} date partitions failed post-merge count check; rolling back"
                    )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    conn.setAutoCommit(True)
                except Exception:
                    pass
        finally:
            try:
                _execute(conn, f"DROP TABLE IF EXISTS {stage}")
            except Exception as cleanup_exc:  # pragma: no cover - cleanup warning only
                print(f"[spark] WARNING {table}: failed to drop {stage_name}: {cleanup_exc}", flush=True)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        out.unpersist()

    elapsed = time.time() - t0
    print(
        f"[spark] {table}: rows={n} dates={date_count} -> {MYSQL_DATABASE}.{table} "
        f"(staging + transactional date replace) elapsed={elapsed:.1f}s",
        flush=True,
    )
    return n, date_count, elapsed


def main() -> None:
    only = set(sys.argv[1].split(",")) if len(sys.argv) > 1 and sys.argv[1].strip() else None
    if only:
        unknown = sorted(only - set(TABLES))
        if unknown:
            raise SystemExit(f"unknown table(s): {', '.join(unknown)}; choose from {', '.join(TABLES)}")

    spark = (
        SparkSession.builder
        .appName("cpw-hive-to-mysql-jdbc")
        .master("local[2]")
        .config("spark.sql.shuffle.partitions", "4")
        .config("spark.ui.enabled", "false")
        .config("spark.hadoop.fs.defaultFS", HDFS_URI)
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")
    t_all = time.time()
    summary: list[tuple[str, int, int, float]] = []
    try:
        for table, cols in TABLES.items():
            if only and table not in only:
                continue
            n, dates, elapsed = _sync_table(spark, table, cols)
            summary.append((table, n, dates, elapsed))
    finally:
        spark.stop()

    print(f"[spark] DONE tables={len(summary)} total_elapsed={time.time() - t_all:.1f}s", flush=True)
    for table, n, dates, elapsed in summary:
        print(f"[spark]   {table}: {n} rows / {dates} dates ({elapsed:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
