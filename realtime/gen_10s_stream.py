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
依赖：写 Kafka 需 confluent-kafka 或 kafka-python；--dry-run 不需要。
"""
import argparse, csv, json, os, sys, time
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
PILE_TYPES = ["v2g_30", "v2g_60", "v2g_120", "v2g_inf", "ac", "dc_30", "dc_60", "dc_120",
              "dc_250", "dc_480", "dc_1k", "dc_inf"]
HERE = os.path.dirname(os.path.abspath(__file__))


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
    ap.add_argument("--rate", type=float, default=10000.0, help="发送速率（条/秒，0 不限速）")
    ap.add_argument("--realtime", action="store_true", help="按真实节拍发送（每 interval 秒一批），忽略 --rate")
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
    ticks = 900 // a.interval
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
    print("data=%s dt=%s slots=%s interval=%ds ticks/slot=%d only=%s grids=%s" % (
        a.data, a.dt, (str(len(slots)) + " slots" if len(slots) > 3 else a.slots), a.interval, ticks,
        ",".join(sorted(only)), ("all" if a.all_grids else "%d pile grids" % len(pile_grids))), flush=True)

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
            def flush(): prod.flush(30)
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
    max_window_end_ms = 0
    t0 = time.time()
    hb_last = [0.0]
    hb_enabled = (not a.no_heartbeat) and bool(a.heartbeat_topic) and a.heartbeat_interval > 0

    for dt in dts:
        day = datetime.strptime(dt, "%Y%m%d").replace(tzinfo=TZ)
        if slots:
            max_window_end_ms = max(
                max_window_end_ms,
                int((day + timedelta(minutes=15 * max(slots))).timestamp() * 1000),
            )
        # ---------- load one day ----------
        power = {}   # grid -> suffix (without event_ts)
        vehicle = {} # grid -> suffix
        pile = {}    # grid -> list of suffixes
        if "power" in only:
            p = resolve_ods_csv(a.data, "power", dt, "power_15min.csv")
            with open(p, encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    if int(r["slot"]) not in slot_set: continue
                    g = r["grid_id"]
                    if pile_grids is not None and g not in pile_grids: continue
                    power.setdefault(int(r["slot"]), []).append((g, '"grid_id":"%s","charge_load":%s,"station_load":%s,"pv_gen":%s}' % (
                        g, fmt(r["charge_load"], 3), fmt(r["station_load"], 3), fmt(r["pv_gen"], 3))))
        if "vehicle" in only:
            p = resolve_ods_csv(a.data, "vehicle", dt, "vehicle_15min.csv")
            agg = {}
            seen = set()  # v1.2: dedupe by (start_time_15min, grid_id, vehicle_type), keep first row
            dup_skipped = 0
            with open(p, encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    raw_ts = r["start_time_15min"]
                    dedup_key = (raw_ts, r["grid_id"], r["vehicle_type"])
                    if dedup_key in seen:
                        dup_skipped += 1
                        continue
                    seen.add(dedup_key)
                    ts = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M")
                    slot = ts.hour * 4 + ts.minute // 15 + 1
                    if slot not in slot_set: continue
                    g = r["grid_id"]
                    if pile_grids is not None and g not in pile_grids: continue
                    nv = float(r["num_vehicle"] or 0); nc = float(r["num_vehicle_c"] or 0); soc = float(r["avg_soc"] or 0)
                    x = agg.setdefault((slot, g), [0.0, 0.0, 0.0]); x[0] += nv; x[1] += nc; x[2] += soc * nv
            if dup_skipped:
                print("dt=%s vehicle duplicate rows skipped=%d" % (dt, dup_skipped), flush=True)
            for (slot, g), (nv, nc, socw) in agg.items():
                soc = fmt(socw / nv, 4) if nv > 0 else "0.0"
                vehicle.setdefault(slot, []).append((g, '"grid_id":"%s","vehicle_type":"全部车型","num_vehicle":%s,"num_vehicle_c":%s,"avg_soc":%s}' % (
                    g, fmt(nv / ticks), fmt(nc / ticks), soc)))
        if "pile" in only:
            p = resolve_ods_csv(a.data, "pile", dt, "charge_15min.csv")
            with open(p, encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    slot = int(r["slot"])
                    if slot not in slot_set: continue
                    g = r["grid_id"]
                    if pile_grids is not None and g not in pile_grids: continue
                    sw = fmt(r.get("swap_orders", 0), 3)
                    arr = []
                    for pt in PILE_TYPES:
                        t = int(float(r.get(pt + "_t") or 0)); o = float(r.get(pt + "_o") or 0)
                        fr = float(r.get(pt + "_f") or 0); pw = float(r.get(pt + "_p") or 0)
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
            for sname, lst in (("vehicle", vl), ("power", pl), ("pile", il)):
                total[sname] += len(lst) * ticks
            print("slot %d %s: grids vehicle=%d power=%d ; msgs/tick vehicle=%d power=%d pile=%d ; msgs/slot vehicle=%d power=%d pile=%d" % (
                slot, start.strftime("%F %T"), len(vl), len(pl), len(vl), len(pl), len(il),
                len(vl) * ticks, len(pl) * ticks, len(il) * ticks), flush=True)
            for k in range(n_t):
                ts = int((start + timedelta(seconds=k * a.interval)).timestamp() * 1000)
                pre = '{"event_ts":%d,' % ts
                for sname, lst, topic in (("vehicle", vl, a.topic_vehicle), ("power", pl, a.topic_power), ("pile", il, a.topic_pile)):
                    for g, suf in lst:
                        line = pre + suf
                        if a.dry_run:
                            if len(sample[sname]) < 3: sample[sname].append(line)
                        else:
                            send(topic, g, line.encode("utf-8"))
                            sent += 1
                            if hb_enabled:
                                now_hb = time.time()
                                if now_hb - hb_last[0] >= a.heartbeat_interval:
                                    hb_payload = ('{"event_ts":%d,"type":"heartbeat"}' % int(now_hb * 1000)).encode("utf-8")
                                    send(a.heartbeat_topic, "heartbeat", hb_payload)
                                    hb_last[0] = now_hb
                            if a.rate > 0:
                                wait = t0 + sent / a.rate - time.time()
                                if wait > 0: sleep_drain(wait)
                if a.realtime and not a.dry_run:
                    tick_g += 1
                    wait = t0 + tick_g * a.interval - time.time()
                    if wait > 0: sleep_drain(wait)
            if not a.dry_run:
                flush()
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
        if hb_enabled:
            try:
                hb_payload = ('{"event_ts":%d,"type":"heartbeat"}' % int(time.time() * 1000)).encode("utf-8")
                send(a.heartbeat_topic, "heartbeat", hb_payload)
            except Exception:
                pass
        flush()
        print("DONE sent=%d sentinels=%d elapsed=%.1fs" % (sent, sentinels, time.time() - t0))


if __name__ == "__main__":
    main()
