"""Wire-dialect adapters for decision endpoints.

Each adapter transforms the canonical ``predicate`` / ``choice`` / ``score``
vocabulary into one provider's request shape and normalizes its response:

- :class:`SystemOneAdapter` - TypeSafe Jev, ``POST /v1/systemone``.
- :class:`OpenAIAdapter` - OpenAI Decisions, ``POST /v1/decisions``.
- :class:`GeminiAdapter` - Gemini Decisions, ``POST /v1beta/decisions``.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping

from .base import (
    API_DIALECTS,
    DEFAULT_API,
    GEMINI,
    OPENAI,
    SYSTEM_ONE,
    BaseAdapter,
    normalize_api,
)
from .common import detect_api
from .gemini import GeminiAdapter
from .openai import OpenAIAdapter
from .system_one import SystemOneAdapter

_ADAPTERS: Dict[str, BaseAdapter] = {
    SYSTEM_ONE: SystemOneAdapter(),
    OPENAI: OpenAIAdapter(),
    GEMINI: GeminiAdapter(),
}


def get_adapter(api: Any = None) -> BaseAdapter:
    """Return the adapter for *api* (defaulting to System One)."""
    return _ADAPTERS[normalize_api(api)]


def detect_adapter(payload: Any) -> BaseAdapter:
    """Return the adapter that best matches a response *payload*."""
    if not isinstance(payload, Mapping):
        return get_adapter(DEFAULT_API)

    return get_adapter(detect_api(payload))


__all__ = [
    "API_DIALECTS",
    "DEFAULT_API",
    "GEMINI",
    "OPENAI",
    "SYSTEM_ONE",
    "BaseAdapter",
    "GeminiAdapter",
    "OpenAIAdapter",
    "SystemOneAdapter",
    "detect_adapter",
    "get_adapter",
    "normalize_api",
]
