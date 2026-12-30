"""Bounded per-window staging. Kafka retains uncommitted rows across restarts."""
from __future__ import annotations

from math import isfinite

from realtime.gen_10s_stream import key_digest


class ReplayWindow:
    def __init__(self):
        self.expected = None
        self.cells = {}
        self.piles = {}

    def add(self, row):
        if row.get("type") == "manifest":
            self.expected = row
        elif "pile_type" in row:
            if row.get("pile_total") is None or not isfinite(float(row["pile_total"])) or float(row["pile_total"]) < 0:
                raise ValueError("无效的在线桩数")
            key = row["grid_id"] + "/" + row["pile_type"]
            if key not in self.piles or self.piles[key]["event_ts"] <= row["event_ts"]:
                self.piles[key] = row
        else:
            fields = {"power": ("charge_load",), "vehicle": ("veh", "chg_veh")}[row["side"]]
            if any(row.get(k) is None or not isfinite(float(row[k])) for k in fields):
                raise ValueError("无效的完整窗口测量值")
            key = (row["side"], row["grid_id"])
            if key in self.cells and self.cells[key] != row:
                raise ValueError("同一运行和窗口出现冲突的网格汇总")
            self.cells[key] = row

    def complete(self, *, include_pile=True):
        expected = self.expected
        if not expected or not self.cells:
            return False
        if any(cell["tick_count"] != expected["ticks"] for cell in self.cells.values()):
            return False
        for side in ("power", "vehicle"):
            if key_digest(gid for kind, gid in self.cells if kind == side) != expected[side]:
                return False
        if include_pile:
            return (key_digest(self.piles) == expected["pile"]
                    and all(p["event_ts"] == expected["pile_event_ts"] for p in self.piles.values()))
        return True


class OffsetTracker:
    """No partition can advance beyond its earliest unfinished batch."""
    def __init__(self):
        self.next_offset = {}
        self.pending = {}

    def record(self, message, batch=None):
        partition = (message.topic(), message.partition())
        self.next_offset[partition] = message.offset() + 1
        if batch is not None:
            self.pending.setdefault(batch, {}).setdefault(partition, message.offset())

    def finish(self, batch):
        self.pending.pop(batch, None)

    def committable(self):
        result = dict(self.next_offset)
        for unfinished in self.pending.values():
            for key, offset in unfinished.items():
                result[key] = min(result[key], offset)
        return result
