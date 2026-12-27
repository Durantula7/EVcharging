"""OpenAI-compatible LLM adapter with JSON-mode startup probe & rule-template fallback (Owned by Role C)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI, BadRequestError, OpenAI

from app.agents.settings import AgentSettings, get_agent_settings

FALLBACK_NOTICE = "未使用模型，按规则生成"


@dataclass(frozen=True)
class LLMCapability:
    """Cached JSON-mode capability probe result for the configured LLM endpoint."""

    probed: bool
    available: bool
    json_mode_supported: bool
    detail: str


_CAPABILITY_CACHE: dict[tuple[bool, str, str, str], LLMCapability] = {}


def reset_llm_capability_cache() -> None:
    """Clear cached JSON-mode capability probes (intended for unit tests)."""
    _CAPABILITY_CACHE.clear()


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else stripped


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

    @classmethod
    def from_settings(cls, settings: AgentSettings | None = None) -> "LLMClient":
        cfg = settings or get_agent_settings()
        return cls(
            enabled=cfg.llm_enabled,
            base_url=cfg.llm_base_url or "https://api.openai.com/v1",
            model=cfg.llm_model or "gpt-4o-mini",
            timeout_sec=cfg.llm_timeout_sec,
            api_key=cfg.llm_api_key or "",
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.enabled and _is_valid_key(self.api_key))

    def generate_sql(self, prompt: str) -> str:
        """Synchronous SQL completion helper; raises RuntimeError when LLM is disabled/unconfigured."""
        if not self.is_configured:
            raise RuntimeError("LLM 未启用或未配置有效 API Key")
        client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=float(self.timeout_sec),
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


def last_json_probe() -> LLMCapability | None:
    client = LLMClient.from_settings()
    return _CAPABILITY_CACHE.get((client.enabled, client.base_url, client.model, client.api_key))


async def probe_json_mode(client: LLMClient | None = None) -> LLMCapability:
    """Probe `response_format={'type': 'json_object'}` once and cache; never raises."""
    eff_client = client or LLMClient.from_settings()
    cache_key = (
        eff_client.enabled,
        eff_client.base_url,
        eff_client.model,
        eff_client.api_key,
    )
    cached = _CAPABILITY_CACHE.get(cache_key)
    if cached and cached.json_mode_supported:
        return cached

    if not eff_client.enabled:
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail="LLM_ENABLED=false",
        )
        _CAPABILITY_CACHE[cache_key] = cap
        return cap

    if not _is_valid_key(eff_client.api_key):
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail="未配置有效 LLM API Key",
        )
        _CAPABILITY_CACHE[cache_key] = cap
        return cap

    # Allow a cold local model to load on CPU without delaying a remote probe.
    local = eff_client.base_url.startswith(("http://127.0.0.1:", "http://localhost:"))
    probe_timeout = min(float(eff_client.timeout_sec or 15), 25.0 if local else 15.0)
    async_client = AsyncOpenAI(
        api_key=eff_client.api_key,
        base_url=eff_client.base_url,
        timeout=probe_timeout,
        max_retries=0,
    )
    should_cache = False
    try:
        content: str | None = None
        for attempt_max_tokens in (512, 1536):
            resp = await async_client.chat.completions.create(
                model=eff_client.model,
                messages=[
                    {"role": "system", "content": "Return ONLY a minimal valid JSON object with no explanation."},
                    {"role": "user", "content": 'Return {"ok": true}'},
                ],
                response_format={"type": "json_object"},
                max_tokens=attempt_max_tokens,
                temperature=0,
            )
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
            should_cache = False
        else:
            parsed = json.loads(_strip_code_fence(content))
            if isinstance(parsed, dict):
                cap = LLMCapability(
                    probed=True,
                    available=True,
                    json_mode_supported=True,
                    detail=f"JSON mode supported ({eff_client.model})",
                )
                should_cache = True
            else:
                cap = LLMCapability(
                    probed=True,
                    available=True,
                    json_mode_supported=False,
                    detail="JSON mode probe returned non-object JSON",
                )
                should_cache = False
    except BadRequestError as exc:
        cap = LLMCapability(
            probed=True,
            available=True,
            json_mode_supported=False,
            detail=f"JSON mode unsupported ({type(exc).__name__})",
        )
        should_cache = True
    except Exception as exc:
        cap = LLMCapability(
            probed=True,
            available=False,
            json_mode_supported=False,
            detail=f"JSON mode probe failed ({type(exc).__name__})",
        )
        should_cache = False
    finally:
        try:
            await async_client.close()
        except Exception:
            pass

    if should_cache:
        _CAPABILITY_CACHE[cache_key] = cap
    return cap


async def generate_json(
    system_prompt: str,
    user_prompt: str,
    *,
    client: LLMClient | None = None,
    timeout_sec: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any] | None:
    """Request structured JSON object from LLM if JSON mode is supported; returns `dict | None`."""
    eff_client = client or LLMClient.from_settings()
    cap = await probe_json_mode(eff_client)
    if not cap.json_mode_supported:
        return None

    eff_timeout = float(timeout_sec) if timeout_sec is not None else float(eff_client.timeout_sec)
    async_client = AsyncOpenAI(
        api_key=eff_client.api_key,
        base_url=eff_client.base_url,
        timeout=eff_timeout,
        max_retries=0,
    )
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
        if max_tokens is not None and int(max_tokens) > 0:
            req_kwargs["max_tokens"] = int(max_tokens)
        resp = await async_client.chat.completions.create(**req_kwargs)
        content = resp.choices[0].message.content if resp.choices else None
        if not content:
            return None
        parsed = json.loads(_strip_code_fence(content))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None
    finally:
        try:
            await async_client.close()
        except Exception:
            pass


__all__ = [
    "FALLBACK_NOTICE",
    "LLMCapability",
    "LLMClient",
    "generate_json",
    "probe_json_mode",
    "reset_llm_capability_cache",
]
