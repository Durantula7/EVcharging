"""Shared run-aware cursor for the dashboard and the read-only agent.

The replay clock (September) and the host heartbeat clock are unrelated. The
heartbeat topic is ordered and names the active run. Window markers are only
published after the corresponding write, never by a reader.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.schemas.common import SHANGHAI_TZ

StreamStatus = Literal["waiting", "running", "review", "stale", "completed"]
STATE_SQL = """SELECT state_key, state_value, last_update, detail FROM rt_stream_state
    WHERE state_key IN ('heartbeat','window_agg')
       OR state_value=(SELECT state_value FROM rt_stream_state WHERE state_key='heartbeat')"""


def classify_stream_status(age_sec: float | None, stale_threshold_sec: float = 8.0) -> StreamStatus:
    if age_sec is None:
        return "waiting"
    return "running" if age_sec <= stale_threshold_sec else "stale"


def _local(value) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(str(value))
    return dt.astimezone(SHANGHAI_TZ).replace(tzinfo=None) if dt.tzinfo else dt


@dataclass(frozen=True)
class StreamCursor:
    run_id: str | None
    updated: datetime | None
    final: frozenset[datetime]
    partial: frozenset[datetime]
    pile: frozenset[datetime]
    finished: bool
    end_window: datetime | None = None
    expected_windows: int | None = None

    @property
    def closing(self) -> bool:
        return self.end_window is not None and not self.finished

    @classmethod
    def read(cls, rows):
        entries = {r.get("state_key"): r for r in rows}
        hb = entries.get("heartbeat", {})
        run_id = hb.get("state_value")
        if not run_id or run_id == "alive":
            # Unversioned producers never attest to normal completion.
            last = max((_local(r["last_update"]) for r in rows
                        if r.get("state_key") in ("heartbeat", "window_agg") and r.get("last_update")), default=None)
            final = _local(entries.get("window_agg", {}).get("state_value"))
            return cls(None, last, frozenset([final] if final else []), frozenset(), frozenset(), False)
        markers = {"final": set(), "partial": set(), "pile": set()}
        for key, row in entries.items():
            kind, _, stamp = key.partition("/")
            if kind in markers and row.get("state_value") == run_id:
                markers[kind].add(_local(stamp))
        final = frozenset(markers["final"])
        partial = frozenset(markers["partial"]) - final
        # The end signal can overtake the last Flink window on another topic.
        signal, _, stamp = str(hb.get("detail") or "").partition("/")
        stamp, _, expected = stamp.partition("/")
        end_window = _local(stamp) if signal == "finished" else None
        count = int(expected) if end_window and expected else None
        # Runs may contain selected dates/slots. Check their terminal window,
        # not contiguity, and never count a later marker as a missing earlier one.
        finished = (end_window is not None and max(final, default=None) == end_window
                    and (count is None or len(final) == count))
        return cls(run_id, _local(hb.get("last_update")), final, partial, frozenset(markers["pile"]),
                   finished, end_window, count)

    def select(self, day=None, slot=None, *, partial=False):
        if not self.run_id and slot and (day or self.final):
            # Legacy snapshots have one window_agg marker, not a run membership index.
            # This is only the user's requested timestamp. SQL still establishes existence.
            day = day or max(self.final).date().isoformat()
            return datetime.fromisoformat(day) + timedelta(minutes=(int(slot) - 1) * 15)
        windows = self.final | self.partial if partial else self.final
        return max((w for w in windows if (not day or w.date().isoformat() == day)
                    and (not slot or w.hour * 4 + w.minute // 15 + 1 == slot)), default=None)

    def connection(self, now: datetime, threshold: float, selected: datetime | None = None, *,
                   partial=False, closing_timeout: float = 60.0):
        age = max(0., (now - self.updated).total_seconds()) if self.updated else None
        latest = self.select(partial=partial)
        state = classify_stream_status(age, threshold)
        # Producers stop heartbeats after the end marker. Reconciliation has
        # its own deadline, and a late final may still complete the same run.
        finalization = None
        if self.closing:
            finalization = "overdue" if age is None or age > closing_timeout else "pending"
            state = "running" if latest else "waiting"
        elif self.run_id and not latest:
            state = "waiting"
        elif self.finished:
            state = "completed"
        live_state = state
        if selected and latest and selected < latest:
            state = "review"
        message = {
            "waiting": "等待数据", "running": "实时流", "review": "回看",
            "completed": "回放已结束", "stale": f"断流，超过 {threshold:g} 秒未收到心跳，保留最后窗口",
        }[state]
        if finalization:
            message = "收尾核对超时，窗口尚未到齐" if finalization == "overdue" else "正在核对末窗"
        return dict(state=state, live_state=live_state, run_id=self.run_id, message=message,
                    finalization=finalization, expected_windows=self.expected_windows,
                    final_windows=len(self.final) if self.end_window else None,
                    end_window=self.end_window.replace(tzinfo=SHANGHAI_TZ).isoformat() if self.end_window else None,
                    last_update=self.updated.replace(tzinfo=SHANGHAI_TZ).isoformat() if self.updated else None,
                    stale_seconds=round(age, 1) if age is not None else None)


def finish_marker(end_ms: int, window_count: int | None = None) -> str:
    last = datetime.fromtimestamp(end_ms / 1000, SHANGHAI_TZ) - timedelta(minutes=15)
    return "finished/" + last.replace(tzinfo=None).isoformat() + (f"/{window_count}" if window_count else "")
