"""Offline contract checks for the shared realtime cursor and both HTTP/agent consumers."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from fastapi import Request

import pytest

from app.agents.hive.mysql_ro import AgentPorts, DataSourceUnavailableError
from app.api.v1.realtime import _wrap
from app.schemas.common import SHANGHAI_TZ
from app.services.realtime import RealtimeService
from app.services.realtime.stream import StreamCursor, finish_marker


DAY = "2026-09-07"
FIRST = datetime.fromisoformat(DAY + "T18:00:00")
SECOND = FIRST + timedelta(minutes=15)
NOW = datetime(2026, 12, 30, 13, 45)


def signal(detail="heartbeat", at=NOW):
    return dict(state_key="heartbeat", state_value="new", last_update=at, detail=detail)


def marker(ws, kind="final", run="new"):
    return dict(state_key=f"{kind}/{ws.isoformat()}", state_value=run, last_update=NOW)


def test_run_membership_not_host_age_of_a_business_window_controls_freshness():
    rows = [signal("started"), marker(SECOND, run="previous")]
    cursor = StreamCursor.read(rows)
    assert not cursor.select() and cursor.connection(NOW, 8)["state"] == "waiting"
    rows.append(marker(FIRST, "partial"))
    cursor = StreamCursor.read(rows)
    assert cursor.connection(NOW, 8, partial=True)["state"] == "running"
    assert cursor.connection(NOW, 8)["state"] == "waiting"
    rows.append(marker(FIRST))
    cursor = StreamCursor.read(rows)
    assert cursor.select() == FIRST and not cursor.partial
    assert cursor.connection(NOW + timedelta(seconds=8), 8)["state"] == "running"
    assert cursor.connection(NOW + timedelta(seconds=9), 8)["state"] == "stale"
    end = SECOND.replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=15)
    rows[0] = signal(finish_marker(int(end.timestamp() * 1000)))
    assert StreamCursor.read(rows).connection(NOW, 8)["state"] != "completed"
    rows.append(marker(SECOND))
    cursor = StreamCursor.read(rows)
    assert cursor.connection(NOW + timedelta(hours=1), 8)["state"] == "completed"
    assert cursor.connection(NOW, 8, FIRST)["state"] == "review"
    assert cursor.connection(NOW, 8, FIRST)["live_state"] == "completed"
    assert cursor.connection(NOW, 8, SECOND)["state"] == "completed"


def test_overview_provisional_load_ratio_uses_only_observed_capacity():
    repo = MagicMock()
    repo.fetch_all.return_value = [signal(), marker(FIRST, "partial")]
    repo.fetch_one.side_effect = [dict(n_power=3, load_ratio=.125), {}]
    overview = RealtimeService(repo=repo).get_overview()
    assert overview["metrics"]["load_ratio"] == dict(value=.125, quality="partial", unit="ratio")
    assert "r.charge_load_kw IS NOT NULL" in repo.fetch_one.call_args_list[0].args[0]


def test_live_provisional_window_never_shows_previous_final_alerts():
    repo = MagicMock()
    repo.fetch_all.return_value = [signal(), marker(FIRST), marker(SECOND, "partial")]
    result = RealtimeService(repo=repo).get_alerts()
    assert result["window"]["slot"] == 74 and result["window"]["phase"] == "provisional"
    assert not result["items"] and result["total"] == 0
    repo.fetch_one.assert_not_called()


def test_restart_hides_previous_snapshot_including_heatmap_timeseries_and_alerts():
    repo = MagicMock()
    repo.fetch_all.return_value = [signal("started"), marker(FIRST, run="previous")]
    svc = RealtimeService(repo=repo)
    data = svc.get_overview(DAY, 73)
    assert not data["window"] and data["connection"]["state"] == "waiting"
    assert svc.get_heatmap(DAY, 73)["window"] is None
    assert not svc.get_timeseries()["points"] and not svc.get_alerts()["items"]
    repo.fetch_one.assert_not_called()
    repo.execute.assert_not_called()
    response = _wrap(Request({"type": "http"}), data, "kafka-flink.rt_grid_15min", connection=data["connection"])
    assert response.meta.run_id == data["connection"]["run_id"] == "new"
    assert response.meta.stream_state == "waiting" and not response.meta.stale


def test_realtime_agent_filters_only_current_runs_and_does_not_use_row_update_age():
    ports = AgentPorts()
    now = datetime.now(SHANGHAI_TZ).replace(tzinfo=None)
    live = [signal(at=now), marker(FIRST), marker(SECOND)]
    row = dict(window_start=FIRST, window_end=SECOND, updated_at=FIRST, slot=73, date=DAY,
               charge_load_kw=40, observed_count=4, missing_power_count=1, grid_count=5)
    with patch.object(ports, "_execute_ro_sync", side_effect=[(live, .1), ([row], .1), (live, .1)]) as execute:
        result = asyncio.run(ports.realtime_read("completed", dict(date=DAY, slot=73)))
        assert execute.call_args_list[1].args[1]["active_0"] == FIRST
        assert result["stream_state"] == "review" and not result["rows"][0]["stale"]
    reset = [dict(signal("started", now), state_value="newer")]
    with patch.object(ports, "_execute_ro_sync", side_effect=[(live, .1), ([row], .1), (reset, .1)]):
        with pytest.raises(DataSourceUnavailableError, match="重启"):
            asyncio.run(ports.realtime_read("completed"))
    with patch.object(ports, "_execute_ro_sync", return_value=([signal("started", now)], .1)) as execute:
        result = asyncio.run(ports.realtime_read("completed"))
        assert result["rows"] == [] and result["stream_state"] == "waiting" and execute.call_count == 1


def test_legacy_feed_keeps_review_and_cannot_claim_success_by_timeout():
    cursor = StreamCursor.read([
        dict(state_key="heartbeat", state_value="alive", last_update=NOW),
        dict(state_key="window_agg", state_value=SECOND.isoformat(), last_update=NOW - timedelta(minutes=14)),
    ])
    assert cursor.connection(NOW, 8)["state"] == "running"
    assert cursor.connection(NOW, 8, cursor.select(DAY, 73))["state"] == "review"
    assert cursor.connection(NOW + timedelta(seconds=9), 8)["state"] == "stale"
    view = cursor.connection(NOW + timedelta(seconds=9), 8, FIRST)
    assert view["state"] == "review" and view["live_state"] == "stale"


def test_end_marker_stops_heartbeat_timer_but_does_not_attest_missing_windows():
    end = SECOND.replace(tzinfo=SHANGHAI_TZ) + timedelta(minutes=15)
    done = signal(finish_marker(int(end.timestamp() * 1000), 2))
    for windows in ([], [marker(FIRST)], [marker(SECOND)],
                    [marker(SECOND), marker(SECOND + timedelta(minutes=15))]):
        cursor = StreamCursor.read([done, *windows])
        for seconds, expected in ((9, "pending"), (61, "overdue")):
            conn = cursor.connection(NOW + timedelta(seconds=seconds), 8)
            assert conn["finalization"] == expected
            assert conn["expected_windows"] == 2 and conn["final_windows"] == len(windows)
            assert conn["end_window"] == SECOND.replace(tzinfo=SHANGHAI_TZ).isoformat()
            assert conn["live_state"] == ("running" if windows else "waiting")
            assert "断流" not in conn["message"]
    settled = StreamCursor.read([done, marker(FIRST), marker(SECOND)])
    latest = settled.connection(NOW + timedelta(hours=1), 8, SECOND)
    assert latest["state"] == "completed" and not latest["finalization"]
    assert settled.connection(NOW, 8, FIRST)["state"] == "review"
