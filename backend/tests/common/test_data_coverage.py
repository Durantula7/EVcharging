"""Local manifest checks without a database, network connection or running ETL."""
import json
from unittest.mock import MagicMock

import pytest

from app.data_sources.coverage import DAYS, snapshot
from infra.etl import coverage_manifest as host


def test_only_an_intact_report_for_the_current_endpoint_is_evidence(tmp_path):
    for value in (None, "{", "[]", '{"version": 1, "state": "verified"}'):
        if value is not None:
            (tmp_path / "mysql.json").write_text(value)
        assert snapshot(tmp_path).status("mysql", "ads_kpi") == "unknown"
    host.publish("mysql", "verified", directory=tmp_path, tables={"ads_kpi": dict.fromkeys(DAYS, True)})
    path = tmp_path / "mysql.json"
    installed = json.loads(path.read_text())
    assert snapshot(tmp_path).status("mysql", "cpw_app.ads_kpi") == "verified"
    path.write_text(json.dumps(dict(installed, endpoint="other")))
    assert snapshot(tmp_path).status("mysql", "ads_kpi") == "unknown"


def test_ingestion_withdraws_before_writes_and_cannot_restore_stale_coverage(tmp_path, monkeypatch):
    def state():
        return snapshot(tmp_path).status("hive", "ads_kpi", date=DAYS[0])

    monkeypatch.setattr(host, "probe", lambda source: {"ads_kpi": {DAYS[0]: True}})
    with host.loading("hive", tmp_path):
        assert state() == "uncovered"
    assert state() == "verified"
    active = snapshot(tmp_path)
    with pytest.raises(TimeoutError):
        with host.loading("hive", tmp_path):
            assert state() == "uncovered"
            assert active.status("hive", "ads_kpi", date=DAYS[0]) == "uncovered"
            assert active.batch("hive", "ads_kpi") is None
            raise TimeoutError
    assert state() == "uncovered" and snapshot(tmp_path).sources["hive"]["state"] == "failed"
    with pytest.raises(RuntimeError):
        with host.loading("hive", tmp_path):
            host.publish("hive", "loading", directory=tmp_path)
    assert state() == "uncovered"


def test_sql_proves_individual_days_and_distinct_keys(tmp_path):
    def fetch(sql):
        assert sql.startswith("SELECT ")
        if "dws_panel" in sql:
            assert "COUNT(DISTINCT slot)=96" in sql
            return [(DAYS[0], "125_120")]
        if "ads_district_supply" in sql:
            return [(DAYS[0], 16, 16), (DAYS[1], 16, 15), (DAYS[2], 16, 16)]
        return [(0,)] if "dim_" in sql else []

    host.publish("mysql", "verified", directory=tmp_path, tables=host.sql_tables(fetch))
    report = snapshot(tmp_path)
    assert report.status("mysql", "ads_district_supply", date=DAYS[2]) == "verified"
    assert report.status("mysql", "ads_district_supply", date_range=[DAYS[0], DAYS[2]]) == "uncovered"
    assert report.status("mysql", "dws_panel", date=DAYS[0]) == "uncovered"
    assert report.status("mysql", "dws_panel", date=DAYS[0], grid_id="125_120") == "verified"
    assert report.status("mysql", "ads_kpi") == "uncovered"
    assert report.status("mysql", "ads_forecast") == "unknown"


def test_hive_dws_panel_coverage_is_verified_one_day_at_a_time():
    sqls = []

    def fetch(sql):
        if "dws_panel" in sql:
            sqls.append(sql)
            day = sql.split("`date` = '", 1)[1][:10]
            return [(f"grid-{day}",)]
        if "FROM dim_" in sql:
            return [(0,)]
        return []

    tables = host.sql_tables(fetch, source="hive")
    assert len(sqls) == len(host.DAYS)
    assert all("COUNT(DISTINCT slot)=96" in sql and "GROUP BY grid_id" in sql for sql in sqls)
    assert tables["dws_panel"][host.DAYS[0]] == [f"grid-{host.DAYS[0]}"]
    assert tables["dws_panel"][host.DAYS[-1]] == [f"grid-{host.DAYS[-1]}"]


