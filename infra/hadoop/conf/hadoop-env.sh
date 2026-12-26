# Mounted into the hadoop image as /opt/hadoop/etc/hadoop/hadoop-env.sh
# Hadoop 3.4.1 on Java 17 needs module opens (same set Hive/Tez containers use).
export HADOOP_OPTS="--add-opens=java.base/java.lang=ALL-UNNAMED --add-opens=java.base/java.lang.reflect=ALL-UNNAMED --add-opens=java.base/java.util=ALL-UNNAMED --add-opens=java.base/java.util.concurrent=ALL-UNNAMED --add-opens=java.base/java.util.concurrent.atomic=ALL-UNNAMED --add-opens=java.base/java.net=ALL-UNNAMED --add-opens=java.base/java.io=ALL-UNNAMED --add-opens=java.base/java.nio=ALL-UNNAMED --add-opens=java.base/java.text=ALL-UNNAMED --add-opens=java.base/java.time=ALL-UNNAMED --add-opens=java.base/java.security=ALL-UNNAMED --add-opens=java.base/java.util.regex=ALL-UNNAMED --add-opens=java.base/sun.nio.ch=ALL-UNNAMED --add-opens=java.base/sun.nio.cs=ALL-UNNAMED --add-opens=java.base/sun.security.provider=ALL-UNNAMED --add-opens=java.sql/java.sql=ALL-UNNAMED ${HADOOP_OPTS}"
# Keep daemon heaps small for the 7.5 GB Docker VM (local single-node dev cluster).
export HADOOP_HEAPSIZE=384
export HADOOP_NAMENODE_OPTS="-Xmx384m ${HADOOP_NAMENODE_OPTS}"
export HADOOP_DATANODE_OPTS="-Xmx384m ${HADOOP_DATANODE_OPTS}"
export HADOOP_CLIENT_OPTS="-Xmx256m ${HADOOP_CLIENT_OPTS}"
