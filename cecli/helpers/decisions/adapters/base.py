"""Shared adapter contract and decision dialect constants.

An adapter owns one wire dialect: its endpoint metadata, request
transformations, and response normalization. :mod:`cecli.helpers.decisions`
only speaks the canonical vocabulary (``predicate`` / ``choice`` / ``score``)
and delegates the dialect-specific work here.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

#: System One (TypeSafe Jev) wire dialect.
SYSTEM_ONE = "system_one"

#: OpenAI Decisions wire dialect.
OPENAI = "openai"

#: Google Gemini Decisions wire dialect.
GEMINI = "gemini"

#: Supported decision wire dialects.
API_DIALECTS = (SYSTEM_ONE, OPENAI, GEMINI)

#: Default dialect.
DEFAULT_API = SYSTEM_ONE

#: Recognized spellings for the dialect selector.
_API_ALIASES = {
    "system_one": SYSTEM_ONE,
    "system-one": SYSTEM_ONE,
    "systemone": SYSTEM_ONE,
    "jev": SYSTEM_ONE,
    "typesafe": SYSTEM_ONE,
    "openai": OPENAI,
    "openai_decisions": OPENAI,
    "openai-decisions": OPENAI,
    "decisions": OPENAI,
    "gemini": GEMINI,
    "google": GEMINI,
    "google_gemini": GEMINI,
    "google-gemini": GEMINI,
    "gemini_decisions": GEMINI,
    "gemini-decisions": GEMINI,
}


def normalize_api(value: Any) -> str:
    """Return a canonical dialect name for *value*.

    Raises:
        ValueError: If *value* names an unsupported dialect.
    """
    if value is None or str(value).strip() == "":
        return DEFAULT_API

    key = str(value).strip().lower().replace(" ", "_")
    dialect = _API_ALIASES.get(key)

    if dialect is None:
        raise ValueError(
            f"Unknown decisions api {value!r}; expected one of {', '.join(API_DIALECTS)}"
        )

    return dialect


class BaseAdapter:
    """One wire dialect: endpoint metadata plus request/response transforms."""

    api: str = ""
    endpoint_path: str = ""
    default_api_base: str = ""
    default_model_name: str = ""
    default_api_key_env: Tuple[str, ...] = ()
    base_url_env_vars: Tuple[str, ...] = ()
    model_env_vars: Tuple[str, ...] = ()

    def build_headers(
        self,
        api_key: Optional[str],
        extra_headers: Mapping[str, str],
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, str]:
        """Return request headers for this dialect."""
        headers = {"Content-Type": "application/json"}

        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        headers.update(extra_headers)

        return headers

    def build_payload(
        self,
        state: Any,
        questions: Mapping[str, Dict[str, Any]],
        model: str,
        supports_images: bool = True,
    ) -> Dict[str, Any]:
        """Build the request body for this dialect."""
        raise NotImplementedError

    def parse_response(self, payload: Mapping[str, Any]) -> Any:
        """Parse a response body into a canonical ``DecisionsResponse``."""
        from cecli.helpers.decisions import types

        response = types.parse_response_body(payload)
        from .common import normalize_usage

        response.usage = normalize_usage(response.usage)

        return response
