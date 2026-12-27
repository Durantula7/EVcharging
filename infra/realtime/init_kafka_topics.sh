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

# Topic retention uses the broker default: 7 days (KAFKA_LOG_RETENTION_HOURS=168 in
# docker-compose.yml). Setting retention.ms per topic here would spawn 7 extra Kafka JVM
# CLIs (~15s) on every start for no behavioral difference; replay runs start from latest
# offsets with fresh jobs/groups anyway, so old segments are never re-read.
