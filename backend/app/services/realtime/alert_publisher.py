"""Kafka publisher for ``cpw-alert`` events (Role B: shared by the realtime consumer and FastAPI).

Event producers:
- consumer final-window alert recomputation: ``created`` / ``updated`` / ``deleted`` (key = alert_id)
- API alert acknowledgement: ``acknowledged`` (key = alert_id)
- API rule modification: ``rule_updated`` (key = rule_id), followed by any alert events produced
  by re-evaluating the affected window.

Publishing is best-effort with respect to MySQL: callers persist to MySQL first and treat a
Kafka failure as a logged warning (the local demo keeps running without Kafka).
"""

from __future__ import annotations

import json
import threading
from typing import Any, Iterable

DEFAULT_ALERT_TOPIC = "cpw-alert"


class AlertPublisher:
    """Thread-safe confluent-kafka Producer wrapper that publishes JSON events to ``cpw-alert``.

    Keying by ``alert_id`` keeps all state changes of one alert on the same partition (Kafka
    hashes the key), so subscribers observe the lifecycle in order within a partition.
    """

    def __init__(
        self,
        bootstrap_servers: str,
        topic: str = DEFAULT_ALERT_TOPIC,
        *,
        linger_ms: int = 20,
        flush_timeout: float = 10.0,
    ) -> None:
        try:
            from confluent_kafka import Producer
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("confluent-kafka is required to publish cpw-alert events") from exc

        self.topic = topic
        self.flush_timeout = float(flush_timeout)
        self._lock = threading.Lock()
        self._delivery_errors = 0
        self._producer = Producer({
            "bootstrap.servers": bootstrap_servers,
            "linger.ms": linger_ms,
            "compression.type": "lz4",
            "broker.address.family": "v4",
            "queue.buffering.max.messages": 200000,
            "message.timeout.ms": max(10000, int(self.flush_timeout * 1000)),
        })

    def _on_delivery(self, err: Any, msg: Any) -> None:
        if err is not None:
            self._delivery_errors += 1
            partition = msg.partition() if msg is not None else "?"
            print(
                f"[alert-publisher] delivery failed topic={self.topic} partition={partition}: {err}",
                flush=True,
            )

    def publish(self, events: Iterable[dict[str, Any]]) -> int:
        """Publish events and wait for delivery. Raises RuntimeError on timeout/delivery failure."""
        items = list(events)
        if not items:
            return 0
        with self._lock:
            errors_before = self._delivery_errors
            for ev in items:
                key = str(ev.get("alert_id") or ev.get("rule_id") or "")
                payload = json.dumps(ev, ensure_ascii=False, default=str).encode("utf-8")
                while True:
                    try:
                        self._producer.produce(
                            self.topic,
                            key=key.encode("utf-8"),
                            value=payload,
                            on_delivery=self._on_delivery,
                        )
                        self._producer.poll(0)
                        break
                    except BufferError:
                        self._producer.poll(0.1)
            remaining = self._producer.flush(self.flush_timeout)
            errors = self._delivery_errors - errors_before
        if remaining:
            raise RuntimeError(f"alert topic {self.topic} flush timeout remaining={remaining}")
        if errors:
            raise RuntimeError(f"alert topic {self.topic} delivery failed count={errors}")
        return len(items)

    def close(self) -> None:
        try:
            self._producer.flush(self.flush_timeout)
        except Exception:  # noqa: BLE001
            pass


_default_lock = threading.Lock()
_default_publisher: AlertPublisher | None = None
_default_key: tuple[str, str, float] | None = None


def get_default_publisher() -> AlertPublisher | None:
    """Lazy process-wide publisher for API writes; returns None when publishing is disabled."""
    from app.config import get_settings

    settings = get_settings()
    if not settings.realtime_alert_publish_enabled:
        return None
    key = (
        settings.kafka_bootstrap_servers,
        settings.kafka_topic_alert,
        float(settings.realtime_alert_flush_timeout_sec),
    )
    global _default_publisher, _default_key
    with _default_lock:
        if _default_publisher is None or _default_key != key:
            _default_publisher = AlertPublisher(
                key[0],
                key[1],
                flush_timeout=key[2],
            )
            _default_key = key
        return _default_publisher


def publish_api_events(events: Iterable[dict[str, Any]]) -> int:
    """``alert_sink`` implementation for FastAPI write endpoints (best-effort)."""
    publisher = get_default_publisher()
    if publisher is None:
        return 0
    return publisher.publish(events)
