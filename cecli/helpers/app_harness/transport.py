"""Bridge discovery, transport selection, and HTTP transport helpers.

The bridge is a mode of the ``ce-underscore`` binary. It writes ``bridge.json``
with its loopback port and a per-user token. This module discovers and validates
that file, chooses the direct or Windows-relay transport, and performs the raw
HTTP request needed by :class:`~cecli.helpers.app_harness.client.AppClient`.
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .constants import DEFAULT_READ_TIMEOUT_MS
from .models import error_details

EXPECTED_BRIDGE_VERSION = "0.1.0"
CONNECT_TIMEOUT_SECONDS = 2.0
BRIDGE_PROBE_TIMEOUT_SECONDS = 0.5


class AppHarnessError(Exception):
    """An error reported by the bridge or the local client."""

    def __init__(self, kind: str, message: str, details: dict[str, Any] | None = None) -> None:
        """Record the kind and message; ``details`` holds bridge recovery hints."""

        super().__init__(message)
        self.kind = kind
        self.message = message
        parsed = error_details(details) or {}

        for key, value in (details or {}).items():
            parsed.setdefault(key, value)

        self.details = parsed or None

    def __str__(self) -> str:
        return self.message


class BridgeUnavailable(AppHarnessError):
    """The bridge is missing, stale, or refusing connections."""

    def __init__(self, message: str) -> None:
        super().__init__("bridge_unavailable", message)


class VersionMismatch(AppHarnessError):
    """``bridge.json`` was written by an incompatible bridge."""

    def __init__(self, found: str, expected: str = EXPECTED_BRIDGE_VERSION) -> None:
        super().__init__(
            "version_mismatch",
            f"bridge version {found or '<missing>'} does not match client version {expected}",
        )
        self.found = found
        self.expected = expected


@dataclass
class BridgeFile:
    """Contents of ``bridge.json``."""

    version: str = ""
    platform: str = ""
    host: str = "127.0.0.1"
    port: int = 0
    token: str = ""
    pid: int = 0
    mode: str = ""
    started_at: str = ""
    path: Path | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], path: Path | None = None) -> BridgeFile:
        """Build a bridge description from decoded JSON."""

        return cls(
            version=_as_str(data.get("version")),
            platform=_as_str(data.get("platform")),
            host=_as_str(data.get("host"), default="127.0.0.1"),
            port=_as_int(data.get("port")),
            token=_as_str(data.get("token")),
            pid=_as_int(data.get("pid")),
            mode=_as_str(data.get("mode")),
            started_at=_as_str(data.get("started_at")),
            path=path,
        )

    @property
    def base_url(self) -> str:
        """Loopback base URL for requests."""

        return f"http://{self.host}:{self.port}"


def discover_bridge_file(
    *,
    prefer_windows: bool = False,
    _candidates: Callable[[], list[Path]] | None = None,
    _reachable: Callable[[Path], bool] | None = None,
) -> Path | None:
    """Return the ``bridge.json`` path for this user, or ``None`` when absent."""

    override = os.environ.get("CECLI_BRIDGE_FILE")

    if override:
        return Path(override).expanduser()

    candidates_fn = _candidates or _bridge_file_candidates
    candidates = [candidate for candidate in candidates_fn() if candidate.exists()]

    if not candidates:
        return None

    if len(candidates) == 1:
        return candidates[0]

    from . import interop

    if not interop.is_wsl():
        return candidates[0]

    return _select_wsl_bridge_file(candidates, prefer_windows=prefer_windows, _reachable=_reachable)


def load_bridge_file(
    path: Path | None = None,
    *,
    _discover: Callable[[], Path | None] | None = None,
) -> BridgeFile:
    """Load and validate ``bridge.json``.

    Raises :class:`BridgeUnavailable` when the file is missing or unreadable and
    :class:`VersionMismatch` when the bridge version differs from the client.
    Set ``CECLI_BRIDGE_VERSION_SKIP=1`` to bypass the version check in tests.
    """

    discover = _discover or discover_bridge_file
    bridge_path = Path(path).expanduser() if path is not None else discover()

    if bridge_path is None:
        raise BridgeUnavailable(
            "bridge.json was not found; install and run ce-underscore or pass --ensure-bridge"
        )

    try:
        data = json.loads(bridge_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BridgeUnavailable(f"bridge.json was not found at {bridge_path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeUnavailable(f"bridge.json at {bridge_path} is unreadable: {exc}") from exc

    if not isinstance(data, dict):
        raise BridgeUnavailable(f"bridge.json at {bridge_path} is not a JSON object")

    bridge = BridgeFile.from_dict(data, path=bridge_path)

    if bridge.port <= 0 or not bridge.token:
        raise BridgeUnavailable(
            f"bridge.json at {bridge_path} is incomplete; restart ce-underscore"
        )

    if not _is_loopback_host(bridge.host):
        raise BridgeUnavailable(
            f"bridge.json at {bridge_path} names a non-loopback host; refusing to send the token"
        )

    if os.environ.get("CECLI_BRIDGE_VERSION_SKIP") != "1":
        if bridge.version != EXPECTED_BRIDGE_VERSION:
            raise VersionMismatch(bridge.version, EXPECTED_BRIDGE_VERSION)

    return bridge


def request_bytes(
    client: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    check_connection: Callable[[str, int], None] | None = None,
) -> bytes:
    """Send one HTTP request using the client's configured transport."""

    mode = client.transport

    if mode == "relay":
        return client._relay_request_bytes(method, path, payload)

    can_relay = mode == "auto" and client._relay_eligible()

    if can_relay:
        if client._direct_unreachable:
            return client._relay_request_bytes(method, path, payload)

        try:
            (check_connection or _check_connection)(client.bridge.host, client.bridge.port)
        except BridgeUnavailable:
            client._direct_unreachable = True

            return client._relay_request_bytes(method, path, payload)

        return client._direct_request_bytes(method, path, payload, check=False)

    return client._direct_request_bytes(method, path, payload)


