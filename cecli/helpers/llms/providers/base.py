"""Extensible base shape for per-provider custom logic.

Each provider module in :mod:`cecli.helpers.llms.providers` subclasses
:class:`ProviderAdapter` and overrides only the hooks it needs (auth, header
injection, response repair, routing overrides). The default implementations
delegate to the generic family adapters in :mod:`cecli.helpers.llms.domains`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

#: Message fields accepted by the OpenAI chat-completions request schema, per
#: role. Providers with a strict validator set ``strict_schema = True`` to drop
#: every other field. Values are the OpenAI spec's ChatCompletionRequest*Message
#: properties (plus the deprecated ``function`` role).
OPENAI_CHAT_MESSAGE_FIELDS: Dict[str, Tuple[str, ...]] = {
    "developer": ("role", "content", "name"),
    "system": ("role", "content", "name"),
    "user": ("role", "content", "name"),
    "assistant": (
        "role",
        "content",
        "name",
        "refusal",
        "audio",
        "tool_calls",
        "function_call",
    ),
    "tool": ("role", "content", "tool_call_id"),
    "function": ("role", "content", "name"),
}

#: Fields accepted on an OpenAI chat tool call and its nested payloads.
OPENAI_CHAT_TOOL_CALL_FIELDS: Tuple[str, ...] = ("id", "type", "function", "custom")
OPENAI_CHAT_FUNCTION_FIELDS: Tuple[str, ...] = ("name", "arguments")
OPENAI_CHAT_CUSTOM_TOOL_FIELDS: Tuple[str, ...] = ("name", "input")


class ProviderAdapter:
    """Base shape for per-provider request/response customization.

    Concrete providers override the hooks they need:

    - :meth:`resolve_api_base` - endpoint selection (e.g. copilot reads the
      authenticated session's ``endpoints.api``).
    - :meth:`resolve_api_key` - key source (env, auth cache, oauth refresh).
    - :meth:`build_headers` - auth scheme + provider-specific headers.
    - :meth:`transform_messages` - transform the outgoing message body. Set
      ``strict_schema`` to strip chat requests down to the OpenAI
      chat-completions field set; ``unsupported_message_fields`` adds fields
      OpenAI allows but the provider still rejects.
    - :meth:`chat_url` / :meth:`chat_payload` / :meth:`chat_stream_json` /
      :meth:`parse_chat_response` / :meth:`parse_chat_chunk` - override the
      shared chat-family wire (e.g. Ollama's native ``/api/chat``).
    - :meth:`normalize` - post-process a family-normalized response
      (e.g. meta encrypted-reasoning marker).
    """

    #: Provider slug used by the registry (``openai``, ``github_copilot``, ...).
    provider: str = "openai"

    #: Whether prior-turn ``reasoning_content`` must be echoed back on assistant
    #: messages (DeepSeek thinking mode). Strict providers that reject the field
    #: (Mistral / Groq) set this False so the chat payload's coercer skips them.
    echoes_reasoning_content: bool = True

    #: Whether OPENAI_API_BASE/OPENAI_API_KEY may redirect this provider's chat
    #: request (see domains/chat.py). Native wires (Ollama) opt out.
    honors_openai_env_override: bool = True

    #: Strip outgoing chat messages to the OpenAI chat-completions schema.
    #: Only applies to the ``chat`` family (the OpenAI /chat/completions wire);
    #: models routed through responses/messages/gemini/etc. are untouched.
    strict_schema: bool = False

    #: Extra message fields to drop even though OpenAI's schema accepts them
    #: (e.g. Groq rejects ``refusal`` and ``audio``).
    unsupported_message_fields: Tuple[str, ...] = ()

    def resolve_api_base(self, resolved: Dict[str, Any]) -> str:
        """Return the api_base for a resolved config (default: as resolved)."""
        return resolved["api_base"]

    def resolve_api_key(self, resolved: Dict[str, Any], api_key: Optional[str]) -> Optional[str]:
        """Return the API key for a resolved config (default: env-based)."""
        from ..config import get_api_key

        return get_api_key(resolved, api_key)

    def build_headers(
        self,
        resolved: Dict[str, Any],
        key: Optional[str],
        family: str,
        headers: Dict[str, str],
    ) -> Dict[str, str]:
        """Return the merged request headers (default: Bearer + content-type)."""
        merged = dict(headers)

        if key:
            merged.setdefault("Authorization", f"Bearer {key}")

        merged.setdefault("Content-Type", "application/json")
        return merged

    def transform_messages(
        self, messages: List[Dict[str, Any]], family: str = "chat"
    ) -> List[Dict[str, Any]]:
        """Transform outgoing messages for ``family`` (default: no-op).

        Providers that set ``strict_schema`` get their chat messages reduced to
        the OpenAI chat-completions field set. The transform is chat-only: other
        families use different schemas and are returned untouched.
        """
        if not self.strict_schema or family != "chat":
            return messages

        return self._strip_to_openai_chat_schema(messages)

    def chat_url(self, resolved: Dict[str, Any], base: str) -> str:
        """Return the chat endpoint URL (default: OpenAI ``/chat/completions``)."""
        return f"{base}/chat/completions"

    def chat_payload(
        self,
        resolved: Dict[str, Any],
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        stream: bool,
        kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build the chat request body (default: OpenAI-compatible payload)."""
        from ..domains.chat import chat_payload

        return chat_payload(resolved, messages, tools, stream, kwargs)

    def chat_stream_json(self, resp: Any) -> Any:
        """Yield parsed JSON objects from a chat stream (default: SSE lines)."""
        from ..utils import sse_json_lines

        return sse_json_lines(resp)

    def parse_chat_response(self, data: Dict[str, Any], resolved: Dict[str, Any]) -> Any:
        """Normalize a chat response (default: OpenAI-compatible parser)."""
        from ..domains.chat import normalize_chat_response

        return normalize_chat_response(data, resolved["model"])

    def parse_chat_chunk(self, data: Dict[str, Any]) -> Any:
        """Normalize one streamed chat chunk (default: OpenAI-compatible parser)."""
        from ..domains.chat import parse_chat_chunk

        return parse_chat_chunk(data)

    def normalize(
        self,
        family: str,
        data: Any,
        resolved: Dict[str, Any],
    ) -> Any:
        """Post-process a normalized response (default: no-op)."""
        return data

    def _strip_to_openai_chat_schema(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Drop fields outside the OpenAI chat request schema."""
        changed = False
        out: List[Dict[str, Any]] = []

        for msg in messages:
            cleaned = self._clean_message(msg)

            if cleaned is not None:
                out.append(cleaned)
                changed = True
            else:
                out.append(msg)

        return out if changed else messages

    def _clean_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return a schema-clean copy of ``msg``, or ``None`` when unchanged."""
        if not isinstance(msg, dict):
            return None

        allowed = OPENAI_CHAT_MESSAGE_FIELDS.get(msg.get("role"))

        if allowed is None:
            return None

        cleaned = {key: msg[key] for key in allowed if key in msg}
        changed = cleaned != msg

        for key in self.unsupported_message_fields:
            if key in cleaned:
                cleaned.pop(key)
                changed = True

        for key in ("tool_calls", "function_call"):
            if key in cleaned and cleaned[key] is None:
                cleaned.pop(key)
                changed = True

        tool_calls = cleaned.get("tool_calls")

        if isinstance(tool_calls, list):
            cleaned_calls = [self._clean_tool_call(tc) for tc in tool_calls]

            if cleaned_calls != tool_calls:
                cleaned["tool_calls"] = cleaned_calls
                changed = True

        return cleaned if changed else None

    def _clean_tool_call(self, tc: Any) -> Any:
        """Keep only the OpenAI tool-call properties."""
        if not isinstance(tc, dict):
            return tc

        cleaned = {key: tc[key] for key in OPENAI_CHAT_TOOL_CALL_FIELDS if key in tc}
        function = tc.get("function")
        custom = tc.get("custom")

        if isinstance(function, dict):
            cleaned["function"] = {
                key: function[key] for key in OPENAI_CHAT_FUNCTION_FIELDS if key in function
            }

        if isinstance(custom, dict):
            cleaned["custom"] = {
                key: custom[key] for key in OPENAI_CHAT_CUSTOM_TOOL_FIELDS if key in custom
            }

        return cleaned if cleaned != tc else tc


__all__ = ["ProviderAdapter"]
