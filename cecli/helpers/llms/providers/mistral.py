"""Mistral provider adapter for the llms package.

Mistral speaks OpenAI-compatible /v1/chat/completions with Bearer auth, but its
request body is validated by a strict Pydantic schema that rejects fields the
generic OpenAI-compatible wire tolerates. This adapter opts into the base
``strict_schema`` sanitizer (chat family only) and additionally drops
``function_call``, which OpenAI's schema allows but Mistral rejects.

On the response side Mistral streams ``content`` as a list of typed parts
(``thinking`` / ``text``); :meth:`normalize` flattens those into the generic
``text`` / ``reasoning`` fields so the shared chat parser stays provider-agnostic.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from ..types import CompletionChunk, CompletionResponse
from .base import ProviderAdapter


class MistralProvider(ProviderAdapter):
    """Mistral: Bearer auth + strict OpenAI chat schema (chat family only)."""

    provider: str = "mistral"

    strict_schema: bool = True

    #: Mistral rejects this even though OpenAI's chat schema allows it.
    unsupported_message_fields: Tuple[str, ...] = ("function_call",)

    #: The chat payload must not inject prior-turn ``reasoning_content``.
    echoes_reasoning_content: bool = False

    def normalize(self, family: str, data: Any, resolved: Dict[str, Any]) -> Any:
        """Flatten Mistral's typed content parts into the generic shape.

        Mistral streams ``content`` as a list of typed parts, carrying reasoning
        in ``{"type": "thinking", "thinking": [...]}`` blocks alongside
        ``{"type": "text", ...}`` ones. The generic OpenAI-compatible parser
        treats that list as opaque text, which then crashes consumers that
        concatenate it as a string. Move thinking parts onto ``reasoning``
        (stream) / ``reasoning_content`` and join text parts into plain text.
        """
        if family != "chat":
            return data

        if isinstance(data, CompletionChunk):
            return self._normalize_chunk(data)

        if isinstance(data, CompletionResponse):
            return self._normalize_response(data)

        return data

    def _normalize_chunk(self, chunk: CompletionChunk) -> CompletionChunk:
        """Flatten a streamed chunk's typed ``content`` parts."""
        text, reasoning = self._split_content(chunk.text)
        chunk.text = text

        if reasoning:
            chunk.reasoning = (chunk.reasoning or "") + reasoning

        return chunk

    def _normalize_response(self, response: CompletionResponse) -> CompletionResponse:
        """Flatten typed ``content`` parts on each choice's message."""
        for choice in response.choices:
            message = choice.message
            content = message.content

            if isinstance(content, list):
                text, reasoning = self._split_content(content)
                message.content = text or None

                if reasoning:
                    message.reasoning_content = (message.reasoning_content or "") + reasoning

            if isinstance(message.reasoning_content, list):
                text, reasoning = self._split_content(message.reasoning_content)
                message.reasoning_content = text or reasoning

        return response

    def _split_content(self, content: Any) -> Tuple[str, str]:
        """Split a Mistral ``content`` value into ``(text, reasoning)``."""
        if isinstance(content, str):
            return content, ""

        if not isinstance(content, list):
            return "", ""

        texts: List[str] = []
        reasonings: List[str] = []

        for part in content:
            if not isinstance(part, dict):
                continue

            part_type = part.get("type")

            if part_type == "thinking":
                reasonings.append(self._flatten_thinking(part.get("thinking")))
            elif part_type == "text":
                text = part.get("text")

                if isinstance(text, str):
                    texts.append(text)

        return "".join(texts), "".join(reasonings)

    def _flatten_thinking(self, thinking: Any) -> str:
        """Join a thinking block (a string or a list of text parts)."""
        if isinstance(thinking, str):
            return thinking

        if not isinstance(thinking, list):
            return ""

        return "".join(item.get("text") or "" for item in thinking if isinstance(item, dict))


__all__ = ["MistralProvider"]
