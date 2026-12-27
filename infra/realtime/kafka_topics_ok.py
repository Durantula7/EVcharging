#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Fast Kafka topic layout pre-check used by start.ps1 to skip slow containerized kafka-init.

Exit 0 when every required cpw-* topic already exists with at least the target partition count;
exit 1 otherwise (missing/smaller topic or broker unreachable). Uses the lightweight host venv
confluent_kafka AdminClient (~0.2s) instead of spawning several Kafka JVM CLIs (~30s).
"""

from __future__ import annotations

import argparse
import sys

TOPIC_LAYOUT: dict[str, int] = {
    "cpw-vehicle": 6,
    "cpw-power": 6,
    "cpw-window-agg": 6,
    "cpw-alert": 3,
    "cpw-pile": 1,
    "cpw-window-partial": 1,
    "cpw-heartbeat": 1,
}


def topics_ok(bootstrap: str) -> tuple[bool, str]:
    try:
        from confluent_kafka.admin import AdminClient
    except Exception as exc:  # noqa: BLE001
        return False, f"confluent_kafka unavailable: {type(exc).__name__}: {exc}"
    try:
        admin = AdminClient({
            "bootstrap.servers": bootstrap,
            "socket.timeout.ms": 4000,
            # Avoid Windows resolving localhost to ::1 first and failing metadata fetch.
            "broker.address.family": "v4",
        })
        md = admin.list_topics(timeout=4)
    except Exception as exc:  # noqa: BLE001
        return False, f"broker unreachable: {type(exc).__name__}: {exc}"
    bad: list[str] = []
    for topic, want in TOPIC_LAYOUT.items():
        meta = md.topics.get(topic)
        if meta is None or meta.error is not None:
            bad.append(f"{topic}:missing")
        elif len(meta.partitions) < want:
            bad.append(f"{topic}:{len(meta.partitions)}<{want}")
    return (not bad), ("ok" if not bad else "need-init " + ",".join(bad))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bootstrap", default="localhost:9092")
    args = ap.parse_args()
    ok, detail = topics_ok(args.bootstrap)
    print(detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
