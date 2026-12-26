#!/bin/bash
# HBase 2.6.6 standalone entrypoint: start master(+RS+ZK), ensure `cpw` namespace, then Thrift 9090.
set -euo pipefail
mkdir -p /data/hbase /data/zookeeper /data/tmp /data/pids /var/log/hbase

echo "[hbase] starting standalone HBase ${HBASE_VERSION} ..."
/opt/hbase/bin/start-hbase.sh

echo "[hbase] waiting for HMaster web UI port 16010 ..."
for i in $(seq 1 90); do
  if (exec 3<>/dev/tcp/127.0.0.1/16010) 2>/dev/null; then
    echo "[hbase] master UI is up (after ${i}s)"
    break
  fi
  sleep 1
done

# ensure namespace cpw exists
if ! /opt/hbase/bin/hbase shell -n 2>/dev/null <<'EOF' | grep -q '^cpw$'
list_namespace
EOF
then
  echo "[hbase] creating namespace cpw"
  /opt/hbase/bin/hbase shell -n <<'EOF' || true
create_namespace 'cpw'
EOF
fi

echo "[hbase] starting Thrift server on 0.0.0.0:9090 ..."
exec /opt/hbase/bin/hbase thrift start -p 9090
