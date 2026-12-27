#!/usr/bin/env bash
# Ensure the realtime Kafka topics match the reference layout:
#   cpw-vehicle / cpw-power / cpw-window-agg = 6 partitions
#   cpw-alert = 3 partitions
#   cpw-pile / cpw-window-partial / cpw-heartbeat = 1 partition
# Safe to re-run: creates missing topics and increases partitions of undersized topics
# (Kafka cannot shrink partitions). Run inside the broker network (kafka-init service) or
# from the host with: docker compose run --rm -T --no-deps kafka-init
set -euo pipefail

BS="${KAFKA_BOOTSTRAP:-broker:19092}"
KAFKA_BIN="${KAFKA_BIN:-/opt/kafka/bin}"
TOPICS="cpw-vehicle:6 cpw-power:6 cpw-window-agg:6 cpw-alert:3 cpw-pile:1 cpw-window-partial:1 cpw-heartbeat:1"

for spec in $TOPICS; do
  topic="${spec%%:*}"
  want="${spec##*:}"
  tmp="$(mktemp)"
  if ! "$KAFKA_BIN/kafka-topics.sh" --bootstrap-server "$BS" --describe --topic "$topic" >"$tmp" 2>/dev/null; then
    rm -f "$tmp"
    "$KAFKA_BIN/kafka-topics.sh" --bootstrap-server "$BS" --create --if-not-exists \
      --topic "$topic" --partitions "$want" --replication-factor 1 >/dev/null
    echo "[kafka-init] $topic created partitions=$want"
    continue
  fi
  have="$(awk '/PartitionCount:/{for(i=1;i<=NF;i++) if($i=="PartitionCount:"){print $(i+1); exit}}' "$tmp")"
  rm -f "$tmp"
  if [ "${have:-0}" -lt "$want" ]; then
    "$KAFKA_BIN/kafka-topics.sh" --bootstrap-server "$BS" --alter --topic "$topic" --partitions "$want" >/dev/null
    echo "[kafka-init] $topic increased partitions $have -> $want"
  elif [ "${have:-0}" -gt "$want" ]; then
    echo "[kafka-init] $topic keeps partitions=$have (target $want; Kafka cannot shrink)"
  else
    echo "[kafka-init] $topic ok partitions=$have"
  fi
done

# Keep Kafka disk growth bounded without deleting topics between replay runs. Replay runs
# start from latest offsets with fresh Flink jobs / consumer groups, so old segments are
# never re-read; 7 days is ample for debugging while capping long-lived local brokers.
RETENTION_MS="${KAFKA_RETENTION_MS:-604800000}"
for spec in $TOPICS; do
  topic="${spec%%:*}"
  if "$KAFKA_BIN/kafka-configs.sh" --bootstrap-server "$BS" --alter \
      --entity-type topics --entity-name "$topic" \
      --add-config "retention.ms=$RETENTION_MS" >/dev/null 2>&1; then
    echo "[kafka-init] $topic retention.ms=$RETENTION_MS"
  else
    echo "[kafka-init] WARN failed to set retention.ms on $topic (topic still usable)"
  fi
done
