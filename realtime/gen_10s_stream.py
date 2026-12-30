#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""10 秒实时流生成器：读取 01-数据 的 15 分钟明细，实时按节拍展开并写入 Kafka。

三条流（默认 vehicle、power；pile 需显式指定 --only，或 --only all）：
  cpw-vehicle 车侧：6 种车型合并为“全部车型”，num_vehicle / num_vehicle_c = 15 分钟合计 ÷ 节拍数，avg_soc 按车辆数加权
  cpw-power   网侧：charge_load / station_load / pv_gen 在该时段各节拍保持不变（等于 15 分钟值）
  cpw-pile    桩侧：12 种桩型展开为长表消息（pile_type / pile_total / pile_occupied / pile_free / pile_power / swap_orders）

用法：
  python gen_10s_stream.py --dry-run --slots 69 --only vehicle,power,pile        # 离线自检（不连 Kafka）
  python gen_10s_stream.py --slots 69 --only vehicle,power --rate 20000           # 写 Kafka：slot 69 车/网两流
  python gen_10s_stream.py --slots 69 --only vehicle,power,pile --rate 20000      # 含桩侧
  python gen_10s_stream.py --dt all --slots all --only power --rate 50000         # 7 天全网侧
  python gen_10s_stream.py --interval 5 --slots 69,70 --only all                  # 改 5 秒节拍
  python gen_10s_stream.py --slots 69 --only vehicle,power --realtime             # 按真实节拍（每 10 秒一批）
  python gen_10s_stream.py --slots 1-96 --only vehicle,power,pile --slot-seconds 10 # 压缩回放：每 15 分钟时段 10 秒墙钟（×90），6 个事件节拍/时段，桩侧每时段 1 次
