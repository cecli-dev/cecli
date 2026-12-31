"""Persistent Windows Python relay for WSL app-harness clients.

One long-lived Windows Python helper serves many bridge HTTP requests over a
JSON-lines stdin/stdout pipe. The helper talks to the Windows loopback bridge
locally, so WSL NAT networking is not required.
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import interop
from .constants import DEFAULT_READ_TIMEOUT_MS

STARTUP_TIMEOUT_SECONDS = 30.0
STOP_TIMEOUT_SECONDS = 1.0
HELPER_PATH = Path(__file__).with_name("windows_relay.py")
_WINDOWS_PATH_PATTERN = re.compile(r"^[A-Za-z]:[\\/]")


class RelayError(Exception):
    """Structured failure raised while talking through the Windows relay."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        reason: str = "",
        body: bytes | None = None,
    ) -> None:
        """Record the error category and any HTTP response details."""

        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.reason = reason
        self.body = body


@dataclass
class RelayResult:
    """A successful HTTP response returned by the Windows relay."""

    status: int
    reason: str
    body: bytes


class WindowsBridgeRelay:
    """Thread-safe persistent helper process forwarding requests to Windows."""

    def __init__(
        self,
        bridge: Any,
        *,
        timeout_ms: int | None = None,
        python: str | None = None,
        discover: Callable[[], str | None] | None = None,
        popen: Callable[..., Any] | None = None,
    ) -> None:
        """Store the bridge target and optional process-creation overrides."""

        self.bridge = bridge
        self.timeout_ms = timeout_ms
        self._python = python
        self._discover = discover
        self._popen = popen
        self._resolved_python: str | None = python
        self._process: Any = None
        self._reader_thread: threading.Thread | None = None
        self._queue: queue.Queue[tuple[str, Any]] | None = None
        self._next_id = 0
        self._closed = False
        self._lock = threading.RLock()
        reference = weakref.ref(self)
        atexit.register(lambda: _close_weak(reference))

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> RelayResult:
        """Send one HTTP request through the persistent helper."""

        with self._lock:
            if self._closed:
                raise RelayError("unavailable", "the Windows relay has been closed")

            timeout = self.timeout_ms if timeout_ms is None else timeout_ms

            if timeout is None or timeout <= 0:
                timeout = DEFAULT_READ_TIMEOUT_MS

            self._ensure_process()
            request_id = self._next_id
            self._next_id += 1
            request = {
                "id": request_id,
                "method": method,
                "path": path,
                "payload": payload,
                "timeout_ms": int(timeout),
                "bridge": {
                    "host": self.bridge.host,
                    "port": self.bridge.port,
                    "token": self.bridge.token,
                },
                "bridge_file": _windows_bridge_path(getattr(self.bridge, "path", None)),
            }
            response = self._exchange(request, timeout / 1000.0, method, path)

            return _parse_response(response, method, path)

    def close(self) -> None:
        """Stop the helper process and release its pipes."""

        with self._lock:
            self._closed = True
            self._stop_process()

    def __del__(self) -> None:
        """Best-effort cleanup when the relay is garbage collected."""

        try:
            self.close()
        except Exception:
            pass

    def _ensure_process(self) -> None:
        """Start the helper when it is missing or has exited."""

        process = self._process

        if process is not None and process.poll() is None:
            return

        self._stop_process()
        self._start_process()

    def _start_process(self) -> None:
        """Spawn the helper and verify it answers ping requests."""

        python = self._resolve_python()
        source = _helper_source()
        command = [python, "-c", source]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env[interop.CHILD_ENV] = "1"
        popen = self._popen or subprocess.Popen

        try:
            process = popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                bufsize=0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RelayError(
                "unavailable", f"cannot start the Windows relay with {python!r}: {exc}"
            ) from exc

        self._process = process
        self._queue = queue.Queue()
        reader = threading.Thread(
            target=_read_stream,
            args=(process.stdout, self._queue),
            name="cecli-win-relay-reader",
            daemon=True,
        )
        self._reader_thread = reader
        reader.start()

        ping_id = self._next_id
        self._next_id += 1

        try:
            response = self._exchange(
                {"id": ping_id, "op": "ping"},
                STARTUP_TIMEOUT_SECONDS,
                "PING",
                "relay",
            )
        except RelayError as exc:
            self._stop_process()
            raise RelayError(
                "unavailable", f"the Windows relay did not start: {exc.message}"
            ) from exc

        if not isinstance(response, dict) or not response.get("ok"):
            self._stop_process()
            raise RelayError("unavailable", "the Windows relay rejected the startup ping")

    def _resolve_python(self) -> str:
        """Return the Windows Python path, discovering it once when needed."""

        if self._resolved_python:
            return self._resolved_python

        discover = self._discover or interop.discover_windows_python

        try:
            python = discover()
        except Exception as exc:
            raise RelayError("unavailable", f"cannot discover a Windows Python: {exc}") from exc

        if not python:
            raise RelayError(
                "unavailable",
                "cannot find a Windows Python that can import cecli.helpers.app_harness.cli; "
                "set CECLI_WINDOWS_PYTHON",
            )

        self._resolved_python = python

        return python

    def _exchange(
        self,
        request: dict[str, Any],
        timeout: float,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        """Write one request line and wait for the matching response line."""

        process = self._process
        responses = self._queue

        if process is None or responses is None:
            raise RelayError("unavailable", "the Windows relay is not running")

        self._send_request_line(process, request, method, path)
        return self._wait_for_response(responses, timeout, request.get("id"), method, path)

    def _stop_process(self) -> None:
        """Terminate the helper process and drain its reader thread."""

        process = self._process
        self._process = None
        self._queue = None

        if process is None:
            return

        _close_stream(process.stdin)
        _terminate_process(process)
        _close_stream(process.stdout)

        reader = self._reader_thread
        self._reader_thread = None

        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=STOP_TIMEOUT_SECONDS)

    def _send_request_line(
        self,
        process: Any,
        request: dict[str, Any],
        method: str,
        path: str,
    ) -> None:
        line = json.dumps(request, ensure_ascii=True).encode("utf-8") + b"\n"

        try:
            process.stdin.write(line)
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            self._stop_process()
            raise RelayError(
                "unavailable", f"the Windows relay died before sending {method} {path}: {exc}"
            ) from exc

    def _wait_for_response(
        self,
        responses: queue.Queue[tuple[str, Any]],
        timeout: float,
        wanted_id: Any,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout

        while True:
            remaining = deadline - time.monotonic()

            if remaining <= 0:
                self._stop_process()
                raise RelayError("timeout", f"the Windows relay timed out on {method} {path}")

            try:
                event, value = responses.get(timeout=remaining)
            except queue.Empty:
                self._stop_process()
                raise RelayError(
                    "timeout", f"the Windows relay timed out on {method} {path}"
                ) from None

            if event == "frame":
                if value.get("id") != wanted_id:
                    continue

                return value

            if event == "line":
                response = _decode_line(value, method, path)

                if response.get("id") != wanted_id:
                    continue

                return response

            if event == "error":
                self._stop_process()
                raise RelayError(
                    "unavailable", f"the Windows relay pipe failed on {method} {path}: {value}"
                ) from value

            self._stop_process()
            raise RelayError(
                "uncertain", f"the Windows relay exited before answering {method} {path}"
            )


def _close_stream(stream: Any) -> None:
    if stream is None:
        return

    try:
        stream.close()
    except (OSError, ValueError):
        pass


def _terminate_process(process: Any) -> None:
    if process.poll() is not None:
        return

    try:
        process.terminate()
    except OSError:
        pass

    try:
        process.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass

        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            pass
    except OSError:
        pass


def _read_stream(stream: Any, responses: queue.Queue[tuple[str, Any]]) -> None:
    """Pump helper stdout lines into a queue until EOF or failure."""

    if stream is None:
        responses.put(("eof", None))
        return

    try:
        while True:
            try:
                line = stream.readline()
            except (OSError, ValueError) as exc:
                responses.put(("error", exc))
                break

            if not line:
                break

            raw_line = line if isinstance(line, bytes) else line.encode("utf-8", errors="replace")

            if b'"body_len":' in raw_line:
                try:
                    header = json.loads(raw_line.decode("utf-8"))
                    body_len = int(header.get("body_len") or 0) if isinstance(header, dict) else 0
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                    header = None
                    body_len = 0

                if isinstance(header, dict) and body_len > 0:
                    chunks: list[bytes] = []
                    remaining = body_len

                    while remaining > 0:
                        chunk = stream.read(remaining)

                        if not chunk:
                            responses.put(
                                ("error", RuntimeError("truncated binary relay response"))
                            )
                            return

                        chunks.append(chunk)
                        remaining -= len(chunk)

                    header["_raw_body"] = b"".join(chunks)
                    responses.put(("frame", header))
                    continue

            responses.put(("line", raw_line.decode("utf-8", errors="replace")))
    finally:
        responses.put(("eof", None))


def _decode_line(line: str, method: str, path: str) -> dict[str, Any]:
    """Decode one response line, raising a relay error when it is malformed."""

    try:
        response = json.loads(line)
    except json.JSONDecodeError as exc:
        raise RelayError(
            "uncertain", f"the Windows relay returned invalid JSON for {method} {path}: {exc}"
        ) from exc

    if not isinstance(response, dict):
        raise RelayError(
            "uncertain", f"the Windows relay returned a non-object for {method} {path}"
        )

    return response


def _parse_response(response: dict[str, Any], method: str, path: str) -> RelayResult:
    """Convert a relay response object into a result or a structured error."""

    if response.get("ok"):
        status = _as_int(response.get("status"), default=200)
        raw_body = response.get("_raw_body")
        body = raw_body if isinstance(raw_body, (bytes, bytearray)) else _decode_body(response)
        reason = str(response.get("reason") or "")

        if status >= 400:
            raise RelayError(
                "http",
                f"bridge HTTP error {status}: {reason}",
                status=status,
                reason=reason,
                body=body,
            )

        return RelayResult(status=status, reason=reason, body=body)

    error = response.get("error")

    if not isinstance(error, dict):
        error = {}

    kind = str(error.get("kind") or "internal")
    message = str(error.get("message") or f"the Windows relay failed on {method} {path}")
    status = error.get("status")
    reason = str(error.get("reason") or "")

    if kind == "http":
        raise RelayError(
            "http",
            message,
            status=_as_int(status, default=500),
            reason=reason,
            body=_decode_body(error),
        )

    raise RelayError(kind, message)


def _decode_body(payload: dict[str, Any]) -> bytes:
    """Decode a base64 ``body_b64`` field from a response or error object."""

    encoded = payload.get("body_b64")

    if not encoded:
        return b""

    try:
        return base64.b64decode(encoded)
    except (ValueError, TypeError) as exc:
        raise RelayError("uncertain", f"the Windows relay returned an invalid body: {exc}") from exc


def _helper_source() -> str:
    """Return the Python source for the stdlib-only Windows helper."""

    try:
        return HELPER_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise RelayError(
            "unavailable", f"cannot read the Windows relay helper at {HELPER_PATH}: {exc}"
        ) from exc


def _windows_bridge_path(path: Any) -> str | None:
    """Convert a WSL bridge.json path to a Windows path when possible."""

    if path is None:
        return None

    text = str(path)

    if not text:
        return None

    if _WINDOWS_PATH_PATTERN.match(text):
        return text

    if text.startswith("/mnt/"):
        return interop._to_windows_path(text)

    return text


def _close_weak(reference: "weakref.ReferenceType[WindowsBridgeRelay]") -> None:
    """Close a relay from an atexit callback without keeping it alive."""

    relay = reference()

    if relay is not None:
        try:
            relay.close()
        except Exception:
            pass


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce a value to int, falling back to ``default``."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return default
