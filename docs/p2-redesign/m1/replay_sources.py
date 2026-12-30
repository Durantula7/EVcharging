"""Rebuild three P3 windows in an ephemeral, isolated local MySQL, using original ODS data.
See sources.md. No broker, model, shared DB writes or persisted session is used.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymysql

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]
os.environ.update(LLM_ENABLED="false", CHAT_HISTORY_DB_PATH=":memory:", HIVE_ENABLED="false", HBASE_ENABLED="false")
from app.config import get_settings
from app.data_sources.mysql_repo import MySQLRepository
from app.services.realtime import RealtimeService
from infra.realtime.replay_window import ReplayWindow
from realtime import gen_10s_stream

LOCAL_NAME = "m1sources-ev-7c4395"
LOCAL_PORT = 35173


def isolated():
    info, = json.loads(subprocess.check_output(["docker", "inspect", LOCAL_NAME]))
    assert info["Name"] == "/" + LOCAL_NAME and info["Config"]["Image"] == "mysql:8.0.36"
    assert info["HostConfig"]["AutoRemove"] and not info["HostConfig"]["Binds"]
    assert info["NetworkSettings"]["Ports"]["3306/tcp"] == [dict(HostIp="127.0.0.1", HostPort=str(LOCAL_PORT))]
    password = next(e.split("=", 1)[1] for e in info["Config"]["Env"] if e.startswith("MYSQL_ROOT_PASSWORD="))
    db = pymysql.connect(host="127.0.0.1", port=LOCAL_PORT, database="cpw_app", user="root",
                         password=password, charset="utf8mb4", autocommit=True)
    with db.cursor() as c:
        c.execute("SELECT @@hostname")
        assert c.fetchone()[0] == info["Id"][:12]
    return db, password


def seed():
    src = MySQLRepository(readonly=True)
    assert src.settings.mysql_ro_user == "cpw_ro" and src.settings.mysql_port == 3306
    assert src.settings.mysql_host in {"localhost", "127.0.0.1"}
    dst, pwd = isolated()
    with dst.cursor() as c:
        c.execute("SHOW TABLES")
        if c.fetchall():
            raise RuntimeError("Seed only into a new empty instance.")
        ddl = (ROOT / "sql/serving/01_schema_cpw_app.sql").read_text(encoding="utf8")
        for sql in re.findall("CREATE TABLE IF NOT EXISTS .*?;", ddl, re.S):
            c.execute(sql)
        for user, privilege in [("cpw_ro", "SELECT"), ("cpw_rw", "SELECT,INSERT,UPDATE,DELETE")]:
            c.execute(f"CREATE USER '{user}'@'%%' IDENTIFIED BY %s", (pwd[:24] + user,))
            c.execute(f"GRANT {privilege} ON cpw_app.* TO '{user}'@'%'")
        for table, condition in [
            ("rt_rule_config", ""), ("dim_grid", ""), ("dim_grid_pile_profile", ""), ("dim_pile_info", ""),
            ("dws_panel", "WHERE date='2026-09-07' AND slot IN (1,73,96) OR "
                          "date BETWEEN '2026-09-02' AND '2026-09-06' AND slot IN (73,96) "
                          "AND grid_id IN (SELECT grid_id FROM dim_grid WHERE district='杨浦区' AND street='长海路街道')"),
        ]:
            c.execute("SHOW COLUMNS FROM " + table)
            columns = [r[0] for r in c.fetchall()]
            fields = ",".join(f"{k}" for k in columns)
            data = src.fetch_all(f"SELECT {fields} FROM {table} {condition}")
            c.executemany("INSERT INTO " + table + " VALUES (" + ",".join(["%s"] * len(columns)) + ")",
                          [tuple(r[k] for k in columns) for r in data])
            print(table, len(data), flush=True)
    dst.close()
    src.close()


def local_settings():
    db, pwd = isolated()
    db.close()
    os.environ.update(MYSQL_HOST="127.0.0.1", MYSQL_PORT=str(LOCAL_PORT), MYSQL_DATABASE="cpw_app",
                      MYSQL_USER="cpw_rw", MYSQL_PASSWORD=pwd[:24]+"cpw_rw",
                      MYSQL_RO_USER="cpw_ro", MYSQL_RO_PASSWORD=pwd[:24]+"cpw_ro")
    get_settings.cache_clear()
    s = get_settings()
    assert s.mysql_host == "127.0.0.1" and s.mysql_port == LOCAL_PORT and s.mysql_password == pwd[:24]+"cpw_rw"


class LocalBroker:
    """Consume actual producer bytes, implementing aligned TUMBLE SUM/AVG locally instead of Flink."""
    def __init__(self):
        self.windows = {}
        self.totals = {}
        self.signals = []

    def produce(self, topic, value, **kwargs):
        row = json.loads(value)
        if row.get("is_control"):
            return
        if topic == "cpw-heartbeat":
            self.signals.append(row)
            if row["type"] == "manifest":
                self.current = datetime.fromisoformat(row["window_start"])
                self.windows[self.current] = ReplayWindow()
                self.windows[self.current].add(row)
            return
        if topic == "cpw-pile":
            self.windows[self.current].add(row)
            return
        k = (self.current, topic[4:], row["grid_id"])
        v = self.totals.setdefault(k, [0, 0., 0.])
        v[0] += 1
        if topic == "cpw-power":
            v[1] += row["charge_load"]
        else:
            v[1] += row["num_vehicle"]
            v[2] += row["num_vehicle_c"]

    def poll(self, *args):
        pass

    def flush(self, *args):
        return 0

    def list_topics(self, topic, **kwargs):
        return SimpleNamespace(topics={topic: SimpleNamespace(partitions=dict.fromkeys(range(6)))})

    def run(self):
        argv = ["gen", "--slots", "1,73,96", "--only", "all", "--rate", "0", "--slot-seconds", ".001"]
        with patch.dict(sys.modules, confluent_kafka=SimpleNamespace(Producer=lambda *args: self)), patch.object(sys, "argv", argv):
            gen_10s_stream.main()
        for (ws, side, gid), (ticks, value, charging) in self.totals.items():
            fields = ({"charge_load": value/ticks} if side == "power" else {"veh": value, "chg_veh": charging})
            self.windows[ws].add(dict(grid_id=gid, tick_count=ticks, side=side, **fields))
        assert self.signals[0]["type"] == "started" and self.signals[-1]["type"] == "finished"
        assert len(self.windows) == 3 and all(w.complete() for w in self.windows.values())
        return self


def publish(svc, run_id, ws, batch):
    assert svc.repo.settings.mysql_port == LOCAL_PORT and batch.complete()
    return svc.publish_window(ws, ws + timedelta(minutes=15), list(batch.cells.values()),
                              list(batch.piles.values()), run_id)


if __name__ == "__main__":
    if sys.argv[1:] == ["seed"]:
        seed()
    elif sys.argv[1:] == ["aggregate"]:
        b = LocalBroker().run()
        print([(ws, len(batch.cells), len(batch.piles)) for ws, batch in b.windows.items()])
    else:
        raise SystemExit("seed or aggregate")
