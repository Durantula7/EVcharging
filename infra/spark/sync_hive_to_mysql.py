"""Spark 3.5.x JDBC sync: Hive ADS ORC tables (HDFS) -> MySQL cpw_app.ads_* (Role B, v1.2 §6.1).

Runs inside the `spark` Compose profile container (joins evcharging_default network so
`namenode`/`datanode` hostnames resolve):

    docker compose --profile spark run --rm spark \
      /opt/spark/bin/spark-submit --master local[2] --driver-memory 1g \
      --jars /spark-sync/jars/mysql-connector-j-8.4.0.jar \
      /spark-sync/sync_hive_to_mysql.py

Reads Hive-partitioned ORC files directly from HDFS (no Hive metastore thrift dependency):
    hdfs://namenode:8020/cpw/warehouse/cpw_ads.db/<table>/dt=YYYYMMDD/*.orc
Each target MySQL table is fully replaced via JDBC `mode=overwrite, truncate=true`.
"""

from __future__ import annotations

import os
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


def main() -> None:
    only = set(sys.argv[1].split(",")) if len(sys.argv) > 1 and sys.argv[1].strip() else None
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
    summary: list[tuple[str, int, float]] = []
    for table, cols in TABLES.items():
        if only and table not in only:
            continue
        t0 = time.time()
        path = f"{WAREHOUSE}/{table}"
        df = spark.read.option("basePath", path).orc(path)
        df = df.withColumn("date", F.to_date(F.col("dt").cast("string"), "yyyyMMdd"))
        out = df.select(["date"] + cols)
        n = out.count()
        if n == 0:
            print(f"[spark] WARNING {table}: 0 rows at {path}; skip write", flush=True)
            continue
        (
            out.write.format("jdbc")
            .option("url", JDBC_URL)
            .option("dbtable", table)
            .option("user", MYSQL_USER)
            .option("password", MYSQL_PASSWORD)
            .option("driver", "com.mysql.cj.jdbc.Driver")
            .option("batchsize", "2000")
            .option("truncate", "true")
            .mode("overwrite")
            .save()
        )
        elapsed = time.time() - t0
        summary.append((table, n, elapsed))
        print(f"[spark] {table}: rows={n} -> {MYSQL_DATABASE}.{table} elapsed={elapsed:.1f}s", flush=True)
        out.unpersist()
    spark.stop()
    print(f"[spark] DONE tables={len(summary)} total_elapsed={time.time()-t_all:.1f}s", flush=True)
    for t, n, e in summary:
        print(f"[spark]   {t}: {n} rows ({e:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
