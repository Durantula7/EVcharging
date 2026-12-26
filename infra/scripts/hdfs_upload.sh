#!/bin/bash
# Upload local 01-数据 (mounted at /data) + Tez 0.10.5 jars (mounted at /tez) into HDFS.
# Run inside an ephemeral apache/hadoop:3.4.1 container on the evcharging_default network:
#   docker run --rm --network evcharging_default --user 0:0 --entrypoint bash \
#     -v "$PWD/infra/hadoop/conf:/conf:ro" -v "$PWD/01-数据:/data:ro" -v "$TEZ_DIR:/tez:ro" \
#     -v "$PWD/infra/scripts:/scripts:ro" apache/hadoop:3.4.1 /scripts/hdfs_upload.sh
set -euo pipefail
export HADOOP_CONF_DIR=/conf

DATES="20260901 20260902 20260903 20260904 20260905 20260906 20260907"

echo "[hdfs] preparing directories..."
hdfs dfs -mkdir -p /cpw/dim /cpw/ods/power /cpw/ods/pile /cpw/ods/vehicle \
  /cpw/tmp /cpw/warehouse /cpw/tez/tez-0.10.5/lib

echo "[hdfs] uploading DIM csv..."
for f in sh_grid_500m pile_info station_info grid_pile_profile; do
  hdfs dfs -put -f "/data/dim/${f}.csv" "/cpw/dim/${f}.csv"
done

for d in $DATES; do
  echo "[hdfs] uploading ${d} ..."
  hdfs dfs -mkdir -p "/cpw/ods/power/dt=${d}" "/cpw/ods/pile/dt=${d}" "/cpw/ods/vehicle/dt=${d}"
  hdfs dfs -put -f "/data/ods/power/dt=${d}/power_15min.csv" "/cpw/ods/power/dt=${d}/power_15min.csv"
  hdfs dfs -put -f "/data/ods/pile/dt=${d}/charge_15min.csv" "/cpw/ods/pile/dt=${d}/charge_15min.csv"
  if [ -f "/data/ods/vehicle/dt=${d}/vehicle_15min.csv" ]; then
    vsrc="/data/ods/vehicle/dt=${d}/vehicle_15min.csv"
  else
    vsrc="/data/ods/vehicle/dt=${d}/dt=${d}/vehicle_15min.csv"
  fi
  hdfs dfs -put -f "$vsrc" "/cpw/ods/vehicle/dt=${d}/vehicle_15min.csv"
done

echo "[hdfs] uploading Tez 0.10.5 jars..."
hdfs dfs -put -f /tez/*.jar /cpw/tez/tez-0.10.5/
hdfs dfs -put -f /tez/lib/*.jar /cpw/tez/tez-0.10.5/lib/

echo "[hdfs] chmod + summary..."
hdfs dfs -chmod -R 777 /cpw
hdfs dfs -du -h /cpw
hdfs dfs -ls /cpw/ods/power
echo "[hdfs] DONE"