def direct_request_bytes(
    client: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    check: bool = True,
    check_connection: Callable[[str, int], None] | None = None,
    opener: Callable[[], urllib.request.OpenerDirector] | None = None,
) -> bytes:
    """Send one HTTP request directly to the bridge loopback endpoint."""

    if check:
        (check_connection or _check_connection)(client.bridge.host, client.bridge.port)

    data = None

    if payload is not None:
        data = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(
        f"{client.bridge.base_url}{path}",
        data=data,
        method=method,
        headers={
            "X-Cecli-Token": client.bridge.token,
            "Content-Type": "application/json",
            "Accept": "application/json, image/png, image/jpeg",
        },
    )

    stalled = f"the bridge did not answer in time: {method} {path}"

    try:
        with (opener or _url_opener)().open(
            request, timeout=client.timeout_ms / 1000.0
        ) as response:
            client._last_response_headers = {
                str(key).lower(): str(value) for key, value in response.headers.items()
            }
            return response.read()
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise AppHarnessError("uncertain", stalled) from exc

        raise BridgeUnavailable(f"cannot reach the bridge: {exc.reason}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise AppHarnessError("uncertain", stalled) from exc
    except OSError as exc:
        raise BridgeUnavailable(f"cannot reach the bridge: {exc}") from exc


def relay_eligible(client: Any) -> bool:
    """Return whether the client's bridge should use the Windows relay."""

    from . import interop

    return interop.is_wsl() and _is_windows_bridge(client.bridge)


def relay_request_bytes(
    client: Any,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> bytes:
    """Send one HTTP request through the client's persistent Windows relay."""

    from .relay import RelayError, WindowsBridgeRelay

    relay = client._relay

    if relay is None:
        with client._relay_lock:
            relay = client._relay

            if relay is None:
                relay = WindowsBridgeRelay(client.bridge, timeout_ms=client.timeout_ms)
                client._relay = relay

    stalled = f"the bridge did not answer in time: {method} {path}"

    try:
        result = relay.request(method, path, payload, timeout_ms=client.timeout_ms)
    except RelayError as exc:
        if exc.kind == "http":
            raise _http_response_error(exc.status or 500, exc.reason, exc.body or b"") from exc

        if exc.kind in ("timeout", "uncertain"):
            raise AppHarnessError("uncertain", stalled) from exc

        raise BridgeUnavailable(f"cannot reach the bridge: {exc.message}") from exc

    return result.body


def close_transport(client: Any) -> None:
    """Stop any Windows relay helper owned by ``client``."""

    lock = getattr(client, "_relay_lock", None)

    if lock is None:
        relay = getattr(client, "_relay", None)
        client._relay = None
    else:
        with lock:
            relay = getattr(client, "_relay", None)
            client._relay = None

    if relay is not None:
        try:
            relay.close()
        except Exception:
            pass


def _bridge_file_candidates() -> list[Path]:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        return [Path(local_app_data) / "cecli" / "bridge.json"] if local_app_data else []

    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Application Support" / "cecli" / "bridge.json"]

    candidates: list[Path] = []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")

    if runtime_dir:
        candidates.append(Path(runtime_dir) / "cecli" / "bridge.json")

    candidates.append(Path.home() / ".cache" / "cecli" / "bridge.json")

    for root in _wsl_windows_user_roots():
        candidates.append(root / "AppData" / "Local" / "cecli" / "bridge.json")

    return candidates


def _select_wsl_bridge_file(
    candidates: list[Path],
    *,
    prefer_windows: bool = False,
    _reachable: Callable[[Path], bool] | None = None,
) -> Path:
    """Select the best bridge candidate on WSL.

    By default prefers a reachable local bridge, then a Windows bridge candidate.
    When *prefer_windows* is True (e.g. whole-screen computer use where WSLg X11
    capture fails), prefers a Windows bridge candidate first.
    """

    reachable = _reachable or _bridge_file_reachable
    windows: list[Path] = []
    local: list[Path] = []

    for candidate in candidates:
        if _candidate_is_windows(candidate):
            windows.append(candidate)
        else:
            local.append(candidate)

    if prefer_windows and windows:
        return windows[0]

    for candidate in local:
        if reachable(candidate):
            return candidate

    if windows:
        return windows[0]

    return local[0] if local else candidates[0]


def _candidate_is_windows(path: Path) -> bool:
    """Return whether a bridge candidate describes a Windows bridge."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        data = None

    if isinstance(data, dict):
        platform = _as_str(data.get("platform")).strip().casefold()

        if platform == "windows":
            return True

        if platform:
            return False

    text = str(path).replace("\\", "/").casefold()

    return text.startswith("/mnt/") or "/appdata/local/cecli/bridge.json" in text


def _bridge_file_reachable(path: Path) -> bool:
    """Return whether a bridge.json candidate accepts loopback connections."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False

    if not isinstance(data, dict):
        return False

    host = _as_str(data.get("host"), default="127.0.0.1") or "127.0.0.1"
    port = _as_int(data.get("port"))

    if port <= 0:
        return False

    return _probe_connection(host, port, BRIDGE_PROBE_TIMEOUT_SECONDS) is None


def _is_windows_bridge(bridge: BridgeFile) -> bool:
    """Return whether ``bridge`` belongs to a Windows bridge process."""

    platform = (bridge.platform or "").strip().casefold()

    if platform == "windows":
        return True

    if platform:
        return False

    return _candidate_is_windows(bridge.path) if bridge.path is not None else False


def _resolve_transport_mode(explicit: str | None) -> str:
    """Return the app-harness transport mode: ``auto``, ``direct``, or ``relay``."""

    raw = explicit if explicit is not None else os.environ.get("CECLI_APP_TRANSPORT")

    if not raw:
        return "auto"

    mode = str(raw).strip().casefold()

    return mode if mode in ("auto", "direct", "relay") else "auto"


def _resolve_timeout_ms(timeout_ms: int | None) -> int:
    if timeout_ms is not None:
        return max(1, timeout_ms)

    override = os.environ.get("CECLI_APP_TIMEOUT_MS")

    if override:
        try:
            return max(1, int(override))
        except ValueError:
            pass

    return DEFAULT_READ_TIMEOUT_MS


def _find_binary() -> Path | None:
    override = os.environ.get("CECLI_CE_UNDERSCORE")

    if override:
        return Path(override).expanduser()

    candidates: list[Path] = []

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")

        if local_app_data:
            base = Path(local_app_data)
            # Tauri's currentUser installer puts the app in
            # ``%LOCALAPPDATA%\<productName>``; older per-user layouts used
            # ``Programs\<productName>``.  The bundle's product name is not
            # guaranteed to match the binary, which is ``mainBinaryName``.
            for folder in ("cecli", "ce-underscore"):
                candidates.append(base / folder / "ce-underscore.exe")
                candidates.append(base / "Programs" / folder / "ce-underscore.exe")

        candidates.append(Path("C:/Program Files/cecli/ce-underscore.exe"))
        candidates.append(Path("C:/Program Files/ce-underscore/ce-underscore.exe"))
    elif sys.platform == "darwin":
        for app in ("cecli", "ce-underscore"):
            candidates.append(Path(f"/Applications/{app}.app/Contents/MacOS/ce-underscore"))
    else:
        wsl_roots = _wsl_windows_user_roots()

        if wsl_roots:
            for root in wsl_roots:
                base = root / "AppData" / "Local"

                for folder in ("cecli", "ce-underscore"):
                    candidates.append(base / folder / "ce-underscore.exe")
                    candidates.append(base / "Programs" / folder / "ce-underscore.exe")

            candidates.append(Path("/mnt/c/Program Files/cecli/ce-underscore.exe"))
            candidates.append(Path("/mnt/c/Program Files/ce-underscore/ce-underscore.exe"))

    for candidate in candidates:
        if candidate.exists():
            return candidate

    found = shutil.which("ce-underscore")
    return Path(found) if found else None


def _check_connection(host: str, port: int) -> None:
    error = _probe_connection(host, port, CONNECT_TIMEOUT_SECONDS)

    if error is not None:
        raise BridgeUnavailable(
            f"cannot connect to the bridge at {host}:{port}: {error}; restart ce-underscore"
        ) from error


def _probe_connection(host: str, port: int, timeout: float) -> OSError | None:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return exc


def _unwrap_envelope(envelope: Any) -> Any:
    if not isinstance(envelope, dict):
        raise AppHarnessError("backend_error", "bridge returned a non-object response")

    if envelope.get("ok"):
        return envelope.get("data") or {}

    error = envelope.get("error") or {}

    if not isinstance(error, dict):
        raise AppHarnessError("backend_error", str(error))

    kind = _as_str(error.get("type"), default="backend_error")
    message = _as_str(error.get("message"), default="the bridge rejected the request")
    raise AppHarnessError(kind, message, details=error.get("details"))


def _envelope_notes(envelope: Any) -> list[str]:
    """Return the non-fatal notes a successful envelope carries."""

    if not isinstance(envelope, dict):
        return []

    notes = envelope.get("notes")

    if not isinstance(notes, list):
        return []

    return [str(note) for note in notes if str(note).strip()]


def _http_error(exc: urllib.error.HTTPError) -> AppHarnessError:
    body = b""

    try:
        body = exc.read()
    except OSError:
        pass

    return _http_response_error(exc.code, exc.reason, body)


def _http_response_error(code: int, reason: Any, body: bytes) -> AppHarnessError:
    """Map an HTTP error status and body to an ``AppHarnessError``."""

    if code in (401, 403):
        return AppHarnessError("unauthorized", "the bridge rejected the token")

    try:
        envelope = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        envelope = None

    if isinstance(envelope, dict) and envelope.get("error"):
        try:
            _unwrap_envelope(envelope)
        except AppHarnessError as error:
            return error

    return AppHarnessError("backend_error", f"bridge HTTP error {code}: {reason}")


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default

    return str(value)


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default

    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_loopback_host(host: str | None) -> bool:
    """Return whether ``host`` names this machine's loopback interface."""

    text = (host or "").strip().lower()

    if text == "localhost":
        return True

    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the bridge token cannot be forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _url_opener() -> urllib.request.OpenerDirector:
    """Build an opener that ignores proxies and refuses redirects."""

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _wsl_windows_user_roots() -> list[Path]:
    """Return Windows user roots when running under WSL, else an empty list."""
    from . import interop

    if not interop.is_wsl():
        return []

    return interop._windows_user_roots()
