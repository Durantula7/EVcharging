"""No broker or database. Verify producer messages, consumer staging and transaction boundaries."""
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.data_sources.mysql_repo import MySQLRepository
from app.services.realtime import RealtimeService
from app.services.realtime.stream import StreamCursor, finish_marker
from app.schemas.common import SHANGHAI_TZ
from infra.realtime.replay_window import OffsetTracker, ReplayWindow
from realtime import gen_10s_stream as producer


@pytest.mark.parametrize("compact", [False, True])
def test_producer_manifest_counts_ticks_and_compares_source_keys(tmp_path, monkeypatch, compact):
    power = tmp_path / "ods" / "power" / "dt=20260907"
    power.mkdir(parents=True)
    (power / "power_15min.csv").write_text(
        "slot,grid_id,charge_load,station_load,pv_gen\n73,x,102,110,5\n", encoding="utf-8")
    vehicle = tmp_path / "ods" / "vehicle" / "dt=20260907"
    vehicle.mkdir(parents=True)
    (vehicle / "vehicle_15min.csv").write_text(
        "start_time_15min,grid_id,vehicle_type,num_vehicle,num_vehicle_c,avg_soc\n"
        "2026-09-07 18:00,y,bus,90,9,0.7\n2026-09-07 18:00,y,bus,90,9,0.7\n", encoding="utf-8")
    pile = tmp_path / "ods" / "pile" / "dt=20260907"
    pile.mkdir(parents=True)
    monkeypatch.setattr(producer, "PILE_TYPES", ["ac"])
    (pile / "charge_15min.csv").write_text("slot,grid_id,ac_t,ac_o,ac_f,ac_p\n73,x,5,2,3,100\n", encoding="utf-8")
    sent = []
    fake = MagicMock()
    fake.produce.side_effect = lambda topic, value, **_: sent.append((topic, json.loads(value)))
    fake.flush.return_value = 0
    fake.list_topics.return_value.topics = {k: SimpleNamespace(partitions={0: 0, 1: 1})
                                           for k in ("cpw-vehicle", "cpw-power")}
    monkeypatch.setitem(sys.modules, "confluent_kafka", SimpleNamespace(Producer=lambda _: fake))
    args = ["gen", "--data", str(tmp_path), "--slots", "73", "--only", "all", "--all-grids", "--rate", "0"]
    if compact:
        args.extend(["--slot-seconds", "0.01"])
    monkeypatch.setattr(sys, "argv", args)
    producer.main()
    signals = [r for k, r in sent if k == "cpw-heartbeat"]
    assert signals[0]["type"] == "started" and signals[-1]["type"] == "finished"
    assert signals[-1]["window_count"] == 1
    assert sum(r.get("is_control") is True for _, r in sent) == 4
    assert {r["run_id"] for _, r in sent if not r.get("is_control")} == {signals[0]["run_id"]}
    expected = next(r for r in signals if r["type"] == "manifest")
    ticks = 6 if compact else 90
    assert expected["ticks"] == ticks
    assert sum(r["num_vehicle"] for k, r in sent if k == "cpw-vehicle" and not r.get("is_control")) == pytest.approx(90)
    wait = ReplayWindow()
    wait.add(expected)
    power_row = dict(side="power", grid_id="x", charge_load=102, tick_count=ticks)
    wait.add(power_row)
    wait.add(power_row)
    assert not wait.complete()
    wait.add(dict(side="vehicle", grid_id="y", veh=90, chg_veh=9, tick_count=ticks))
    assert not wait.complete() and wait.complete(include_pile=False)
    for k, row in reversed(sent):
        if k == "cpw-pile":
            wait.add(row)
    assert wait.complete() and len(wait.cells) == 2 and len(wait.piles) == 1
    wait.add(dict(side="power", grid_id="wrong", charge_load=102, tick_count=ticks))
    assert not wait.complete()
    with pytest.raises(ValueError):
        wait.add(dict(power_row, charge_load=999))


def test_offsets_never_advance_across_a_failed_batch_or_partition_gap():
    tracker = OffsetTracker()
    def msg(p, idx):
        return SimpleNamespace(topic=lambda: "agg", partition=lambda: p, offset=lambda: idx)
    tracker.record(msg(0, 20), "a")
    tracker.record(msg(0, 21), "b")
    tracker.record(msg(0, 22), "a")
    tracker.record(msg(1, 10), "b")
    tracker.finish("b")
    assert tracker.committable() == {("agg", 0): 20, ("agg", 1): 11}
    tracker.finish("a")
    assert tracker.committable()[("agg", 0)] == 23


