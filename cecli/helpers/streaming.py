"""Shared streaming chunk accumulation helpers for cross-provider parity.

Mirrors the chunk-handling semantics of ``base_coder.show_send_output_stream``
and ``base_coder.consolidate_chunks`` so ``models.py``, ``base_coder.py``, and
``ComputerCoderPlanner`` share one implementation without circular imports.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional


class StreamResponseAccumulator:
    """Collect streamed chunks into a provider-agnostic assistant message."""

    def __init__(self) -> None:
        self.chunks: list[Any] = []
        self.chunk_index: int = 0
        self.content: str = ""
        self.reasoning_content: str = ""
        self.finish_reason: Optional[str] = None
        self.provider_specific_fields: Dict[str, Any] = {}
        self.last_usage_chunk: Any = None
        self.received_content: bool = False
        self.tool_calls_seen: bool = False
        self.function_call_seen: bool = False

    def feed(self, chunk: Any) -> tuple[str, str]:
        """Consume one streamed chunk and return ``(content_delta, reasoning_delta)``."""

        if chunk is None or isinstance(chunk, str):
            return ("", "")

        choice = _first_choice(chunk)

        if choice is None:
            return ("", "")

        reason = _field(choice, "finish_reason")

        if reason:
            self.finish_reason = str(reason)

        if _field(chunk, "usage") is not None:
            self.last_usage_chunk = chunk

        delta = _field(choice, "delta")

        if delta is not None:
            if _field(delta, "tool_calls"):
                self.tool_calls_seen = True
                self.received_content = True

            if _field(delta, "function_call"):
                self.function_call_seen = True
                self.received_content = True

            merge_provider_specific_fields(
                self.provider_specific_fields,
                _field(delta, "provider_specific_fields"),
            )

        content_delta = extract_stream_delta_content(chunk)
        reasoning_delta = extract_stream_delta_reasoning(chunk)

        if content_delta:
            self.content += content_delta
            self.received_content = True

        if reasoning_delta:
            self.reasoning_content += reasoning_delta
            self.received_content = True

        self.chunk_index += 1
        hidden_params = getattr(chunk, "_hidden_params", None)

        if isinstance(hidden_params, dict):
            hidden_params["created_at"] = self.chunk_index

        self.chunks.append(chunk)
        return (content_delta, reasoning_delta)

    def consolidate(self, *, stream: bool = True) -> Any:
        """Build a consolidated response object mirroring ``base_coder.consolidate_chunks``."""

        if not self.chunks:
            return None

        response = None

        if not stream:
            response = self.chunks[0]
        else:
            try:
                from cecli.llm import litellm

                response = litellm.stream_chunk_builder(self.chunks)
            except Exception:
                response = None

        if response is None:
            return None

        if self.last_usage_chunk is not None:
            last_usage = _field(self.last_usage_chunk, "usage")

            if last_usage is not None:
                try:
                    response.usage = last_usage
                except Exception:
                    pass

        choice = _first_choice(response)
        message = _field(choice, "message") if choice is not None else None

        if message is not None and self.provider_specific_fields:
            message_psf = _merge_provider_fields(
                _field(message, "provider_specific_fields"),
                self.provider_specific_fields,
                copy_existing=False,
            )

            try:
                message.provider_specific_fields = message_psf
            except Exception:
                if isinstance(message, dict):
                    message["provider_specific_fields"] = message_psf

        return response

    def build_message(
        self,
        content_override: Optional[str] = None,
        *,
        stream: bool = True,
    ) -> Dict[str, Any]:
        """Build an assistant message dict with full parity to ``base_coder``."""

        consolidated = self.consolidate(stream=stream)
        choice = _first_choice(consolidated) if consolidated is not None else None
        raw_message = _field(choice, "message") if choice is not None else None
        message: Dict[str, Any] = {}

        if raw_message is not None:
            if hasattr(raw_message, "model_dump"):
                try:
                    message = dict(raw_message.model_dump())
                except Exception:
                    message = {}
            elif isinstance(raw_message, Mapping):
                message = dict(raw_message)

        message["role"] = "assistant"

        if content_override is not None:
            message["content"] = content_override
        elif "content" in message:
            message["content"] = normalize_message_content(message["content"])
        else:
            message["content"] = self.content

        reasoning = message.get("reasoning_content")

        if reasoning is None:
            reasoning = message.get("reasoning")

        if not reasoning and self.reasoning_content:
            reasoning = self.reasoning_content

        if reasoning:
            message["reasoning_content"] = reasoning

        if self.provider_specific_fields:
            message["provider_specific_fields"] = _merge_provider_fields(
                message.get("provider_specific_fields"),
                self.provider_specific_fields,
                copy_existing=True,
            )

        return message


def merge_provider_specific_fields(
    target: Dict[str, Any],
    source: Any,
) -> Dict[str, Any]:
    """Merge provider-specific chunk metadata into ``target``.

    List values are concatenated in arrival order and dicts are updated so
    fields like ``reasoning_items`` and per-call signatures are never dropped
    by last-wins stream merging.
    """

    if not isinstance(source, Mapping):
        return target

    for key, value in source.items():
        if isinstance(value, list):
            target.setdefault(key, []).extend(value)
        elif key in target and isinstance(target[key], dict) and isinstance(value, dict):
            target[key].update(value)
        elif value is not None:
            target[key] = value

    return target


def extract_provider_specific_fields(chunks: Any) -> Dict[str, Any]:
    """Collect and merge ``delta.provider_specific_fields`` across ``chunks``."""

    merged: Dict[str, Any] = {}

    for chunk in chunks or ():
        try:
            choice = _first_choice(chunk)
            delta = _field(choice, "delta") if choice is not None else None

            if delta is not None:
                merge_provider_specific_fields(merged, _field(delta, "provider_specific_fields"))
        except (AttributeError, IndexError):
            continue

    return merged


def extract_message_reasoning(response: Any) -> str:
    """Return ``reasoning_content`` (or ``reasoning``) from a non-streaming response."""

    choice = _first_choice(response)
    message = _field(choice, "message") if choice is not None else None

    if message is None:
        return ""

    reasoning = _field(message, "reasoning_content")

    if reasoning is None:
        reasoning = _field(message, "reasoning")

    return str(reasoning or "")


def extract_stream_delta_content(chunk: Any) -> str:
    """Return normalized text content from a streamed chunk delta."""

    choice = _first_choice(chunk)
    delta = _field(choice, "delta") if choice is not None else None

    if delta is None:
        return ""

    return normalize_message_content(_field(delta, "content"))


def extract_stream_delta_reasoning(chunk: Any) -> str:
    """Return reasoning text from a streamed chunk delta (supporting ``reasoning`` alias)."""

    choice = _first_choice(chunk)
    delta = _field(choice, "delta") if choice is not None else None

    if delta is None:
        return ""

    reasoning = _field(delta, "reasoning_content")

    if reasoning is None:
        reasoning = _field(delta, "reasoning")

    return str(reasoning or "")


def normalize_message_content(content: Any) -> str:
    """Join list-based content blocks (``output_text`` or ``text``) into plain text."""

    if isinstance(content, list):
        output_text = "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "output_text"
        )

        if output_text:
            return output_text

        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "text"
        )

    return str(content or "")


def _first_choice(obj: Any) -> Any:
    choices = _field(obj, "choices")

    if not choices:
        return None

    return choices[0]


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None

    if isinstance(obj, Mapping):
        return obj.get(name)

    return getattr(obj, name, None)


def _merge_provider_fields(
    existing: Any,
    source: Dict[str, Any],
    *,
    copy_existing: bool,
) -> Dict[str, Any]:
    if isinstance(existing, dict):
        target = dict(existing) if copy_existing else existing
    else:
        target = {}

    target.update(source)

    return target