@pytest.mark.parametrize("source", ["mysql", "hive"])
def test_verification_uses_a_separate_read_only_connection_with_timeout(source, monkeypatch):
    import pymysql
    from app.agents.hive import warehouse
    from app.agents.settings import get_agent_settings

    connect = MagicMock()
    monkeypatch.setattr(pymysql, "connect", connect)
    monkeypatch.setattr(warehouse, "_connect", connect)
    monkeypatch.setattr(host, "sql_tables", lambda fetch, **kwargs: fetch("SELECT COUNT(*) FROM dim_grid"))
    host.probe(source)
    if source == "mysql":
        assert connect.call_args.kwargs["user"] == host.get_settings().mysql_ro_user
        assert connect.call_args.kwargs["read_timeout"] == host.MYSQL_COVERAGE_TIMEOUT_SEC + 10
        assert (f"MAX_EXECUTION_TIME({host.MYSQL_COVERAGE_TIMEOUT_SEC * 1000})"
                in connect.return_value.cursor.return_value.execute.call_args.args[0])
    else:
        cfg = get_agent_settings()
        timeout = max(int(cfg.hive_query_timeout_sec or 30), host.HIVE_COVERAGE_TIMEOUT_SEC)
        connect.assert_called_once_with(cfg, timeout)
        connect.return_value._hive_socket.setTimeout.assert_called_once_with(timeout * 1000)
    connect.return_value.close.assert_called_once()


def test_full_grid_coverage_counts_distinct_ids_and_binds_the_namespace(tmp_path, monkeypatch):
    tables = {"grid_15min": {DAYS[0]: ["125_120"] * 5000}}
    host.publish("hbase", "verified", directory=tmp_path, tables=tables)
    assert snapshot(tmp_path).status("hbase", "grid_15min", date=DAYS[0]) == "uncovered"
    monkeypatch.setattr(host.get_settings(), "hbase_namespace", "other")
    assert snapshot(tmp_path).status("hbase", "grid_15min", date=DAYS[0], grid_id="125_120") == "unknown"


def test_only_synced_ads_can_share_the_unchanged_warehouse_batch(tmp_path):
    tables = {t: {DAYS[0]: True} for t in ("ads_kpi", "dim_grid")}
    upstream = host.publish("hive", "verified", directory=tmp_path, tables=tables)
    host.publish("mysql", "verified", directory=tmp_path, tables=tables, spark_batch=upstream)
    report = snapshot(tmp_path)
    assert report.batch("mysql", "ads_kpi") == report.batch("hive", "ads_kpi") == upstream
    assert report.batch("mysql", "dim_grid") != report.batch("hive", "dim_grid")
    host.publish("hive", "verified", directory=tmp_path, tables=tables)
    host.publish("mysql", "verified", directory=tmp_path, tables=tables, spark_batch=upstream)
    latest = snapshot(tmp_path)
    assert latest.batch("mysql", "ads_kpi") != latest.batch("hive", "ads_kpi")
    assert latest.batch("mysql", "ads_kpi") != upstream


def test_optional_hbase_projection_requires_every_slot_and_quality_flag(tmp_path):
    class Connection:
        def tables(self):
            return [b"cpw:grid_15min"]

        def table(self, name):
            assert name == "cpw:grid_15min"
            return self

        def scan(self, **kwargs):
            for grid in ("125_120", "123_122"):
                for day in DAYS[:2]:
                    for slot in range(1, 97):
                        if slot == 96 and day == DAYS[1]:
                            continue
                        cells = {b"d:date": day.encode(), b"d:slot": str(slot).encode(),
                                 b"d:missing_power": b"1", b"d:missing_vehicle": b"0", b"d:missing_pile": b"0"}
                        if grid == "123_122" and slot == 3:
                            cells.pop(b"d:missing_power")
                        yield f"{grid}|{day}|{slot:02d}".encode(), cells

    host.publish("hbase", "verified", directory=tmp_path, tables=host.hbase_tables(Connection()))
    report = snapshot(tmp_path)
    assert report.status("hbase", "cpw:grid_15min", date=DAYS[0], grid_id="125_120") == "verified"
    assert report.status("hbase", "grid_15min", date=DAYS[1], grid_id="125_120") == "uncovered"
    assert report.status("hbase", "grid_15min", date=DAYS[0], grid_id="123_122") == "uncovered"
    assert report.status("hbase", "grid_latest", date=DAYS[-1]) == "uncovered"


def test_hbase_street_point_coverage_requires_access_path_metadata_columns():
    day = DAYS[0]

    class Connection:
        def tables(self):
            return [b"cpw:street_15min"]

        def table(self, name):
            assert name == "cpw:street_15min"
            return self

        def scan(self, **kwargs):
            for i in range(226):
                for slot in range(1, 97):
                    cells = {b"d:date": day.encode(), b"d:slot": str(slot).encode(),
                             b"d:grid_count": b"40", b"d:missing_count": b"3"}
                    if i == 0 and slot == 96:
                        cells.pop(b"d:missing_count")
                    yield f"杨浦区|s{i:03d}|{day}|{slot:02d}".encode(), cells

    tables = host.hbase_tables(Connection())
    assert tables["street_15min"] == {}

    class Complete(Connection):
        def scan(self, **kwargs):
            for i in range(226):
                for slot in range(1, 97):
                    cells = {b"d:date": day.encode(), b"d:slot": str(slot).encode(),
                             b"d:grid_count": b"40", b"d:missing_count": b"3"}
                    yield f"杨浦区|s{i:03d}|{day}|{slot:02d}".encode(), cells

    assert host.hbase_tables(Complete())["street_15min"] == {day: True}


