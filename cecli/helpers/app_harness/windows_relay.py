"""Stdlib-only stdin/stdout HTTP relay for the app-harness bridge.

This module is executed by a Windows Python started from WSL via ``python -c``.
It reads one JSON request per line, forwards it to the Windows loopback bridge
using urllib, and writes one JSON response per line. It intentionally imports
only the standard library so it can run without the rest of cecli on sys.path.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from typing import Any

_BRIDGE_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}

DEFAULT_TIMEOUT_MS = 30_000
_REFUSED_ERRNOS = (111, 10061)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the bridge token cannot be forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> int:
    """Serve JSON-line requests from stdin until the pipe closes."""

    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    stdout = getattr(sys.stdout, "buffer", sys.stdout)

    while True:
        line = stdin.readline()

        if not line:
            break

        if isinstance(line, str):
            line = line.encode("utf-8")

        response = _respond(line)

        try:
            raw_body = response.pop("_raw_body", None)

            if isinstance(raw_body, (bytes, bytearray)):
                response["body_len"] = len(raw_body)
                stdout.write(json.dumps(response, ensure_ascii=True).encode("utf-8") + b"\n")
                stdout.write(raw_body)
            else:
                stdout.write(json.dumps(response, ensure_ascii=True).encode("utf-8") + b"\n")
            stdout.flush()
        except (BrokenPipeError, OSError):
            break

    return 0


def _respond(line: bytes) -> dict[str, Any]:
    """Decode one request line and return its response object."""

    text = line.strip()

    if not text:
        return _error(None, "invalid_request", "empty request")

    try:
        request = json.loads(text.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _error(None, "invalid_request", f"invalid JSON request: {exc}")

    if not isinstance(request, dict):
        return _error(None, "invalid_request", "request must be a JSON object")

    return handle_request(request)


def handle_request(request: dict[str, Any]) -> dict[str, Any]:
    """Handle one decoded relay request and return a JSON-serializable response."""

    request_id = request.get("id")

    if request.get("op") == "ping":
        return {"id": request_id, "ok": True, "pong": True}

    method = str(request.get("method") or "GET").upper()
    path = str(request.get("path") or "")

    if not path.startswith("/"):
        path = f"/{path}"

    try:
        host, port, token = _bridge_target(request)
    except ValueError as exc:
        return _error(request_id, "invalid_request", str(exc))

    payload = request.get("payload")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    timeout = _timeout_seconds(request.get("timeout_ms"))

    return _send_request_fast(request_id, host, port, path, method, data, token, timeout)


def _send_request_fast(
    request_id: Any,
    host: str,
    port: int,
    path: str,
    method: str,
    data: bytes | None,
    token: str,
    timeout: float,
) -> dict[str, Any]:
    headers = {
        "X-Cecli-Token": token,
        "Content-Type": "application/json",
        "Accept": "application/json, image/png",
        "Connection": "close",
    }
    conn: http.client.HTTPConnection | None = None

    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        body = response.read()
        status = int(response.status)
        reason = str(response.reason or "")

        if status >= 400:
            return _error(
                request_id,
                "http",
                f"bridge HTTP error {status}: {reason}",
                status=status,
                reason=reason,
                body=body,
            )

        return {
            "id": request_id,
            "ok": True,
            "status": status,
            "reason": reason,
            **({"_raw_body": body} if len(body) > 1024 else {"body_b64": _encode_body(body)}),
        }
    except (TimeoutError, socket.timeout) as exc:
        return _error(request_id, "timeout", str(exc) or "the bridge timed out")
    except OSError as exc:
        kind = "connection_refused" if _is_refused(exc) else "connect_failed"
        return _error(request_id, kind, str(exc))
    except Exception as exc:
        return _error(request_id, "internal", f"relay failed: {exc}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _send_request(
    request_id: Any,
    url: str,
    method: str,
    data: bytes | None,
    token: str,
    timeout: float,
) -> dict[str, Any]:
    urllib_request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "X-Cecli-Token": token,
            "Content-Type": "application/json",
            "Accept": "application/json, image/png",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    try:
        with opener.open(urllib_request, timeout=timeout) as response:
            body = response.read()
            return {
                "id": request_id,
                "ok": True,
                "status": int(getattr(response, "status", 200)),
                "reason": str(getattr(response, "reason", "") or ""),
                "body_b64": _encode_body(body),
            }
    except urllib.error.HTTPError as exc:
        body = _read_error_body(exc)

        return _error(
            request_id,
            "http",
            f"bridge HTTP error {exc.code}: {exc.reason}",
            status=int(exc.code),
            reason=str(exc.reason or ""),
            body=body,
        )
    except urllib.error.URLError as exc:
        kind = _urlerror_kind(exc.reason)

        return _error(request_id, kind, str(exc.reason))
    except (TimeoutError, socket.timeout) as exc:
        return _error(request_id, "timeout", str(exc) or "the bridge timed out")
    except OSError as exc:
        kind = "connection_refused" if _is_refused(exc) else "connect_failed"

        return _error(request_id, kind, str(exc))
    except Exception as exc:
        return _error(request_id, "internal", f"relay failed: {exc}")


def _bridge_target(request: dict[str, Any]) -> tuple[str, int, str]:
    """Resolve host, port, and token from the request or its bridge.json."""

    target = request.get("bridge") or {}

    if not isinstance(target, dict):
        target = {}

    host = str(target.get("host") or "127.0.0.1")
    port = _as_int(target.get("port"))
    token = str(target.get("token") or "")
    bridge_file = request.get("bridge_file")

    if bridge_file:
        data = _read_bridge_file(str(bridge_file))

        if data is not None:
            file_host = str(data.get("host") or "127.0.0.1")
            file_port = _as_int(data.get("port"))
            file_token = str(data.get("token") or "")

            if file_port > 0 and file_token:
                host, port, token = file_host, file_port, file_token

    if port <= 0 or not token:
        raise ValueError("bridge.json is missing a port or token")

    return host, port, token


def _read_bridge_file(path: str) -> dict[str, Any] | None:
    """Read bridge.json from ``path``, returning ``None`` when unreadable."""

    expanded = os.path.expandvars(os.path.expanduser(path))

    try:
        mtime_ns = os.stat(expanded).st_mtime_ns
    except OSError:
        _BRIDGE_CACHE.pop(expanded, None)
        return None

    cached = _BRIDGE_CACHE.get(expanded)

    if cached is not None and cached[0] == mtime_ns:
        return cached[1]

    try:
        with open(expanded, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(data, dict):
        return None

    _BRIDGE_CACHE[expanded] = (mtime_ns, data)
    return data


def _read_error_body(exc: urllib.error.HTTPError) -> bytes:
    """Read an HTTP error body without letting read failures escape."""

    try:
        return exc.read()
    except OSError:
        return b""


def _urlerror_kind(reason: Any) -> str:
    """Classify a URLError reason as timeout, refusal, or generic failure."""

    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "timeout"

    if _is_refused(reason):
        return "connection_refused"

    if "refused" in str(reason).casefold():
        return "connection_refused"

    return "connect_failed"


def _is_refused(error: Any) -> bool:
    """Return whether an exception represents a refused connection."""

    if isinstance(error, ConnectionRefusedError):
        return True

    return getattr(error, "errno", None) in _REFUSED_ERRNOS


def _encode_body(body: bytes) -> str:
    return base64.b64encode(body).decode("ascii")


def _error(
    request_id: Any,
    kind: str,
    message: str,
    *,
    status: int | None = None,
    reason: str = "",
    body: bytes = b"",
) -> dict[str, Any]:
    """Build a structured error response."""

    error: dict[str, Any] = {"kind": kind, "message": message}

    if status is not None:
        error["status"] = status
        error["reason"] = reason
        error["body_b64"] = _encode_body(body)

    return {"id": request_id, "ok": False, "error": error}


def _timeout_seconds(value: Any) -> float:
    """Return a positive timeout in seconds for a millisecond setting."""

    milliseconds = _as_int(value, default=DEFAULT_TIMEOUT_MS)

    return max(0.001, milliseconds / 1000.0)


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce a value to int, falling back to ``default``."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return default


if __name__ == "__main__":
    raise SystemExit(main())
