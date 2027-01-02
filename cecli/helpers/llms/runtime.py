"""Runtime knobs for the llms package (import-light, no heavy deps).

The dispatcher and domain adapters read :data:`VERIFY_SSL` when constructing
httpx clients so ``--no-verify-ssl`` keeps working after the litellm swap
(litellm previously patched ``client_session``/``aclient_session`` globals).

``make_client`` additionally attaches a response hook that appends the body of
any 4xx/5xx response to :data:`ERROR_LOG_PATH` (``.cecli/logs/requests-errors.log``)
so failed provider requests stay diagnosable after the fact.
"""

from __future__ import annotations

import asyncio
import os
import ssl
import threading
import time
import weakref
from typing import Any, Dict

from cecli.http import httpx

#: Global TLS verification flag; set False for ``--no-verify-ssl``.
VERIFY_SSL = True

#: Append-only destination for 4xx/5xx response bodies.
ERROR_LOG_PATH = ".cecli/logs/requests-errors.log"

#: Serializes appends from concurrent sync/async hooks (writes are tiny).
_ERROR_LOG_LOCK = threading.Lock()

#: Maximum decoded body size kept per record.
_MAX_LOGGED_BODY = 64 * 1024

_POOL_LOCK = threading.Lock()
_CLIENT_POOLS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, Dict[tuple[Any, ...], httpx.AsyncClient]
] = weakref.WeakKeyDictionary()
_DEFAULT_LIMITS = httpx.Limits(max_keepalive_connections=16, keepalive_expiry=60.0)


def set_verify_ssl(verify: bool) -> None:
    """Set whether outbound httpx clients verify TLS certificates."""
    global VERIFY_SSL

    VERIFY_SSL = bool(verify)


def make_client(timeout: float, **kwargs: Any) -> Any:
    """Create an httpx AsyncClient, retrying once on the OpenSSL first-init flake.

    On some platforms (observed: WSL2 + OpenSSL 3.5 + Python 3.14) the very
    first ``ssl.create_default_context(cafile=...)`` in a fresh process can
    fail with ``ssl.SSLError`` (``[CONF: MODULE_INITIALIZATION_ERROR]`` /
    "unknown error (0x0)") because the OpenSSL CONF module races its lazy
    initialization. A second attempt succeeds. Retrying keeps per-request
    httpx clients reliable whether or not truststore has been injected.

    A response hook is always attached so 4xx/5xx bodies land in
    :data:`ERROR_LOG_PATH`; caller-supplied ``event_hooks`` are preserved.
    """
    caller_hooks = kwargs.pop("event_hooks", None)
    hooks = dict(caller_hooks or {})
    hooks["response"] = [*hooks.get("response", []), _log_error_response]

    pool_key = _pool_key(kwargs) if not caller_hooks else None

    if pool_key is not None:
        loop = _running_loop()

        if loop is not None:
            client = _get_or_create_pooled_client(loop, pool_key, hooks, kwargs)
            return _PooledClientLease(client, timeout)

    try:
        return httpx.AsyncClient(timeout=timeout, event_hooks=hooks, **kwargs)

    except ssl.SSLError:
        return httpx.AsyncClient(timeout=timeout, event_hooks=hooks, **kwargs)


def log_error_response(response: Any) -> None:
    """Sync httpx response hook: append 4xx/5xx bodies to :data:`ERROR_LOG_PATH`."""

    if response.status_code < 400:
        return

    try:
        response.read()
        body = response.text

    except Exception:
        body = "<body unavailable>"

    _append_error_record(response, body)


def request_timeout(kwargs: Dict[str, Any], default: float) -> float:
    """Resolve the HTTP client timeout from request kwargs.

    ``timeout`` is a transport setting configured by the caller (see
    ``cecli.models``); it must reach the httpx client without entering the
    provider request body. Falls back to ``default`` when unset or invalid.
    """
    try:
        return float(kwargs.get("timeout") or default)

    except (TypeError, ValueError):
        return default


async def _log_error_response(response: Any) -> None:
    """Async httpx response hook: append 4xx/5xx bodies to :data:`ERROR_LOG_PATH`.

    Reading the body here also makes it available to the caller's later
    ``raise_for_status()``/error handling; streaming error responses are
    otherwise left unread.
    """

    if response.status_code < 400:
        return

    try:
        await response.aread()
        body = response.text

    except Exception:
        body = "<body unavailable>"

    _append_error_record(response, body)


def _append_error_record(response: Any, body: str) -> None:
    """Append one error record; logging failures never reach the request path."""

    request = response.request
    body = body or ""

    if len(body) > _MAX_LOGGED_BODY:
        body = f"{body[:_MAX_LOGGED_BODY]}\n<truncated>"

    record = (
        f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"{getattr(request, 'method', '?')} {getattr(request, 'url', '?')} -> "
        f"{response.status_code}\n{body}\n{'-' * 80}\n"
    )

    try:
        os.makedirs(os.path.dirname(ERROR_LOG_PATH), exist_ok=True)

        with _ERROR_LOG_LOCK, open(ERROR_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(record)

    except Exception:
        pass


class _PooledClientLease:
    """Async context manager borrowing a shared ``httpx.AsyncClient`` without closing it."""

    def __init__(self, client: httpx.AsyncClient, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    async def __aenter__(self) -> "_PooledClientLease":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def stream(self, method: str, url: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._client.stream(method, url, **kwargs)

    def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._client.request(method, url, **kwargs)

    def post(self, url: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._client.post(url, **kwargs)

    def get(self, url: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return self._client.get(url, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _pool_key(kwargs: Dict[str, Any]) -> tuple[Any, ...] | None:
    if not set(kwargs).issubset({"verify", "follow_redirects", "http2", "trust_env"}):
        return None

    verify = kwargs.get("verify", True)

    if not isinstance(verify, (bool, str)):
        return None

    return (
        verify,
        bool(kwargs.get("follow_redirects", False)),
        bool(kwargs.get("http2", False)),
        bool(kwargs.get("trust_env", True)),
    )


def _get_or_create_pooled_client(
    loop: asyncio.AbstractEventLoop,
    pool_key: tuple[Any, ...],
    hooks: Dict[str, Any],
    kwargs: Dict[str, Any],
) -> httpx.AsyncClient:
    with _POOL_LOCK:
        per_loop = _CLIENT_POOLS.setdefault(loop, {})
        existing = per_loop.get(pool_key)

        if existing is not None and not existing.is_closed:
            return existing

        try:
            client = httpx.AsyncClient(
                event_hooks=hooks,
                limits=_DEFAULT_LIMITS,
                **kwargs,
            )
        except ssl.SSLError:
            client = httpx.AsyncClient(
                event_hooks=hooks,
                limits=_DEFAULT_LIMITS,
                **kwargs,
            )

        per_loop[pool_key] = client
        return client


__all__ = [
    "ERROR_LOG_PATH",
    "VERIFY_SSL",
    "log_error_response",
    "make_client",
    "request_timeout",
    "set_verify_ssl",
]
