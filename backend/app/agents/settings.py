"""Agent-specific runtime settings (Owned by Role C; keeps `app/config.py` untouched).

Reads `.env` and environment variables with fallback aliases so placeholder values
like `LLM_API_KEY=CHANGE_ME` in `.env.example` never shadow `DEEPSEEK_API_KEY` or
`OPENAI_API_KEY`, and provides Docker-compatible MySQL read-only settings.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_LLM_MODEL = "gpt-4o-mini"


def _clean_secret_or_value(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped or stripped.upper() == "CHANGE_ME":
        return None
    return stripped


class AgentSettings(BaseSettings):
    """P2 Agent, LLM JSON-mode, read-only MySQL, and turn execution settings."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM configuration (explicit optional alias fields resolved in validator)
    llm_enabled: bool = False
    llm_api_key: str | None = None
    deepseek_api_key: str | None = None
    openai_api_key: str | None = None
    llm_base_url: str | None = None
    deepseek_base_url: str | None = None
    openai_base_url: str | None = None
    llm_model: str | None = None
    deepseek_model: str | None = None
    llm_session_id: str | None = None
    llm_user_agent: str | None = None
    llm_timeout_sec: int = 15
    llm_probe_failure_ttl_sec: float = 30.0

    # Docker-compatible MySQL read-only connection (cpw_ro only)
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_database: str = "cpw_app"
    mysql_ro_user: str = "cpw_ro"
    mysql_ro_password: str = "CHANGE_ME"
    mysql_max_execution_time_ms: int = 10000
    mysql_connect_timeout_sec: int = 5

    # Optional HBase / Hive availability flags
    hbase_enabled: bool = False
    hbase_thrift_host: str = "127.0.0.1"
    hbase_thrift_port: int = 9090
    hbase_namespace: str = "cpw"
    hive_enabled: bool = False
    hive_host: str = "127.0.0.1"
    hive_port: int = 10000
    hive_ro_user: str = "cpw_ro"
    hive_auth: Literal["NOSASL", "NONE", "LDAP", "CUSTOM"] = "NOSASL"
    hive_ro_password: str = ""
    hive_connect_timeout_sec: int = Field(5, ge=1, le=30)
    hive_query_timeout_sec: int = Field(30, ge=1, le=60)
    # Persistent HiveServer2/Tez session reuse. 0 disables pooling (one connection per query).
    hive_session_pool_size: int = Field(1, ge=0, le=4)
    hive_session_idle_sec: int = Field(600, ge=0, le=3600)

    # Agent execution limits
    app_env: str = "development"
    chat_sample_ports: str = ""
    chat_sample_scenario: Literal[
        "normal", "empty", "duplicate", "missing_slot", "pending", "stale", "midnight",
        "truncated", "no_forecast", "overload", "forecast_timeout", "hbase_timeout",
        "hive_timeout", "mysql_timeout", "realtime_timeout",
    ] = "normal"
    chat_history_db_path: str = ""
    chat_turn_timeout_sec: int = Field(60, ge=1, le=60)
    chat_max_concurrency: int = Field(4, ge=1, le=4)
    chat_max_decisions: int = Field(5, ge=1, le=5)
    chat_max_model_calls: int = Field(8, ge=1, le=8)
    chat_max_tool_calls: int = Field(10, ge=1, le=10)
    chat_max_reads: int = Field(10, ge=1, le=10)
    chat_sql_budget: int = Field(2, ge=0, le=2)
    chat_memory_window: int = Field(8, ge=1, le=20)
    chat_evidence_index_limit: int = Field(20, ge=1, le=100)
    chat_evidence_ttl_sec: int = Field(86400, ge=1)
    nl2sql_max_rows: int = 500
    forecast_overload_ratio: float = 0.9
    forecast_queue_ratio: float = 0.8
    realtime_stale_threshold_sec: int = 8

    @model_validator(mode="after")
    def _resolve_llm_aliases(self) -> "AgentSettings":
        if self.chat_sample_ports:
            if self.app_env not in {"development", "test", "local"}:
                raise ValueError("仅在开发或测试环境允许使用 P2 数据样例")
            if not self.sample_sources <= {"mysql", "hive", "hbase", "realtime", "forecast"}:
                raise ValueError("未知的 P2 样例数据端口")
        primary_key = _clean_secret_or_value(self.llm_api_key)
        ds_key = _clean_secret_or_value(self.deepseek_api_key)
        oai_key = _clean_secret_or_value(self.openai_api_key)

        primary_url = _clean_secret_or_value(self.llm_base_url)
        ds_url = _clean_secret_or_value(self.deepseek_base_url)
        oai_url = _clean_secret_or_value(self.openai_base_url)

        primary_model = _clean_secret_or_value(self.llm_model)
        ds_model = _clean_secret_or_value(self.deepseek_model)

        resolved_key = primary_key or ds_key or oai_key or ""

        is_default_url = primary_url is None or primary_url.rstrip("/") == DEFAULT_OPENAI_BASE_URL
        if ds_key and not primary_key and ds_url and is_default_url:
            resolved_url = ds_url
        else:
            resolved_url = primary_url or ds_url or oai_url or DEFAULT_OPENAI_BASE_URL

        resolved_model = primary_model or ds_model or DEFAULT_LLM_MODEL

        self.llm_api_key = resolved_key
        self.deepseek_api_key = ds_key
        self.openai_api_key = oai_key
        self.llm_base_url = resolved_url
        self.deepseek_base_url = ds_url
        self.openai_base_url = oai_url
        self.llm_model = resolved_model
        self.deepseek_model = ds_model
        return self

    @property
    def sample_sources(self) -> set[str]:
        if self.chat_sample_ports == "all":
            return {"mysql", "hive", "hbase", "realtime", "forecast"}
        return {item.strip() for item in self.chat_sample_ports.split(",") if item.strip()}


@lru_cache(maxsize=1)
def get_agent_settings() -> AgentSettings:
    """Return cached AgentSettings singleton (call `.cache_clear()` in tests)."""
    return AgentSettings()


__all__ = ["AgentSettings", "DEFAULT_LLM_MODEL", "DEFAULT_OPENAI_BASE_URL", "get_agent_settings"]
