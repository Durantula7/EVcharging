# Hadoop 3.4.1 daemons on Java 17 (Hive 4.1 hive-exec classes are compiled for Java 17).
# Why: Hive 4.1 on Java 17 injects `--add-opens=...` options into Tez AM launch opts;
# the stock apache/hadoop:3.4.1 image only has Java 8, which rejects those options.
# Using Java 17 here lets YARN containers (Tez AM/tasks) run Hive/Tez classes.
FROM apache/hadoop:3.4.1 AS hadoop
FROM eclipse-temurin:17-jre

ENV HADOOP_HOME=/opt/hadoop \
    HADOOP_CONF_DIR=/opt/hadoop/etc/hadoop \
    JAVA_HOME=/opt/java/openjdk \
    HADOOP_LOG_DIR=/var/log/hadoop \
    PATH=/opt/hadoop/bin:/opt/hadoop/sbin:/opt/java/openjdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

COPY --from=hadoop /opt/hadoop /opt/hadoop

RUN mkdir -p /var/log/hadoop /opt/hadoop/data

