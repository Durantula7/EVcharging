"""Realtime consumer (Role B): cpw-window-agg + cpw-heartbeat -> MySQL rt_grid_15min / rt_alert.

Run from repo root (venv, confluent-kafka installed):
    .\\.venv\\Scripts\\python.exe infra\\realtime\\consume_window_agg.py --bootstrap localhost:9092

Behaviour (v1.2 §6.2):
- Aggregates Flink output rows by (window_start, window_end); when the topic is idle for
  `--flush-idle` seconds, writes the completed window idempotently to rt_grid_15min
  (5,000 piled-grid skeleton), recomputes alerts, and commits Kafka offsets.
- Tagged runs publish a complete window only after matching the source key manifests
  and tick counts. Each partition stops committing at its first unfinished batch.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.services.realtime import RealtimeService  # noqa: E402
from infra.realtime.replay_window import OffsetTracker, ReplayWindow  # noqa: E402

SH_TZ = timezone(timedelta(hours=8))


def parse_flink_ts(value: str) -> datetime:
    s = str(value).strip()
    if s.endswith("Z"):
        dt = datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc)
        return dt.astimezone(SH_TZ).replace(tzinfo=None)
    return datetime.fromisoformat(s.replace("T", " "))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bootstrap", default="localhost:9092")
    ap.add_argument("--group-id", default="cpw-window-agg-consumer")
    ap.add_argument("--agg-topic", default="cpw-window-agg")
    ap.add_argument("--heartbeat-topic", default="cpw-heartbeat")
    ap.add_argument("--flush-idle", type=float, default=1.5, help="聚合主题空闲多少秒后落库已完成窗口")
    ap.add_argument("--pile-topic", default="cpw-pile", help="桩侧 10 秒长表 topic（在线桩统计）")
    ap.add_argument("--no-pile", action="store_true", help="不订阅桩侧 cpw-pile 主题")
    ap.add_argument("--partial-topic", default="cpw-window-partial", help="Flink CUMULATE 未关窗部分聚合 topic")
    ap.add_argument("--no-partial", action="store_true", help="不订阅 provisional 部分聚合主题")
    ap.add_argument("--no-heartbeat", action="store_true", help="不订阅心跳主题")
    ap.add_argument("--alert-topic", default="cpw-alert", help="告警输出 topic（窗口关闭重算后发布 created/updated/deleted）")
    ap.add_argument("--no-alert-produce", action="store_true", help="不向 cpw-alert 发布告警事件（仅写 MySQL rt_alert）")
    ap.add_argument(
        "--offset-reset",
        choices=("earliest", "latest"),
        default="earliest",
        help="新消费组无已提交 offset 时的起始位置；现场实时演示用 latest 跳过历史积压",
    )
    ap.add_argument(
        "--idle-exit",
        type=float,
        default=0.0,
        help="测试用：连续 N 秒没有任何消息（且无待落库窗口）后自动退出；0 表示常驻运行（默认）",
    )
    ap.add_argument(
        "--stop-file",
        default="",
        help="优雅停止标记文件路径：start.ps1 重置回放前创建该文件，消费者退出循环并 close() 离开消费组；空=不启用",
    )
    args = ap.parse_args()

    try:
        from confluent_kafka import Consumer, KafkaError, TopicPartition
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("需要 confluent-kafka：pip install confluent-kafka") from exc

    topics = (
        [args.agg_topic]
        + ([] if args.no_heartbeat else [args.heartbeat_topic])
        + ([] if args.no_pile else [args.pile_topic])
        + ([] if args.no_partial else [args.partial_topic])
    )
    consumer = Consumer({
        "bootstrap.servers": args.bootstrap,
        "group.id": args.group_id,
        "auto.offset.reset": args.offset_reset,
        "enable.auto.commit": False,
        "max.poll.interval.ms": 600000,
        # Kafka EXTERNAL advertised listener is localhost:9092; force IPv4 so Windows
        # does not fail on ::1 before falling back (seen in librdkafka logs).
        "broker.address.family": "v4",
    })
    consumer.subscribe(topics)
    alert_publisher = None
    publish_alerts = None
    if not args.no_alert_produce:
        from app.services.realtime.alert_publisher import AlertPublisher

        alert_publisher = AlertPublisher(args.bootstrap, args.alert_topic, flush_timeout=10.0)
        publish_alerts = alert_publisher.publish

    service = RealtimeService(alert_sink=publish_alerts)
    cursor = None if args.no_heartbeat else service.cursor()
    active_run = cursor.run_id if cursor else None
    published = set(cursor.final) if active_run else set()
    staged: dict[tuple[str, datetime], ReplayWindow] = {}
    offsets = OffsetTracker()
    next_check = 0.
    print(f"[consumer] subscribed={topics} bootstrap={args.bootstrap} group={args.group_id}"
          f" alerts={'off' if args.no_alert_produce else args.alert_topic}", flush=True)

    buffer: dict[tuple[datetime, datetime], list[dict]] = {}
    pile_buffer: dict[tuple[datetime, datetime], list[dict]] = {}
    # latest cumulative partial values per (window_start, full_window_end) -> grid_id -> side entries
    partial_latest: dict[tuple[datetime, datetime], dict[str, dict]] = {}
    last_agg_msg = 0.0
    last_pile_msg = 0.0
    last_partial_msg = 0.0
    last_status = 0.0
    last_activity = time.time()
    processed_windows = 0
    processed_piles = 0
    processed_partials = 0
    try:
        while True:
            if args.stop_file and os.path.exists(args.stop_file):
                print(f"[consumer] stop file detected ({args.stop_file}); leaving group and exiting gracefully", flush=True)
                break
            msg = consumer.poll(0.5)
            now = time.time()
            if msg is not None:
                if msg.error():
                    if msg.error().code() != KafkaError._PARTITION_EOF:
                        print(f"[consumer] error: {msg.error()}", flush=True)
                else:
                    last_activity = now
                    topic = msg.topic()
                    offsets.record(msg)
                    try:
                        payload = json.loads(msg.value().decode("utf-8"))
                    except Exception as exc:  # noqa: BLE001
                        print(f"[consumer] bad json on {topic}: {exc}", flush=True)
                        raise
                    if payload is not None:
                        incoming = payload.get("run_id")
                        manifest = payload.get("type") == "manifest"
                        if not args.no_heartbeat and active_run and (not incoming or incoming < active_run):
                            pass  # Old or untagged records cannot reactivate a previous run.
                        elif topic == args.heartbeat_topic and not manifest:
                            try:
                                service.touch_heartbeat(
                                    str(payload.get("type", "heartbeat")), run_id=payload.get("run_id"),
                                    event_ts=payload.get("event_ts"), last_end_ms=payload.get("last_end_ms"),
                                    window_count=payload.get("window_count"),
                                )
                                if active_run != incoming:
                                    current = service.cursor()
                                    if current.run_id != active_run:
                                        active_run = current.run_id
                                        published = set(current.final)
                                        buffer.clear()
                                        pile_buffer.clear()
                                        partial_latest.clear()
                                        for key in list(staged):
                                            if not active_run or key[0] < active_run:
                                                del staged[key]
                                                offsets.finish(key)
                            except Exception as exc:  # noqa: BLE001
                                print(f"[consumer] heartbeat db error: {exc}", flush=True)
                                raise
                        elif (incoming and not args.no_heartbeat and
                              (manifest or topic == args.agg_topic or topic == args.pile_topic)):
                            # Different Kafka topics can arrive before the start signal.
                            # Hold them under the producer's ID until that run is active.
                            if topic == args.pile_topic:
                                dt = datetime.fromtimestamp(int(payload["event_ts"]) / 1000, SH_TZ).replace(tzinfo=None)
                                ws = dt.replace(minute=dt.minute // 15 * 15, second=0, microsecond=0)
                            else:
                                ws = parse_flink_ts(payload["window_start"])
                            if incoming != active_run or ws not in published:
                                key = (incoming, ws)
                                offsets.record(msg, key)
                                if key not in staged:
                                    staged[key] = ReplayWindow()
                                staged[key].add(payload)
                        elif topic == args.agg_topic:
                            try:
                                ws = parse_flink_ts(payload["window_start"])
                                we = parse_flink_ts(payload["window_end"])
                                buffer.setdefault((ws, we), []).append(payload)
                                last_agg_msg = now
                            except Exception as exc:  # noqa: BLE001
                                print(f"[consumer] bad agg row: {exc} payload={payload}", flush=True)
                                raise
                        elif topic == args.pile_topic:
                            try:
                                ts_ms = int(payload["event_ts"])
                                dt = datetime.fromtimestamp(ts_ms / 1000.0, SH_TZ).replace(tzinfo=None)
                                ws = dt.replace(minute=(dt.minute // 15) * 15, second=0, microsecond=0)
                                we = ws + timedelta(minutes=15)
                                pile_buffer.setdefault((ws, we), []).append(payload)
                                last_pile_msg = now
                            except Exception as exc:  # noqa: BLE001
                                print(f"[consumer] bad pile row: {exc} payload={payload}", flush=True)
                                raise
                        elif topic == args.partial_topic and (args.no_heartbeat or incoming == active_run):
                            try:
                                ws = parse_flink_ts(payload["window_start"])
                                step_end = parse_flink_ts(payload["window_end"])
                                full_we = ws + timedelta(minutes=15)
                                gid = str(payload.get("grid_id") or "")
                                side = str(payload.get("side") or "").lower()
                                if gid and side in ("power", "vehicle"):
                                    ent = partial_latest.setdefault((ws, full_we), {}).setdefault(gid, {})
                                    if side == "power":
                                        val = payload.get("charge_load")
                                        prev = ent.get("power")
                                        if prev is None or step_end >= prev[0]:
                                            ent["power"] = (step_end, float(val) if val is not None else None)
                                    else:
                                        veh = payload.get("veh")
                                        chg = payload.get("chg_veh")
                                        prev = ent.get("vehicle")
                                        if prev is None or step_end >= prev[0]:
                                            ent["vehicle"] = (
                                                step_end,
                                                float(veh) if veh is not None else 0.0,
                                                float(chg) if chg is not None else 0.0,
                                            )
                                    last_partial_msg = now
                            except Exception as exc:  # noqa: BLE001
                                print(f"[consumer] bad partial row: {exc} payload={payload}", flush=True)
                                raise
            flushed = False
            if staged and now >= next_check:
                next_check = now + max(.25, args.flush_idle)
                for key, window in list(staged.items()):
                    run_id, ws = key
                    if run_id != active_run or not window.complete(include_pile=not args.no_pile):
                        continue
                    stats = service.publish_window(ws, ws + timedelta(minutes=15), list(window.cells.values()),
                                                   list(window.piles.values()), run_id)
                    published.add(ws)
                    del staged[key]
                    offsets.finish(key)
                    processed_windows += 1
                    processed_piles += int(bool(window.piles))
                    flushed = True
                    print(f"[consumer] verified {run_id} window {ws} {stats}", flush=True)
            if buffer and (now - last_agg_msg) >= args.flush_idle:
                for (ws, we), rows in list(buffer.items()):
                    t0 = time.time()
                    try:
                        stats = service.publish_window(ws, we, rows, [], active_run)
                        print(f"[consumer] window {ws} -> {we} rows={len(rows)} {stats} elapsed={time.time()-t0:.1f}s", flush=True)
                        processed_windows += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"[consumer] process window {ws} failed: {type(exc).__name__}: {exc}", flush=True)
                        raise
                buffer.clear()
                flushed = True
            if pile_buffer and (now - last_pile_msg) >= args.flush_idle:
                for (ws, we), rows in list(pile_buffer.items()):
                    t0 = time.time()
                    try:
                        stats = service.process_pile_rows(ws, we, rows, run_id=active_run)
                        print(f"[consumer] pile window {ws} rows={len(rows)} {stats} elapsed={time.time()-t0:.1f}s", flush=True)
                        processed_piles += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"[consumer] process pile window {ws} failed: {type(exc).__name__}: {exc}", flush=True)
                        raise
                pile_buffer.clear()
                flushed = True
            if partial_latest and (now - last_partial_msg) >= args.flush_idle:
                for (ws, we), grids in list(partial_latest.items()):
                    rows: list[dict] = []
                    for gid, ent in grids.items():
                        if "power" in ent and ent["power"][1] is not None:
                            rows.append({"side": "power", "grid_id": gid, "charge_load": ent["power"][1]})
                        if "vehicle" in ent:
                            rows.append({
                                "side": "vehicle", "grid_id": gid,
                                "veh": ent["vehicle"][1], "chg_veh": ent["vehicle"][2],
                            })
                    t0 = time.time()
                    try:
                        stats = service.process_partial_rows(ws, we, rows, run_id=active_run)
                        print(f"[consumer] partial window {ws} grids={len(grids)} rows={len(rows)} {stats} elapsed={time.time()-t0:.1f}s", flush=True)
                        processed_partials += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"[consumer] process partial window {ws} failed: {type(exc).__name__}: {exc}", flush=True)
                        raise
                partial_latest.clear()
                flushed = True
            if flushed:
                last_activity = time.time()
            if flushed or now - last_status >= 5.0:
                if not buffer and not pile_buffer and not partial_latest:
                    progress = offsets.committable()
                    if progress:
                        consumer.commit(offsets=[TopicPartition(t, p, o) for (t, p), o in progress.items()],
                                        asynchronous=False)
                last_status = now
            else:
                # Test/one-shot mode: exit after N seconds without any message and no pending buffer.
                if (
                    args.idle_exit > 0 and not buffer and not pile_buffer and not partial_latest
                    and (now - last_activity) >= args.idle_exit
                ):
                    if staged:
                        raise RuntimeError(f"仍有 {len(staged)} 个窗口没有通过来源与步数对账，保留偏移供重试。")
                    print(
                        f"[consumer] idle for {args.idle_exit:.1f}s (no messages, pending=0); "
                        f"processed_windows={processed_windows}, processed_piles={processed_piles}, "
                        f"processed_partials={processed_partials}, exiting.",
                        flush=True,
                    )
                    break
    except KeyboardInterrupt:
        print("[consumer] stopping...", flush=True)
    finally:
        consumer.close()
        if alert_publisher is not None:
            alert_publisher.close()


if __name__ == "__main__":
    main()
