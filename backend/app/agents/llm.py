"""OpenAI-compatible LLM adapter with pooled AsyncOpenAI clients, streaming, TTL probe cache & fallback."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI, BadRequestError, OpenAI

from app.agents.settings import AgentSettings, get_agent_settings

FALLBACK_NOTICE = "未使用模型，按规则生成"
PROBE_FAILURE_TTL_SEC = 30.0
logger = logging.getLogger(__name__)

# LangGraph copies context into child tasks. One request owns this counter object.
turn_usage: ContextVar[dict[str, Any] | None] = ContextVar("p2_llm_usage", default=None)


def _count_request(purpose: str):
    usage = turn_usage.get()
    if usage is not None:
        usage["calls"] += 1
        usage["stages"].append(purpose)


def _mark_unreported():
    usage = turn_usage.get()
    if usage is not None:
        usage["tokens_reported"] = False


def _count_tokens(response):
    usage = turn_usage.get()
    stats = getattr(response, "usage", None)
    if usage is None:
        return
    if not isinstance(getattr(stats, "total_tokens", None), int):
        usage["tokens_reported"] = False
        return
    usage["tokens"] += stats.total_tokens


@dataclass(frozen=True)
class LLMCapability:
    """Cached JSON-mode capability probe result for the configured LLM endpoint."""

    probed: bool
    available: bool
    json_mode_supported: bool
    detail: str


@dataclass(frozen=True)
class _CapabilityCacheEntry:
    capability: LLMCapability
    expires_at: float | None = None


@dataclass
class _PooledAsyncClient:
    client: Any
    loop: asyncio.AbstractEventLoop | None
    factory: Any


DEFAULT_USER_AGENT = "EVcharging-smart-qa/1.2"
DEFAULT_OPENCODE_SESSION_ID = "evcharging-smart-qa"

_CAPABILITY_CACHE: dict[tuple[bool, str, str, str, str, str], _CapabilityCacheEntry] = {}
_CAPABILITY_LOCK = threading.Lock()

_ASYNC_CLIENT_POOL: dict[tuple[str, str, float, str, str], _PooledAsyncClient] = {}
_POOL_LOCK = threading.Lock()


def reset_llm_capability_cache() -> None:
    """Clear cached JSON-mode capability probes (intended for unit tests)."""
    with _CAPABILITY_LOCK:
        _CAPABILITY_CACHE.clear()


def _current_running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _is_pooled_entry_usable(
    entry: _PooledAsyncClient | None,
    *,
    current_loop: asyncio.AbstractEventLoop | None,
) -> bool:
    if entry is None:
        return False
    if entry.factory is not AsyncOpenAI:
        return False
    if entry.loop is not None:
        if entry.loop.is_closed():
            return False
        if current_loop is not None and entry.loop is not current_loop:
            return False
    is_closed = getattr(entry.client, "is_closed", None)
    if callable(is_closed):
        try:
            if is_closed():
                return False
        except Exception:
            return False
    return True


def _async_client_pool_key(
    client: "LLMClient",
    *,
    timeout_sec: float | None = None,
) -> tuple[str, str, float, str, str]:
    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(client.timeout_sec)
    return (
        client.base_url,
        client.api_key,
        eff_timeout,
        client.user_agent,
        client.session_id,
    )


def get_async_openai_client(
    client: "LLMClient | None" = None,
    *,
    timeout_sec: float | None = None,
) -> AsyncOpenAI:
    """Return a pooled AsyncOpenAI client keyed by (base_url, api_key, timeout_sec, user_agent, session_id)."""
    eff_client = client or LLMClient.from_settings()
    key = _async_client_pool_key(eff_client, timeout_sec=timeout_sec)
    eff_timeout = key[2]
    current_loop = _current_running_loop()

    with _POOL_LOCK:
        entry = _ASYNC_CLIENT_POOL.get(key)
        if _is_pooled_entry_usable(entry, current_loop=current_loop):
            assert entry is not None
            return entry.client

        new_client = AsyncOpenAI(
            api_key=eff_client.api_key,
            base_url=eff_client.base_url,
            timeout=eff_timeout,
            default_headers=eff_client.default_headers(),
            max_retries=0,
        )
        _ASYNC_CLIENT_POOL[key] = _PooledAsyncClient(
            client=new_client,
            loop=current_loop,
            factory=AsyncOpenAI,
        )
        return new_client


def reset_llm_client_pool() -> None:
    """Synchronously clear the AsyncOpenAI client pool (intended for tests)."""
    with _POOL_LOCK:
        _ASYNC_CLIENT_POOL.clear()


async def close_llm_client_pool() -> None:
    """Close and clear all pooled AsyncOpenAI clients cleanly."""
    with _POOL_LOCK:
        entries = list(_ASYNC_CLIENT_POOL.values())
        _ASYNC_CLIENT_POOL.clear()

    current_loop = _current_running_loop()
    for entry in entries:
        if entry.loop is not None and (entry.loop.is_closed() or (current_loop is not None and entry.loop is not current_loop)):
            continue
        close_fn = getattr(entry.client, "close", None)
        if callable(close_fn):
            try:
                maybe_coro = close_fn()
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro
            except Exception:
                pass


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else stripped


def _clean_setting(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.upper() == "CHANGE_ME":
        return None
    return cleaned


def _is_valid_key(api_key: str | None) -> bool:
    if not api_key:
        return False
    cleaned = api_key.strip()
    return bool(cleaned) and cleaned.upper() != "CHANGE_ME"


@dataclass
class LLMClient:
    """Thin adapter for OpenAI-compatible endpoints (DeepSeek / Qwen / Ollama / OpenAI)."""

    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    timeout_sec: int = 15
    api_key: str = ""
    session_id: str = ""
    user_agent: str = DEFAULT_USER_AGENT

    @classmethod
    def from_settings(cls, settings: AgentSettings | None = None) -> "LLMClient":
        cfg = settings or get_agent_settings()
        base_url = cfg.llm_base_url or "https://api.openai.com/v1"
        # OpenCode Go (opencode.ai/inference/go/...) rejects chat requests without a stable
        # x-opencode-session header (HTTP 400 MissingSessionID). Default it for that gateway;
        # other OpenAI-compatible endpoints only receive the header when LLM_SESSION_ID is set.
        session_id = _clean_setting(cfg.llm_session_id) or ""
        if not session_id and "opencode.ai" in base_url.lower():
            session_id = DEFAULT_OPENCODE_SESSION_ID
        return cls(
            enabled=cfg.llm_enabled,
            base_url=base_url,
            model=cfg.llm_model or "gpt-4o-mini",
            timeout_sec=cfg.llm_timeout_sec,
            api_key=cfg.llm_api_key or "",
            session_id=session_id,
            user_agent=_clean_setting(cfg.llm_user_agent) or DEFAULT_USER_AGENT,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.enabled and _is_valid_key(self.api_key))

    def default_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.user_agent:
            headers["User-Agent"] = self.user_agent
        if self.session_id:
            headers["x-opencode-session"] = self.session_id
        return headers

    def get_async_client(self, *, timeout_sec: float | None = None) -> AsyncOpenAI:
        """Return a pooled AsyncOpenAI client matching this endpoint configuration."""
        return get_async_openai_client(self, timeout_sec=timeout_sec)

    def generate_sql(self, prompt: str) -> str:
        """Synchronous SQL completion helper; raises RuntimeError when LLM is disabled/unconfigured."""
        if not self.is_configured:
            raise RuntimeError("LLM 未启用或未配置有效 API Key")
        client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=float(self.timeout_sec),
            default_headers=self.default_headers(),
        )
        try:
            resp = client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": "You generate safe, read-only MySQL SELECT queries for cpw_app.",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
            )
            content = resp.choices[0].message.content if resp.choices else ""
            return (content or "").strip()
        finally:
            client.close()


def _capability_cache_key(client: LLMClient) -> tuple[bool, str, str, str, str, str]:
    return (
        client.enabled,
        client.base_url,
        client.model,
        client.api_key,
        client.session_id,
        client.user_agent,
    )


def _get_cached_capability(cache_key: tuple[bool, str, str, str, str, str]) -> LLMCapability | None:
    now = time.monotonic()
    with _CAPABILITY_LOCK:
        entry = _CAPABILITY_CACHE.get(cache_key)
        if entry is None:
            return None
        if entry.expires_at is not None and now >= entry.expires_at:
            _CAPABILITY_CACHE.pop(cache_key, None)
            return None
        return entry.capability


def _set_cached_capability(
    cache_key: tuple[bool, str, str, str, str, str],
    capability: LLMCapability,
    *,
    ttl_sec: float | None = None,
) -> None:
    expires_at = (time.monotonic() + float(ttl_sec)) if ttl_sec is not None else None
    with _CAPABILITY_LOCK:
        _CAPABILITY_CACHE[cache_key] = _CapabilityCacheEntry(
            capability=capability,
            expires_at=expires_at,
        )


def cached_json_mode_capability(client: LLMClient | None = None) -> LLMCapability | None:
    """Return the last non-expired JSON-mode probe result for this client without network I/O."""
    eff_client = client or LLMClient.from_settings()
    return _get_cached_capability(_capability_cache_key(eff_client))


def last_json_probe() -> LLMCapability | None:
    """Compatibility helper: cached probe for current settings (session/user-agent aware)."""
    return cached_json_mode_capability()


def _json_options(client: LLMClient) -> dict[str, Any]:
    # Apply the same fast JSON mode to the cold capability probe and the actual decision.
    if client.model.startswith("deepseek-v4"):
        return {"extra_body": {"thinking": {"type": "disabled"}}}
    return {}


async def probe_json_mode(
    client: LLMClient | None = None,
    *,
    failure_ttl_sec: float | None = None,
) -> LLMCapability:
    """Probe `response_format={'type': 'json_object'}` and cache success permanently / failures for a short TTL."""
    eff_client = client or LLMClient.from_settings()
    cache_key = _capability_cache_key(eff_client)
    usage = turn_usage.get()

    cached = _get_cached_capability(cache_key)
    if cached is not None:
        if not cached.json_mode_supported and usage is not None:
            usage["probe_failed"] = True
        return cached

    if usage and usage.get("probe_failed"):
        return LLMCapability(probed=True, available=False, json_mode_supported=False, detail="本轮模型不可用")

    if not eff_client.enabled:
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail="LLM_ENABLED=false",
        )
        _set_cached_capability(cache_key, cap, ttl_sec=None)
        return cap

    if not _is_valid_key(eff_client.api_key):
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail="未配置有效 LLM API Key",
        )
        _set_cached_capability(cache_key, cap, ttl_sec=None)
        return cap

    # Allow a cold local model to load on CPU without delaying a remote probe.
    local = eff_client.base_url.startswith(("http://127.0.0.1:", "http://localhost:"))
    probe_timeout = min(float(eff_client.timeout_sec or 15), 25.0 if local else 15.0)
    async_client = get_async_openai_client(eff_client, timeout_sec=probe_timeout)
    try:
        content: str | None = None
        for attempt_max_tokens in (512, 1536):
            _count_request("probe")
            resp = await async_client.chat.completions.create(
                model=eff_client.model,
                messages=[
                    {"role": "system", "content": "Return ONLY a minimal valid JSON object with no explanation."},
                    {"role": "user", "content": 'Return {"ok": true}'},
                ],
                response_format={"type": "json_object"},
                max_tokens=attempt_max_tokens,
                temperature=0,
                **_json_options(eff_client),
            )
            _count_tokens(resp)
            raw_content = resp.choices[0].message.content if resp.choices else None
            if raw_content and raw_content.strip():
                content = raw_content
                break

        if not content:
            cap = LLMCapability(
                probed=True,
                available=True,
                json_mode_supported=False,
                detail="JSON mode probe returned empty content",
            )
        else:
            parsed = json.loads(_strip_code_fence(content))
            if isinstance(parsed, dict):
                cap = LLMCapability(
                    probed=True,
                    available=True,
                    json_mode_supported=True,
                    detail=f"JSON mode supported ({eff_client.model})",
                )
            else:
                cap = LLMCapability(
                    probed=True,
                    available=True,
                    json_mode_supported=False,
                    detail="JSON mode probe returned non-object JSON",
                )
    except BadRequestError as exc:
        _mark_unreported()
        cap = LLMCapability(
            probed=True,
            available=True,
            json_mode_supported=False,
            detail=f"JSON mode unsupported ({type(exc).__name__})",
        )
    except Exception as exc:
        _mark_unreported()
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail=f"JSON mode probe failed ({type(exc).__name__})",
        )

    if cap.json_mode_supported:
        logger.info("LLM JSON mode probe ok: model=%s base_url=%s", eff_client.model, eff_client.base_url)
        _set_cached_capability(cache_key, cap, ttl_sec=None)
    else:
        logger.warning(
            "LLM JSON mode probe failed: model=%s base_url=%s detail=%s",
            eff_client.model, eff_client.base_url, cap.detail,
        )
        eff_ttl = PROBE_FAILURE_TTL_SEC if failure_ttl_sec is None else max(0.0, float(failure_ttl_sec))
        if eff_ttl > 0:
            _set_cached_capability(cache_key, cap, ttl_sec=eff_ttl)
        if usage is not None:
            usage["probe_failed"] = True
    return cap


def _record_failure(purpose: str, kind: str) -> None:
    usage = turn_usage.get()
    if usage is not None:
        usage.setdefault("failures", []).append({"stage": purpose, "kind": kind})


async def generate_json(
    system_prompt: str,
    user_prompt: str,
    *,
    client: LLMClient | None = None,
    timeout_sec: float | None = None,
    max_tokens: int | None = None,
    purpose: str = "query_spec",
) -> dict[str, Any] | None:
    """Request structured JSON object from LLM if JSON mode is supported; returns `dict | None`."""
    eff_client = client or LLMClient.from_settings()
    cap = await probe_json_mode(eff_client)
    if not cap.json_mode_supported:
        _record_failure(purpose, "probe_failed")
        return None

    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(eff_client.timeout_sec)
    async_client = get_async_openai_client(eff_client, timeout_sec=eff_timeout)
    try:
        req_kwargs: dict[str, Any] = {
            "model": eff_client.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        req_kwargs.update(_json_options(eff_client))
        if max_tokens is not None and int(max_tokens) > 0:
            req_kwargs["max_tokens"] = int(max_tokens)
        _count_request(purpose)
        resp = await async_client.chat.completions.create(**req_kwargs)
        _count_tokens(resp)
        content = resp.choices[0].message.content if resp.choices else None
        if not content or not content.strip():
            _record_failure(purpose, "empty")
            return None
        parsed = json.loads(_strip_code_fence(content))
        if not isinstance(parsed, dict):
            _record_failure(purpose, "invalid_json")
            return None
        return parsed
    except json.JSONDecodeError:
        _record_failure(purpose, "invalid_json")
        return None
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}".lower()
        kind = "timeout" if "timeout" in detail else ("rate_limit" if "rate limit" in detail or "429" in detail else "unavailable")
        logger.warning("LLM call failed: purpose=%s kind=%s error=%s", purpose, kind, type(exc).__name__)
        _record_failure(purpose, kind)
        _mark_unreported()
        return None


async def stream_text(
    system_prompt: str,
    user_prompt: str,
    *,
    client: LLMClient | None = None,
    timeout_sec: float | None = None,
    max_tokens: int | None = None,
    purpose: str = "present",
) -> AsyncIterator[str]:
    """Stream text delta chunks via OpenAI streaming (`stream=True`, `temperature=0.2`).

    Tracks `turn_usage` cleanly and stops gracefully on configuration or transport errors.
    """
    eff_client = client or LLMClient.from_settings()
    if not eff_client.is_configured:
        return

    cached = cached_json_mode_capability(eff_client)
    if cached is not None and not cached.available:
        return

    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(eff_client.timeout_sec)
    async_client = get_async_openai_client(eff_client, timeout_sec=eff_timeout)
    req_kwargs: dict[str, Any] = {
        "model": eff_client.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if max_tokens is not None and int(max_tokens) > 0:
        req_kwargs["max_tokens"] = int(max_tokens)

    _count_request(purpose)
    stream: Any = None
    reported_tokens: int | None = None
    try:
        try:
            stream = await async_client.chat.completions.create(**req_kwargs)
        except BadRequestError:
            req_kwargs.pop("stream_options", None)
            stream = await async_client.chat.completions.create(**req_kwargs)

        async for chunk in stream:
            stats = getattr(chunk, "usage", None)
            total = getattr(stats, "total_tokens", None) if stats is not None else None
            if isinstance(total, int):
                reported_tokens = total

            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            if isinstance(content, str) and content:
                yield content

        usage = turn_usage.get()
        if usage is not None:
            if isinstance(reported_tokens, int):
                usage["tokens"] += reported_tokens
            else:
                usage["tokens_reported"] = False
    except Exception:
        _mark_unreported()
        return
    finally:
        if stream is not None:
            close_fn = getattr(stream, "close", None) or getattr(stream, "aclose", None)
            if callable(close_fn):
                try:
                    maybe_coro = close_fn()
                    if inspect.isawaitable(maybe_coro):
                        await maybe_coro
                except Exception:
                    pass


__all__ = [
    "FALLBACK_NOTICE",
    "LLMCapability",
    "LLMClient",
    "PROBE_FAILURE_TTL_SEC",
    "cached_json_mode_capability",
    "close_llm_client_pool",
    "generate_json",
    "get_async_openai_client",
    "last_json_probe",
    "probe_json_mode",
    "reset_llm_capability_cache",
    "reset_llm_client_pool",
    "stream_text",
    "turn_usage",
]
