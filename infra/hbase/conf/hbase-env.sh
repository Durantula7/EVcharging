# HBase 2.6.6 standalone env (Java 11, internal ZooKeeper, 512 MB heap)
export JAVA_HOME=/opt/java/openjdk
export HBASE_MANAGES_ZK=true
export HBASE_HEAPSIZE=512M
export HBASE_OPTS="-XX:+UseParallelGC ${HBASE_OPTS}"
export HBASE_LOG_DIR=/var/log/hbase
export HBASE_PID_DIR=/data/pids
