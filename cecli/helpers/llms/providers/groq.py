"""Groq provider adapter for the llms package.

Groq speaks OpenAI-compatible /v1/chat/completions with Bearer auth, but its
endpoint validates the request body strictly. This adapter opts into the base
``strict_schema`` sanitizer (the OpenAI chat-completions message schema),
adds Groq-specific rejects that OpenAI allows (``refusal`` / ``audio``), and
removes the ``prompt_cache_key`` the shared builder would otherwise forward.
Groq returns reasoning in ``message.reasoning``, not ``reasoning_content``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .base import ProviderAdapter


class GroqProvider(ProviderAdapter):
    """Groq: Bearer auth + strict OpenAI chat schema (chat family only)."""

    provider: str = "groq"

    strict_schema: bool = True

    #: Groq rejects these even though OpenAI's chat schema allows them.
    unsupported_message_fields: Tuple[str, ...] = ("refusal", "audio")

    #: Groq rejects ``reasoning_content`` on replayed assistant turns (and the
    #: chat payload would otherwise inject it), so opt out of the echo.
    echoes_reasoning_content: bool = False

    def chat_payload(
        self,
        resolved: Dict[str, Any],
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        stream: bool,
        kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build the chat body without the unsupported ``prompt_cache_key``."""
        payload = super().chat_payload(resolved, messages, tools, stream, kwargs)

        payload.pop("prompt_cache_key", None)

        return payload


__all__ = ["GroqProvider"]
