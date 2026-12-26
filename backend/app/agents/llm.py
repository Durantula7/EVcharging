"""OpenAI-compatible LLM adapter with timeout & rule-template fallback (Owned by Role C)."""

from __future__ import annotations

from dataclasses import dataclass

FALLBACK_NOTICE = "未使用模型，按规则生成"


@dataclass
class LLMClient:
    """Thin adapter for OpenAI-compatible endpoints (DeepSeek / Qwen / Ollama / OpenAI)."""

    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    timeout_sec: int = 15

    def generate_sql(self, prompt: str) -> str:
        raise NotImplementedError("LLMClient.generate_sql is owned by Role C (Phase 5).")
