"""Endpoint configuration for decision calls.

Decision endpoints come in three wire dialects:

- ``system_one``: TypeSafe Jev (``POST /v1/systemone``) with a ``state`` plus a
  ``questions`` map whose yes/no type is ``noul``.
- ``openai``: OpenAI Decisions (``POST /v1/decisions``) with an ``input`` plus a
  ``questions`` array whose yes/no type is ``predicate``.
- ``gemini``: Gemini Decisions (``POST /v1beta/decisions``) with an ``input``
  plus a ``questions`` map whose yes/no type is ``noul``.

All dialects share the same config keys cecli uses for custom model providers
(``api_base`` / ``api_key_env`` / ``extra_headers``), so the ``decisions``
config-file key reads like a slimmed-down ``model-providers`` entry::

    decisions:
      api: system_one
      api_base: "http://127.0.0.1:8000"
      api_key_env: ["SYSTEM_ONE_API_KEY"]
      model_name: "von-latest"
      extra_headers:
        x-trace-id: "cecli"

Set ``api: openai`` or ``api: gemini`` to switch dialects::

    decisions:
      api: gemini
      api_base: "https://generativelanguage.googleapis.com"
      api_key_env: ["GEMINI_API_KEY"]
      model_name: "gemini-decision-1"

With no configuration the defaults are local and vendor neutral: only
``DECISIONS_*`` / ``SYSTEM_ONE_*`` environment variables are probed, so pointing
the helper at a hosted service or naming a different API-key variable is always
an explicit configuration choice rather than an implicit fallback.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from cecli.helpers.decisions.adapters import (
    API_DIALECTS,
    DEFAULT_API,
    GEMINI,
    OPENAI,
    SYSTEM_ONE,
    get_adapter,
    normalize_api,
)

#: Default endpoint: a locally served System One server.
DEFAULT_API_BASE = get_adapter(DEFAULT_API).default_api_base

#: Default model name per dialect.
DEFAULT_MODEL_NAMES = {api: get_adapter(api).default_model_name for api in API_DIALECTS}

#: Default model name (kept for callers that import it directly).
DEFAULT_MODEL_NAME = DEFAULT_MODEL_NAMES[DEFAULT_API]

#: Endpoint path for each dialect, appended to ``api_base``.
ENDPOINT_PATHS = {api: get_adapter(api).endpoint_path for api in API_DIALECTS}

#: Default endpoint path (kept for callers that import it directly).
ENDPOINT_PATH = ENDPOINT_PATHS[DEFAULT_API]

#: Environment variables probed for the dialect.
API_ENV_VARS = ("DECISIONS_API", "SYSTEM_ONE_API")

#: Environment variables probed for each dialect's endpoint base URL.
SYSTEM_ONE_BASE_URL_ENV_VARS = get_adapter(SYSTEM_ONE).base_url_env_vars
OPENAI_BASE_URL_ENV_VARS = get_adapter(OPENAI).base_url_env_vars
GEMINI_BASE_URL_ENV_VARS = get_adapter(GEMINI).base_url_env_vars

#: Environment variables probed for each dialect's API key, in priority order.
SYSTEM_ONE_API_KEY_ENV_VARS = get_adapter(SYSTEM_ONE).default_api_key_env
OPENAI_API_KEY_ENV_VARS = get_adapter(OPENAI).default_api_key_env
GEMINI_API_KEY_ENV_VARS = get_adapter(GEMINI).default_api_key_env

#: Environment variables probed for each dialect's model name.
SYSTEM_ONE_MODEL_ENV_VARS = get_adapter(SYSTEM_ONE).model_env_vars
OPENAI_MODEL_ENV_VARS = get_adapter(OPENAI).model_env_vars
GEMINI_MODEL_ENV_VARS = get_adapter(GEMINI).model_env_vars

#: Request timeout in seconds.
DEFAULT_TIMEOUT = 30.0

#: Accepted spellings for each config key (hyphen/underscore/camel variants).
_KEY_ALIASES: Dict[str, tuple[str, ...]] = {
    "api": ("api", "schema", "format", "dialect"),
    "api_base": ("api_base", "api-base", "base_url", "base-url"),
    "api_key_env": ("api_key_env", "api-key-env", "api_key_envs", "apiKeyEnv"),
    "model_name": ("model_name", "model-name", "model", "model_id", "model-id"),
    "extra_headers": ("extra_headers", "extra-headers", "headers", "default_headers"),
    "timeout": ("timeout", "request_timeout", "request-timeout"),
    "max_retries": ("max_retries", "max-retries", "retries"),
    "supports_images": (
        "supports_images",
        "supports-images",
        "supports_vision",
        "supports-vision",
        "images",
        "vision",
    ),
}


def _pick(raw: Dict[str, Any], canonical: str) -> Any:
    """Return the first alias present in *raw* for a canonical key."""
    for alias in _KEY_ALIASES.get(canonical, (canonical,)):
        if alias in raw:
            return raw[alias]

    return None


def _first_env(names) -> Optional[str]:
    """Return the first non-empty environment value among *names*."""
    if isinstance(names, str):
        names = [names]

    for name in names or ():
        value = os.environ.get(name)

        if value:
            return value

    return None


@dataclass
class DecisionsConfig:
    """Resolved configuration for one decision endpoint."""

    api: str = DEFAULT_API
    api_base: Optional[str] = None
    api_key_env: Optional[List[str]] = None
    model_name: Optional[str] = None
    extra_headers: Dict[str, str] = field(default_factory=dict)
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = 2
    supports_images: bool = True

    def __post_init__(self) -> None:
        """Normalize the dialect and fill unset fields from its defaults."""
        self.api = normalize_api(self.api)
        adapter = get_adapter(self.api)

        if not self.api_base:
            self.api_base = adapter.default_api_base

        if not self.api_key_env:
            self.api_key_env = list(adapter.default_api_key_env)

        if not self.model_name:
            self.model_name = adapter.default_model_name

        self.api_base = str(self.api_base).rstrip("/")
        self.supports_images = _as_bool(self.supports_images, True)

    @classmethod
    def from_dict(cls, raw: Optional[Dict[str, Any]]) -> "DecisionsConfig":
        """Build a config from a user supplied dict, filling gaps from env."""
        raw = raw if isinstance(raw, dict) else {}
        api = normalize_api(_pick(raw, "api") or _first_env(API_ENV_VARS))
        defaults = cls._env_defaults(api)

        api_base = _pick(raw, "api_base") or defaults["api_base"]

        key_env = _pick(raw, "api_key_env")

        if isinstance(key_env, str):
            key_env = [key_env]

        if not key_env:
            key_env = defaults["api_key_env"]

        model_name = _pick(raw, "model_name") or defaults["model_name"]

        extra_headers = _pick(raw, "extra_headers")

        if not isinstance(extra_headers, dict):
            extra_headers = {}

        timeout = _pick(raw, "timeout")
        timeout = DEFAULT_TIMEOUT if timeout is None else float(timeout)

        max_retries = _pick(raw, "max_retries")
        max_retries = 2 if max_retries is None else int(max_retries)

        supports_images = _pick(raw, "supports_images")
        supports_images = True if supports_images is None else _as_bool(supports_images, True)

        return cls(
            api=api,
            api_base=str(api_base).rstrip("/"),
            api_key_env=[str(name) for name in key_env],
            model_name=str(model_name),
            extra_headers={str(k): str(v) for k, v in extra_headers.items()},
            timeout=timeout,
            max_retries=max_retries,
            supports_images=supports_images,
        )

    @classmethod
    def from_env(cls) -> "DecisionsConfig":
        """Build a config from ``DECISIONS_*`` / dialect-specific variables."""
        api = normalize_api(_first_env(API_ENV_VARS))

        return cls(**cls._env_defaults(api))

    @classmethod
    def _env_defaults(cls, api: str) -> Dict[str, Any]:
        """Return the env-resolved defaults for *api*."""
        adapter = get_adapter(api)
        api_base = _first_env(adapter.base_url_env_vars) or adapter.default_api_base
        model_name = _first_env(adapter.model_env_vars) or adapter.default_model_name

        return {
            "api": api,
            "api_base": api_base.rstrip("/"),
            "api_key_env": list(adapter.default_api_key_env),
            "model_name": model_name,
            "timeout": DEFAULT_TIMEOUT,
            "max_retries": 2,
        }

    @property
    def endpoint_path(self) -> str:
        """Path appended to ``api_base`` for the selected dialect."""
        return get_adapter(self.api).endpoint_path

    @property
    def endpoint_url(self) -> str:
        """Full URL of the evaluation endpoint.

        ``api_base`` may be given with or without the version prefix; the
        trailing path segment is never duplicated.
        """
        base = self.api_base.rstrip("/")
        path = self.endpoint_path

        if base.endswith(path):
            return base

        version, _, tail = path.strip("/").partition("/")

        if tail and base.endswith(f"/{version}"):
            return f"{base}/{tail}"

        return f"{base}{path}"

    def resolve_api_key(self) -> Optional[str]:
        """Return the API key from the configured environment variables."""
        return _first_env(self.api_key_env)

    def build_headers(self, payload: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
        """Return request headers for the selected dialect."""
        return get_adapter(self.api).build_headers(
            self.resolve_api_key(), self.extra_headers, payload
        )


#: Config installed via ``--decisions`` / config file / :func:`configure`.
_active_config: Optional[DecisionsConfig] = None


def configure(raw: Any) -> Optional[DecisionsConfig]:
    """Install *raw* as the active endpoint config.

    Accepts a dict (from ``--decisions`` or a config file) or an existing
    :class:`DecisionsConfig`. Returns ``None`` when *raw* carries nothing
    usable so callers can tell a no-op apart from a real configuration.
    """
    global _active_config

    if isinstance(raw, DecisionsConfig):
        _active_config = raw
    elif isinstance(raw, dict):
        if not raw:
            return None

        _active_config = DecisionsConfig.from_dict(raw)
    else:
        return None

    return _active_config


def reset() -> None:
    """Drop the active config so lookups fall back to the environment."""
    global _active_config

    _active_config = None


def is_configured() -> bool:
    """Return whether an endpoint config was explicitly installed."""
    return _active_config is not None


def get_config() -> DecisionsConfig:
    """Return the active config, falling back to environment defaults."""
    return _active_config if _active_config is not None else DecisionsConfig.from_env()


def _as_bool(value: Any, default: bool) -> bool:
    """Coerce a config flag to bool, falling back to *default*."""
    if value is None:
        return default

    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        lowered = value.strip().lower()

        if lowered in ("1", "true", "yes", "on", "y"):
            return True

        if lowered in ("0", "false", "no", "off", "n"):
            return False

    return bool(value)