def test_hbase_city_and_district_tables_require_complete_slots_and_metadata():
    day = DAYS[0]

    class Connection:
        def __init__(self, defect=None):
            self.defect = defect
            self.name = ""

        def tables(self):
            return [b"cpw:city_15min", b"cpw:district_15min", b"cpw:city_daily", b"cpw:district_daily"]

        def table(self, name):
            self.name = name
            return self

        def scan(self, **kwargs):
            if self.name == "cpw:city_15min":
                for slot in range(1, 97):
                    cells = {b"d:date": day.encode(), b"d:slot": str(slot).encode(),
                             b"d:grid_count": b"5000", b"d:missing_count": b"10"}
                    if self.defect == "city_meta" and slot == 5:
                        cells.pop(b"d:missing_count")
                    yield f"{day}|{slot:02d}".encode(), cells
            elif self.name == "cpw:district_15min":
                for d in range(16):
                    for slot in range(1, 97):
                        if self.defect == "district_slot" and d == 0 and slot == 96:
                            continue
                        cells = {b"d:date": day.encode(), b"d:slot": str(slot).encode(),
                                 b"d:grid_count": b"238", b"d:missing_count": b"4"}
                        yield f"D{d:02d}|{day}|{slot:02d}".encode(), cells
            elif self.name == "cpw:city_daily":
                yield day.encode(), {b"d:date": day.encode(), b"d:energy_kwh": b"1.0"}
            elif self.name == "cpw:district_daily":
                for d in range(16):
                    name = f"D{d:02d}"
                    yield f"{name}|{day}".encode(), {b"d:date": day.encode(), b"d:district": name.encode()}

    tables = host.hbase_tables(Connection())
    assert tables["city_15min"] == {day: True} and tables["district_15min"] == {day: True}
    assert tables["city_daily"] == {day: True} and tables["district_daily"] == {day: True}
    broken = host.hbase_tables(Connection("city_meta"))
    assert broken["city_15min"] == {} and broken["district_15min"] == {day: True}
    missing = host.hbase_tables(Connection("district_slot"))
    assert missing["district_15min"] == {} and missing["city_15min"] == {day: True}


def test_source_snapshot_fingerprint_tracks_raw_metadata(tmp_path):
    (tmp_path / "dim").mkdir()
    (tmp_path / "ods").mkdir()
    raw = tmp_path / "dim" / "sh_grid_500m.csv"
    raw.write_text("a,b\n1,2\n", encoding="utf-8")
    first = host.source_snapshot_id(tmp_path)
    assert first and first.startswith("sha256:")
    raw.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    assert host.source_snapshot_id(tmp_path) != first


def test_snapshot_id_is_preserved_and_only_valid_while_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "source_snapshot_id", lambda root=None: "sha256:test-snapshot")
    tables = {"ads_kpi": dict.fromkeys(DAYS, True)}
    host.publish("hive", "verified", directory=tmp_path, tables=tables)
    assert snapshot(tmp_path).snapshot_id("hive") == "sha256:test-snapshot"
    host.publish("hive", "loading", directory=tmp_path)
    assert snapshot(tmp_path).snapshot_id("hive") is None
    records = json.loads((tmp_path / "hive.json").read_text(encoding="utf-8"))
    records["snapshot_id"] = 123
    (tmp_path / "hive.json").write_text(json.dumps(records), encoding="utf-8")
    assert snapshot(tmp_path).status("hive", "ads_kpi") == "unknown"
    assert snapshot(tmp_path).snapshot_id("hive") is None


def test_loading_rejects_snapshot_changed_during_load(tmp_path, monkeypatch):
    values = iter(["sha256:before", "sha256:after"])
    monkeypatch.setattr(host, "source_snapshot_id", lambda root=None: next(values))
    with pytest.raises(RuntimeError, match="上游数据在装载期间发生变化"):
        with host.loading("mysql", directory=tmp_path):
            pass
    archive = json.loads((tmp_path / "mysql.json").read_text(encoding="utf-8"))
    assert archive["state"] == "failed" and archive["snapshot_id"] == "sha256:before"