@pytest.mark.parametrize("fail", [False, True])
def test_one_connection_rollback_and_post_commit_alerts(fail):
    repo = MySQLRepository()
    conn = MagicMock()
    events = []
    def delivered(rows):
        conn.commit.assert_called_once()
        events.extend(rows)
    service = RealtimeService(repo, alert_sink=delivered)
    @contextmanager
    def connect():
        yield conn
    def write(self, *_args, **_kwargs):
        self.repo.execute("test write")
        self.repo.execute_many("test batch", [(1,), (2,)])
        self._emit_events([{"event": "created"}])
        if fail:
            raise ValueError("alert failure")
        return {"ok": True}
    start = datetime(2026, 9, 7, 18)
    with patch.object(repo, "_connect", side_effect=connect) as acquire, \
            patch.object(RealtimeService, "process_window_rows", write):
        if fail:
            with pytest.raises(ValueError, match="alert failure"):
                service.publish_window(start, start + timedelta(minutes=15), [], [], None)
            conn.rollback.assert_called_once()
            conn.commit.assert_not_called()
            assert not events
        else:
            service.publish_window(start, start + timedelta(minutes=15), [], [], None)
            assert events == [{"event": "created"}]
            conn.rollback.assert_not_called()
        conn.begin.assert_called_once()
        acquire.assert_called_once()
        assert conn.cursor.call_count == 2


def test_finish_requires_all_verified_windows_not_just_final_timestamp():
    end = datetime(2026, 9, 8, tzinfo=SHANGHAI_TZ)
    signal = dict(state_key="heartbeat", state_value="run", last_update=datetime.now(),
                  detail=finish_marker(int(end.timestamp() * 1000), 2))
    final = dict(state_key="final/2026-09-07T23:45:00", state_value="run")
    earlier = dict(state_key="final/2026-09-07T23:30:00", state_value="run")
    assert not StreamCursor.read([signal, final]).finished
    assert StreamCursor.read([signal, earlier, final]).finished


@pytest.mark.parametrize("fail", [False, True])
def test_consumer_only_advances_after_complete_persisted_window(monkeypatch, fail):
    from infra.realtime import consume_window_agg as worker

    run = "9000-new"
    start = "2026-09-07T18:00:00"
    payloads = [
        ("hb", 0, dict(type="started", event_ts=9000)),
        ("hb", 1, dict(type="manifest", window_start=start, power=producer.key_digest(["g1"]),
                       vehicle=producer.key_digest(["g2"]), pile=producer.key_digest([]), ticks=6)),
        ("agg", 0, dict(side="power", window_start=start, grid_id="g1", charge_load=110, tick_count=6)),
        ("hb", 2, dict(type="finished", event_ts=9500, last_end_ms=123, window_count=1)),
        ("agg", 1, dict(side="vehicle", window_start=start, grid_id="g2", veh=12, chg_veh=5, tick_count=6)),
    ]
    messages = []
    for topic, idx, payload in payloads:
        msg = MagicMock()
        msg.topic.return_value = topic
        msg.offset.return_value = idx
        msg.partition.return_value = 0
        msg.error.return_value = None
        msg.value.return_value = json.dumps(dict(payload, run_id=run)).encode("utf-8")
        messages.append(msg)
    kafka = MagicMock()
    consumer = kafka.Consumer.return_value
    kafka.TopicPartition.side_effect = lambda t, p, o: (t, p, o)
    consumer.poll.side_effect = lambda _: messages.pop(0) if messages else None
    monkeypatch.setitem(sys.modules, "confluent_kafka", kafka)
    monkeypatch.setattr(sys, "argv", ["consumer", "--agg-topic", "agg", "--heartbeat-topic", "hb",
                                     "--no-alert-produce", "--idle-exit", "1.5", "--flush-idle", ".1"])
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=iter(range(1000)).__next__))
    service = MagicMock()
    service.cursor.side_effect = [SimpleNamespace(run_id=None), SimpleNamespace(run_id=run, final=[])]
    monkeypatch.setattr(worker, "RealtimeService", lambda **_: service)
    if fail:
        service.publish_window.side_effect = RuntimeError("write failed")
        with pytest.raises(RuntimeError, match="write failed"):
            worker.main()
    else:
        worker.main()
    service.publish_window.assert_called_once()
    assert len(service.publish_window.call_args.args[2]) == 2
    assert service.publish_window.call_args.args[4] == run
    commits = [item for call in consumer.commit.call_args_list for item in call.kwargs["offsets"]]
    assert (("agg", 0, 2) in commits) is not fail
    assert (("hb", 0, 3) in commits) is not fail
    consumer.close.assert_called_once()
