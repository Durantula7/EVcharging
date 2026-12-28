"""Layered application configuration (env vars > .env > defaults).

Owned by: Role B (Data, Public API, Kafka/Flink).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime settings shared across Role B public base and Role C agent/forecast services."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime mode
    app_env: str = "development"
    run_mode: str = "local"
    log_level: str = "INFO"

    # Raw data & offline static assets
    raw_data_dir: str = "./01-数据"
    shanghai_geojson_path: str = "frontend/public/assets/shanghai.json"

    # [Role B] MySQL serving DB (dual accounts)
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_database: str = "cpw_app"
    mysql_user: str = "cpw_rw"
    mysql_password: str = "CHANGE_ME"
    mysql_ro_user: str = "cpw_ro"
    mysql_ro_password: str = "CHANGE_ME"
    mysql_max_execution_time_ms: int = 10000
    mysql_pool_size: int = 16

    # [Role B] Hive 4.x (optional local Docker or course cluster; fallback MySQL)
    hive_enabled: bool = False
    hive_host: str = "127.0.0.1"
    hive_port: int = 10000
    hive_database: str = "default"

    # [Role B] Optional HBase point query
    hbase_enabled: bool = False
    hbase_thrift_host: str = "127.0.0.1"
    hbase_thrift_port: int = 9090
    hbase_namespace: str = "cpw"

    # [Role B] Kafka KRaft & Flink 1.20 realtime stream
    realtime_source_mode: str = "replay"
    kafka_bootstrap_servers: str = "localhost:9092"
    kafka_internal_bootstrap_servers: str = "broker:19092"
    kafka_topic_vehicle: str = "cpw-vehicle"
    kafka_topic_power: str = "cpw-power"
    kafka_topic_pile: str = "cpw-pile"
    kafka_topic_alert: str = "cpw-alert"
    # API writes (alert ack / rule change) publish events to cpw-alert when Kafka is reachable;
    # failures are logged and never fail the HTTP request.
    realtime_alert_publish_enabled: bool = True
    realtime_alert_flush_timeout_sec: float = 2.0
    flink_jobmanager_rpc: str = "127.0.0.1:6123"
    flink_rest_url: str = "http://127.0.0.1:8081"

    # [Role B] FastAPI, cache & stale detection
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    cors_allow_origins: str = "http://127.0.0.1:5173,http://localhost:5173"
    # TTL cache for immutable history reads and completed realtime windows; stale/connection
    # metadata is always recomputed fresh and writes invalidate the realtime namespace.
    cache_ttl_history_sec: int = 60
    cache_ttl_realtime_sec: int = 5
    realtime_stale_threshold_sec: int = 8

    # [Role C] Main Agent, four tools & safe NL2SQL
    llm_enabled: bool = False
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = "CHANGE_ME"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_sec: int = 15
    nl2sql_max_rows: int = 500

    # [Role C] Forecast & early warning
    forecast_mode: str = "placeholder"
    forecast_overload_ratio: float = 0.9
    forecast_queue_ratio: float = 0.8

    @property
    def resolved_raw_data_dir(self) -> Path:
        p = Path(self.raw_data_dir)
        return p if p.is_absolute() else (REPO_ROOT / p).resolve()

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
