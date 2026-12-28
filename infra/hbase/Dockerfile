# Local standalone HBase 2.6.6 (community build from Apache tarball; Docker Hub has no official image).
# Java 11 (HBase 2.6.x supported runtime), ZooKeeper managed internally, Thrift 9090 for happybase.
FROM eclipse-temurin:11-jre

ENV HBASE_VERSION=2.6.6 \
    HBASE_HOME=/opt/hbase \
    HBASE_CONF_DIR=/opt/hbase/conf \
    HBASE_LOG_DIR=/var/log/hbase \
    HBASE_MANAGES_ZK=true \
    PATH=/opt/hbase/bin:/opt/java/openjdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

COPY hbase-2.6.6-bin.tar.gz /tmp/hbase.tar.gz
RUN mkdir -p /opt /var/log/hbase /data \
 && tar -xzf /tmp/hbase.tar.gz -C /opt \
 && mv /opt/hbase-2.6.6 /opt/hbase \
 && rm /tmp/hbase.tar.gz

COPY conf/hbase-site.xml /opt/hbase/conf/hbase-site.xml
COPY conf/hbase-env.sh /opt/hbase/conf/hbase-env.sh
COPY entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh /opt/hbase/conf/hbase-env.sh /opt/hbase/conf/hbase-site.xml \
 && chmod +x /entrypoint.sh

EXPOSE 9090 16010
ENTRYPOINT ["/entrypoint.sh"]
