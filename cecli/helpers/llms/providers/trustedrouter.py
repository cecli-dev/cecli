"""TrustedRouter provider adapter for the llms package.

TrustedRouter speaks OpenAI-compatible /v1/chat/completions with Bearer auth,
so the base adapter's defaults apply. It additionally sends ``X-Title`` so
TrustedRouter can tell which app a request came from.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .base import ProviderAdapter

_APP_TITLE = "cecli"


class TrustedRouterProvider(ProviderAdapter):
    """TrustedRouter: Bearer auth + app title."""

    provider: str = "trustedrouter"

    #: A leftover OPENAI_API_BASE must not receive the TrustedRouter key.
    honors_openai_env_override: bool = False

    def build_headers(
        self,
        resolved: Dict[str, Any],
        key: Optional[str],
        family: str,
        headers: Dict[str, str],
    ) -> Dict[str, str]:
        """Add the app title (an explicit one wins)."""
        merged = super().build_headers(resolved, key, family, headers)

        merged.setdefault("X-Title", _APP_TITLE)

        return merged


__all__ = ["TrustedRouterProvider"]