依赖：写 Kafka 需 confluent-kafka 或 kafka-python；--dry-run 不需要。
"""
import argparse, csv, json, os, sys, time
from hashlib import sha256
import uuid
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
PILE_TYPES = ["v2g_30", "v2g_60", "v2g_120", "v2g_inf", "ac", "dc_30", "dc_60", "dc_120",
              "dc_250", "dc_480", "dc_1k", "dc_inf"]
HERE = os.path.dirname(os.path.abspath(__file__))


def key_digest(keys):
    """Compare source-side keys before filling missing grids in the serving table."""
    return sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()


def sentinel_payload(stream, sentinel_ts):
    """Control event broadcast at replay end: advances the watermark, never aggregated."""
    if stream == "vehicle":
        return json.dumps({
            "event_ts": sentinel_ts, "grid_id": "__sentinel__",
            "vehicle_type": "__control__", "num_vehicle": 0.0, "num_vehicle_c": 0.0,
            "avg_soc": 0.0, "is_control": True,
        }, separators=(",", ":")).encode("utf-8")
    return json.dumps({
        "event_ts": sentinel_ts, "grid_id": "__sentinel__",
        "charge_load": 0.0, "station_load": 0.0, "pv_gen": 0.0, "is_control": True,
    }, separators=(",", ":")).encode("utf-8")


def broadcast_sentinels(send_part, flush, topic_partitions, topics, sentinel_ts, grace_ms=31000):
    """Send one is_control event to every partition of each topic (Flink min-watermark needs all)."""
    sentinels = 0
    for stream, topic in topics:
        payload = sentinel_payload(stream, sentinel_ts)
        parts = topic_partitions(topic)
        for p in parts:
            send_part(topic, p, "__sentinel__", payload)
            sentinels += 1
        print("sentinel -> %s partitions=%s event_ts=%d (last window end + %dms)" % (
            topic, parts, sentinel_ts, int(grace_ms)), flush=True)
    flush()
    return sentinels


def parse_slots(s):
    s = s.strip()
    if s.lower() == "all":
        return list(range(1, 97))
    out = []
    for p in s.split(","):
        if "-" in p:
            a, b = p.split("-"); out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(p))
    return sorted(set(out))


def fmt(x, nd=6):
    v = round(float(x), nd)
    return str(int(v)) if v == int(v) else str(v)


def resolve_ods_csv(data_dir, domain, dt, filename):
    """兼容单层 dt=YYYYMMDD/ 与双层嵌套 dt=YYYYMMDD/dt=YYYYMMDD/ 目录结构。"""
    part = "dt=" + dt
    candidates = (
        os.path.join(data_dir, "ods", domain, part, filename),
        os.path.join(data_dir, "ods", domain, part, part, filename),
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError("未找到 %s/%s 数据文件，已探测：%s" % (domain, dt, " ; ".join(candidates)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.normpath(os.path.join(HERE, "..", "01-数据")))
    ap.add_argument("--dt", default="20260907", help="yyyymmdd，或 all，或逗号分隔多个日期")
    ap.add_argument("--slots", default="69", help="69 / 69,70 / 69-72 / all")
    ap.add_argument("--interval", type=int, default=10, help="节拍秒数（默认 10；须整除 900，如 5/10/15/30/60）")
    ap.add_argument("--only", default="vehicle,power", help="vehicle,power,pile 任意组合，或 all")
    ap.add_argument("--all-grids", action="store_true", help="不过滤有桩网格（默认仅 5,000 个有桩网格）")
    ap.add_argument("--rate", type=float, default=None, help="发送速率（条/秒，0 不限速；默认：非压缩 10000，压缩回放 0 不限速）")
    ap.add_argument("--realtime", action="store_true", help="按真实节拍发送（每 interval 秒一批），忽略 --rate")
    ap.add_argument(
        "--slot-seconds", type=float, default=0.0,
        help="压缩回放：每个 15 分钟业务时段占用的墙钟秒数（如 10=×90）；0 关闭压缩，沿用 --realtime/--rate",
    )
    ap.add_argument(
        "--compact-ticks", type=int, default=6,
        help="压缩回放时每时段的事件节拍数（须整除 900，默认 6=150 秒事件间隔）；仅 --slot-seconds>0 生效",
    )
    ap.add_argument("--bootstrap", default="localhost:9092")
    ap.add_argument("--topic-vehicle", default="cpw-vehicle")
    ap.add_argument("--topic-power", default="cpw-power")
    ap.add_argument("--topic-pile", default="cpw-pile")
    ap.add_argument("--heartbeat-topic", default="cpw-heartbeat", help="每心跳间隔发送活动信号的主题（空字符串或 --no-heartbeat 关闭）")
    ap.add_argument("--heartbeat-interval", type=float, default=2.0, help="心跳间隔秒数（默认 2s）")
    ap.add_argument("--no-heartbeat", action="store_true", help="不发送活动心跳信号")
    ap.add_argument("--pile-include-zero", action="store_true", help="桩侧全零桩型也发送（默认跳过）")
    ap.add_argument("--dry-run", action="store_true", help="不写 Kafka，只打印样例与计数")
    ap.add_argument("--max-ticks", type=int, default=1, help="dry-run 时每个时段最多展开的节拍数")
    ap.add_argument("--limit-ticks", type=int, default=0, help="实际发送时每个时段最多发送的节拍数（0=全部；调试/验证可设 1）")
    ap.add_argument("--no-sentinel", action="store_true", help="回放结束时不发送控制哨兵（默认发送；用于推进水位线关闭最后一个窗口）")
    ap.add_argument("--sentinel-grace-ms", type=int, default=31000, help="哨兵 event_ts = 最后窗口结束 + 该毫秒数（默认 31000，超过 30s 水位线宽限）")
    a = ap.parse_args()

    if 900 % a.interval:
        raise SystemExit("--interval 必须整除 900（可选 5/10/15/30/60/90/180/300/450/900）")
    if a.slot_seconds < 0:
        raise SystemExit("--slot-seconds 不能为负数（0=关闭压缩）")
    compressed = a.slot_seconds > 0
    if compressed:
        if a.compact_ticks < 1 or a.compact_ticks > 900 or 900 % a.compact_ticks:
            raise SystemExit("--compact-ticks 必须为 900 的正约数（如 6/10/15/30/45/90）")
        event_interval = 900 // a.compact_ticks
        ticks = a.compact_ticks
        wall_tick = a.slot_seconds / a.compact_ticks
    else:
        event_interval = a.interval
        ticks = 900 // a.interval
        wall_tick = float(a.interval) if a.realtime else 0.0
    rate_limit = a.rate if a.rate is not None else (0.0 if compressed else 10000.0)
    only = set(x.strip() for x in a.only.split(","))
    if "all" in only:
        only = {"vehicle", "power", "pile"}
    bad = only - {"vehicle", "power", "pile"}
    if bad:
        raise SystemExit("--only 不支持：%s" % ",".join(sorted(bad)))
    if not only:
        raise SystemExit("--only 为空")
    dts = [f"2026090{d}" for d in range(1, 8)] if a.dt.lower() == "all" else [x.strip() for x in a.dt.split(",")]
    slots = parse_slots(a.slots)
    slot_set = set(slots)

    pile_grids = None
    if not a.all_grids:
        prof = os.path.join(a.data, "dim", "grid_pile_profile.csv")
        pile_grids = set()
        with open(prof, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                pile_grids.add(r["grid_id"])
    mode = "compressed" if compressed else ("realtime" if a.realtime else "rate")
    print("data=%s dt=%s slots=%s mode=%s interval=%ds ticks/slot=%d only=%s grids=%s" % (
        a.data, a.dt, (str(len(slots)) + " slots" if len(slots) > 3 else a.slots), mode,
        event_interval, ticks, ",".join(sorted(only)),
        ("all" if a.all_grids else "%d pile grids" % len(pile_grids))), flush=True)
    if compressed:
        print("compressed replay: slot_seconds=%ss (x%.1f wall speed) event_interval=%ds ticks=%d wall_tick=%.3fs pile=once-per-slot" % (
            a.slot_seconds, 900.0 / a.slot_seconds, event_interval, ticks, wall_tick), flush=True)

    prod = None
    kind = None
    sleep_drain = time.sleep
    if not a.dry_run:
        try:
            from confluent_kafka import Producer
            kind = "confluent"
        except Exception:
            try:
                from kafka import KafkaProducer
                kind = "kafka-python"
            except Exception:
                raise SystemExit("写 Kafka 需安装 confluent-kafka 或 kafka-python；离线自检请加 --dry-run")
        if kind == "confluent":
            prod = Producer({
                "bootstrap.servers": a.bootstrap, "linger.ms": 20, "compression.type": "lz4",
                "broker.address.family": "v4",
                # A 10s tick can carry ~28k events (vehicle+power+pile); the 100k default message queue
                # overflowed with BufferError when the broker lagged. Use a large queue + back-pressure poll.
                "queue.buffering.max.messages": 1000000,
                "queue.buffering.max.kbytes": 1048576,
                "message.timeout.ms": 120000,
            })
            def _produce(topic, key, val, partition=None):
                while True:
                    try:
                        if partition is None:
                            prod.produce(topic, key=key.encode(), value=val)
                        else:
                            prod.produce(topic, partition=partition, key=key.encode(), value=val)
                        return
                    except BufferError:
                        prod.poll(0.2)
            def send(topic, key, val): _produce(topic, key, val); prod.poll(0)
            def send_part(topic, partition, key, val):
                _produce(topic, key, val, partition=partition); prod.poll(0)
            def sleep_drain(seconds):
                deadline = time.time() + max(0.0, seconds)
                while True:
                    rem = deadline - time.time()
                    if rem <= 0:
                        break
                    prod.poll(min(0.05, rem))
            def topic_partitions(topic):
                try:
                    md = prod.list_topics(topic, timeout=5)
                    tp = md.topics.get(topic)
                    if tp and tp.partitions:
                        return sorted(tp.partitions.keys())
                except Exception:
                    pass
                return [0]
            def flush():
                if prod.flush(30):
                    raise RuntimeError("Kafka 消息未全部发送，停止发布回放完成信号")
        else:
            from kafka import KafkaProducer
            prod = KafkaProducer(bootstrap_servers=a.bootstrap, acks=1, compression_type="gzip", linger_ms=20)
            def send(topic, key, val): prod.send(topic, key=key.encode(), value=val)
            def send_part(topic, partition, key, val):
                prod.send(topic, key=key.encode(), value=val, partition=partition)
            def topic_partitions(topic):
                try:
                    ps = prod.partitions_for(topic)
                    if ps:
                        return sorted(ps)
                except Exception:
                    pass
                return [0]
            def flush(): prod.flush()

    sample = {"vehicle": [], "power": [], "pile": []}
    total = {"vehicle": 0, "power": 0, "pile": 0}
    sent = 0
    tick_g = 0
    pace_t0 = None
    max_window_end_ms = 0
    t0 = time.time()
    hb_last = [0.0]
    hb_enabled = ((not a.no_heartbeat) and bool(a.heartbeat_topic) and a.heartbeat_interval > 0
                  and bool({"power", "vehicle"} & only))
    run_id = f"{int(t0 * 1000)}-{uuid.uuid4().hex}" if hb_enabled else None
    pile_mult = 1 if compressed else ticks

    def send_heartbeat(signal="heartbeat"):
        """Send a heartbeat if due; safe to call inside tick sends and wall-clock waits."""
        if a.dry_run or not hb_enabled:
            return
        now_hb = time.time()
        if signal != "heartbeat" or now_hb - hb_last[0] >= a.heartbeat_interval:
            hb_payload = json.dumps(dict(event_ts=int(now_hb * 1000), type=signal, run_id=run_id,
                                         last_end_ms=max_window_end_ms, window_count=len(set(slots))*len(set(dts)))).encode("utf-8")
            send(a.heartbeat_topic, "heartbeat", hb_payload)
            hb_last[0] = now_hb

    def wait_until(deadline):
        """Wait until deadline, polling the producer and keeping heartbeats alive every ~2s."""
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                break
            send_heartbeat()
            sleep_drain(min(0.1, rem))

    if not a.dry_run and hb_enabled:
        send_heartbeat("started")
        flush()
    for dt in dts:
        day = datetime.strptime(dt, "%Y%m%d").replace(tzinfo=TZ)
        if slots:
            max_window_end_ms = max(
                max_window_end_ms,
                int((day + timedelta(minutes=15 * max(slots))).timestamp() * 1000),
            )
        # ---------- load one day ----------
        # csv.reader + positional columns is ~4-6x faster than DictReader over the 8M-row ODS files;
        # this keeps startup for the compressed demo replay to seconds rather than minutes.
        power = {}   # slot -> list of (grid, suffix without event_ts)
        vehicle = {} # slot -> list of (grid, suffix without event_ts)
        pile = {}    # slot -> list of (grid, suffix without event_ts)
        if "power" in only:
            p = resolve_ods_csv(a.data, "power", dt, "power_15min.csv")
            with open(p, encoding="utf-8-sig", newline="") as f:
                rd = csv.reader(f)
                ix = {name: i for i, name in enumerate(next(rd))}
                si, gi = ix["slot"], ix["grid_id"]
                li, sti, pvi = ix["charge_load"], ix["station_load"], ix["pv_gen"]
                for r in rd:
                    slot = int(r[si])
                    if slot not in slot_set: continue
                    g = r[gi]
                    if pile_grids is not None and g not in pile_grids: continue
                    power.setdefault(slot, []).append((g, '"grid_id":"%s","charge_load":%s,"station_load":%s,"pv_gen":%s}' % (
                        g, fmt(r[li], 3), fmt(r[sti], 3), fmt(r[pvi], 3))))
        if "vehicle" in only:
            p = resolve_ods_csv(a.data, "vehicle", dt, "vehicle_15min.csv")
            agg = {}
            seen = set()  # v1.2: dedupe by (start_time_15min, grid_id, vehicle_type), keep first row
            dup_skipped = 0
            with open(p, encoding="utf-8-sig", newline="") as f:
                rd = csv.reader(f)
                ix = {name: i for i, name in enumerate(next(rd))}
                tsi, gi = ix["start_time_15min"], ix["grid_id"]
                vti, nvi = ix["vehicle_type"], ix["num_vehicle"]
                nci, soci = ix["num_vehicle_c"], ix["avg_soc"]
                for r in rd:
                    raw_ts = r[tsi]
                    # raw_ts is "YYYY-MM-DD HH:MM" in Asia/Shanghai; avoid datetime.strptime per row.
                    slot = int(raw_ts[11:13]) * 4 + int(raw_ts[14:16]) // 15 + 1
                    if slot not in slot_set: continue
                    g = r[gi]
                    if pile_grids is not None and g not in pile_grids: continue
                    dedup_key = (raw_ts, g, r[vti])
                    if dedup_key in seen:
                        dup_skipped += 1
                        continue
                    seen.add(dedup_key)
                    nv = float(r[nvi] or 0); nc = float(r[nci] or 0); soc = float(r[soci] or 0)
                    x = agg.setdefault((slot, g), [0.0, 0.0, 0.0]); x[0] += nv; x[1] += nc; x[2] += soc * nv
            if dup_skipped:
                print("dt=%s vehicle duplicate rows skipped=%d" % (dt, dup_skipped), flush=True)
            for (slot, g), (nv, nc, socw) in agg.items():
                soc = fmt(socw / nv, 4) if nv > 0 else "0.0"
                # Keep 9 decimals per tick: 90 ticks × 5,000 grids at 6 decimals can drift ~0.03
                # vehicles on the window SUM; 9 decimals keeps the final SUM exact to <0.001
                # while matching offline dws_panel after final rounding ("均分后保留精度，最终汇总再舍入").
                vehicle.setdefault(slot, []).append((g, '"grid_id":"%s","vehicle_type":"全部车型","num_vehicle":%s,"num_vehicle_c":%s,"avg_soc":%s}' % (
                    g, fmt(nv / ticks, 9), fmt(nc / ticks, 9), soc)))
        if "pile" in only:
            p = resolve_ods_csv(a.data, "pile", dt, "charge_15min.csv")
            with open(p, encoding="utf-8-sig", newline="") as f:
                rd = csv.reader(f)
                ix = {name: i for i, name in enumerate(next(rd))}
                si, gi = ix["slot"], ix["grid_id"]
                swi = ix.get("swap_orders")
                cols = [(pt, ix[pt + "_t"], ix[pt + "_o"], ix[pt + "_f"], ix[pt + "_p"]) for pt in PILE_TYPES]
                for r in rd:
                    slot = int(r[si])
                    if slot not in slot_set: continue
                    g = r[gi]
                    if pile_grids is not None and g not in pile_grids: continue
                    sw = fmt(r[swi], 3) if swi is not None else "0"
                    arr = []
                    for pt, ti, oi, fi, pi in cols:
                        t = int(float(r[ti] or 0)); o = float(r[oi] or 0)
                        fr = float(r[fi] or 0); pw = float(r[pi] or 0)
                        if not a.pile_include_zero and t == 0 and o == 0 and fr == 0 and pw == 0:
                            continue
                        arr.append((g, '"grid_id":"%s","pile_type":"%s","pile_total":%d,"pile_occupied":%s,"pile_free":%s,"pile_power":%s,"swap_orders":%s}' % (
                            g, pt, t, fmt(o, 3), fmt(fr, 3), fmt(pw, 3), sw)))
                    if arr: pile.setdefault(slot, []).extend(arr)

        for slot in slots:
            start = day + timedelta(minutes=15 * (slot - 1))
            pl = power.get(slot, []) if "power" in only else []
            vl = vehicle.get(slot, []) if "vehicle" in only else []
            il = pile.get(slot, []) if "pile" in only else []
            n_t = ticks if not a.dry_run else min(ticks, a.max_ticks)
            if not a.dry_run and a.limit_ticks > 0:
                n_t = min(n_t, a.limit_ticks)
            if hb_enabled and not a.dry_run:
                pile_keys = (g + "/" + json.loads("{" + suffix)["pile_type"] for g, suffix in il)
                expected = dict(
                    type="manifest", run_id=run_id, window_start=start.replace(tzinfo=None).isoformat(),
                    power=key_digest(g for g, _ in pl), vehicle=key_digest(g for g, _ in vl),
                    pile=key_digest(pile_keys), ticks=ticks,
                    pile_event_ts=int(start.timestamp() * 1000) + (pile_mult - 1) * event_interval * 1000,
                )
                send(a.heartbeat_topic, "heartbeat", json.dumps(expected).encode("utf-8"))
            total["vehicle"] += len(vl) * ticks
            total["power"] += len(pl) * ticks
            total["pile"] += len(il) * pile_mult
            print("slot %d %s: grids vehicle=%d power=%d ; msgs/tick vehicle=%d power=%d pile=%d ; msgs/slot vehicle=%d power=%d pile=%d" % (
                slot, start.strftime("%F %T"), len(vl), len(pl), len(vl), len(pl), len(il),
                len(vl) * ticks, len(pl) * ticks, len(il) * pile_mult), flush=True)
            for k in range(n_t):
                ts = int((start + timedelta(seconds=k * event_interval)).timestamp() * 1000)
                pre = '{"event_ts":%d,' % ts
                if run_id:
                    pre += '"run_id":"%s",' % run_id
                for sname, lst, topic in (("vehicle", vl, a.topic_vehicle), ("power", pl, a.topic_power), ("pile", il, a.topic_pile)):
                    if compressed and sname == "pile" and k > 0:
                        # Pile side is a last-value-per-window snapshot in the consumer: once per slot is enough.
                        continue
                    for g, suf in lst:
                        line = pre + suf
                        if a.dry_run:
                            if len(sample[sname]) < 3: sample[sname].append(line)
                        else:
                            send(topic, g, line.encode("utf-8"))
                            sent += 1
                            send_heartbeat()
                            if rate_limit > 0:
                                wait = t0 + sent / rate_limit - time.time()
                                if wait > 0: wait_until(time.time() + wait)
                if wall_tick > 0 and not a.dry_run:
                    tick_g += 1
                    now = time.time()
                    if pace_t0 is None:
                        pace_t0 = now
                    target = pace_t0 + tick_g * wall_tick
                    if target <= now:
                        # Behind schedule (e.g. the first tick of a slot transmits the whole pile
                        # snapshot): rebase instead of firing the remaining ticks back-to-back.
                        # Bursty catch-up makes per-partition watermarks skew and can drop late
                        # vehicle ticks as "late" once the business window closes.
                        pace_t0 = now - tick_g * wall_tick
                        target = now
                    wait_until(target)
            if not a.dry_run:
                flush()
                send_heartbeat()
        print("dt=%s done, sent=%d (%.0f msg/s) elapsed=%.1fs" % (dt, sent, sent / max(1e-6, time.time() - t0), time.time() - t0), flush=True)

    if a.dry_run:
        for s in ("vehicle", "power", "pile"):
            print("== %s total(selected scope)=%d msgs ==" % (s, total[s]))
            for x in sample[s]: print("   ", x)
    else:
        sentinels = 0
        if not a.no_sentinel and max_window_end_ms > 0 and ({"vehicle", "power"} & only):
            # Control sentinel: event time = last window end + grace (default 31s > 30s watermark),
            # broadcast to every partition so Flink's min-watermark advances and closes the last
            # window. Flink SQL filters is_control=true before window aggregation (never counted).
            sentinel_ts = max_window_end_ms + max(0, int(a.sentinel_grace_ms))
            sentinel_topics = [
                (sname, topic)
                for sname, topic in (("vehicle", a.topic_vehicle), ("power", a.topic_power))
                if sname in only
            ]
            sentinels = broadcast_sentinels(
                send_part, flush, topic_partitions, sentinel_topics, sentinel_ts, a.sentinel_grace_ms
            )
        flush()
        send_heartbeat("finished")
        flush()
        print("DONE sent=%d sentinels=%d elapsed=%.1fs" % (sent, sentinels, time.time() - t0))


if __name__ == "__main__":
    main()
