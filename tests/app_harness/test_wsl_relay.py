"""Tests for WSL bridge selection and the persistent Windows relay transport."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cecli.helpers.app_harness import client as client_module  # noqa: E402
from cecli.helpers.app_harness import interop  # noqa: E402
from cecli.helpers.app_harness import relay as relay_module  # noqa: E402
from cecli.helpers.app_harness.client import (  # noqa: E402
    AppClient,
    AppHarnessError,
    BridgeFile,
    BridgeUnavailable,
)
from cecli.helpers.app_harness.relay import RelayError, WindowsBridgeRelay  # noqa: E402
from cecli.helpers.app_harness.screen import Screen  # noqa: E402
from tests.app_harness.conftest import PNG_BYTES  # noqa: E402

GOOD_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x00\x00\x00\x00"


def _write_bridge(fake_bridge, *, platform: str = "windows") -> None:
    """Rewrite the fake bridge.json with the requested platform."""

    data = json.loads(fake_bridge.bridge_path.read_text(encoding="utf-8"))
    data["platform"] = platform
    fake_bridge.bridge_path.write_text(json.dumps(data), encoding="utf-8")


def _enable_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interop, "is_wsl", lambda: True)


def _use_local_python(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interop, "discover_windows_python", lambda: sys.executable)


def _count_popens(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    original = relay_module.subprocess.Popen

    def recording_popen(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(relay_module.subprocess, "Popen", recording_popen)
    return calls


def _force_direct_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(host: str, port: int) -> None:
        raise BridgeUnavailable(f"cannot connect to the bridge at {host}:{port}: refused")

    monkeypatch.setattr(client_module, "_check_connection", refused)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _windows_bridge(port: int) -> BridgeFile:
    return BridgeFile(
        version="0.1.0",
        platform="windows",
        host="127.0.0.1",
        port=port,
        token="ab" * 32,
    )


# Bridge file selection


def test_wsl_selection_prefers_reachable_local_then_windows(monkeypatch, tmp_path):
    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    local = tmp_path / "local.json"
    windows = tmp_path / "windows.json"
    local.write_text(json.dumps({"platform": "linux", "port": 1111, "token": "a"}))
    windows.write_text(json.dumps({"platform": "windows", "port": 2222, "token": "b"}))
    monkeypatch.setattr(client_module, "_bridge_file_candidates", lambda: [local, windows])
    _enable_wsl(monkeypatch)

    monkeypatch.setattr(client_module, "_bridge_file_reachable", lambda path: path == windows)

    assert client_module.discover_bridge_file() == windows

    monkeypatch.setattr(client_module, "_bridge_file_reachable", lambda path: True)

    assert client_module.discover_bridge_file() == local


def test_wsl_selection_prefer_windows_overrides_reachable_local(monkeypatch, tmp_path):
    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    local = tmp_path / "local.json"
    windows = tmp_path / "windows.json"
    local.write_text(json.dumps({"platform": "linux", "port": 1111, "token": "a"}))
    windows.write_text(json.dumps({"platform": "windows", "port": 2222, "token": "b"}))
    monkeypatch.setattr(client_module, "_bridge_file_candidates", lambda: [local, windows])
    monkeypatch.setattr(client_module, "_bridge_file_reachable", lambda path: True)
    _enable_wsl(monkeypatch)

    assert client_module.discover_bridge_file(prefer_windows=True) == windows


def test_wsl_selection_honors_explicit_bridge_file_override(monkeypatch, tmp_path):
    local = tmp_path / "local.json"
    windows = tmp_path / "windows.json"
    local.write_text(json.dumps({"platform": "linux", "port": 1111, "token": "a"}))
    windows.write_text(json.dumps({"platform": "windows", "port": 2222, "token": "b"}))
    monkeypatch.setenv("CECLI_BRIDGE_FILE", str(local))
    monkeypatch.setattr(client_module, "_bridge_file_candidates", lambda: [windows, local])
    monkeypatch.setattr(client_module, "_bridge_file_reachable", lambda path: False)
    _enable_wsl(monkeypatch)

    assert client_module.discover_bridge_file() == local


def test_non_wsl_selection_keeps_first_existing_candidate(monkeypatch, tmp_path):
    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    local = tmp_path / "local.json"
    windows = tmp_path / "windows.json"
    local.write_text(json.dumps({"platform": "linux", "port": 1111, "token": "a"}))
    windows.write_text(json.dumps({"platform": "windows", "port": 2222, "token": "b"}))
    monkeypatch.setattr(client_module, "_bridge_file_candidates", lambda: [local, windows])
    monkeypatch.setattr(interop, "is_wsl", lambda: False)
    monkeypatch.setattr(
        client_module,
        "_bridge_file_reachable",
        lambda path: pytest.fail("non-WSL selection should not probe"),
    )

    assert client_module.discover_bridge_file() == local


# Direct fast path and opt-out


def test_wsl_windows_bridge_uses_direct_when_reachable(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient()

    assert client.windows()[0].title == "Excel - Book1"
    assert client._relay is None
    assert calls == []
    client.close_transport()


def test_transport_direct_opt_out_never_spawns_relay(monkeypatch):
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient(bridge=_windows_bridge(_unused_port()), transport="direct")

    with pytest.raises(BridgeUnavailable):
        client.windows()

    assert calls == []


def test_cecli_app_transport_env_disables_relay(monkeypatch):
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    monkeypatch.setenv("CECLI_APP_TRANSPORT", "direct")
    calls = _count_popens(monkeypatch)
    client = AppClient(bridge=_windows_bridge(_unused_port()))

    with pytest.raises(BridgeUnavailable):
        client.windows()

    assert calls == []


def test_non_wsl_windows_bridge_stays_direct(monkeypatch):
    monkeypatch.setattr(interop, "is_wsl", lambda: False)
    _use_local_python(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient(bridge=_windows_bridge(_unused_port()))

    with pytest.raises(BridgeUnavailable):
        client.windows()

    assert calls == []


def test_forced_relay_uses_helper_even_when_direct_works(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient(transport="relay")

    assert client.windows()[0].title == "Excel - Book1"
    assert client._relay is not None
    assert len(calls) == 1
    client.close_transport()


# Persistent relay transport


def test_relay_reuses_one_helper_for_json_png_and_screen(fake_bridge, monkeypatch):
    fake_bridge.screenshot_png = GOOD_PNG
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient()

    assert client.windows()[0].title == "Excel - Book1"
    result = client.invoke("Excel", {"name": "Save"})

    assert result.delivered is True

    png = client.screenshot(full_screen=True)

    assert png == GOOD_PNG

    frame = Screen(client).observe()

    assert frame.png == GOOD_PNG
    assert (frame.width, frame.height) == (1, 1)
    assert len(calls) == 1

    client.close_transport()


def test_relay_preserves_binary_png_bytes(fake_bridge, monkeypatch):
    fake_bridge.screenshot_png = PNG_BYTES
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    client = AppClient()

    assert client.screenshot(full_screen=True) == PNG_BYTES
    client.close_transport()


def test_relay_handles_arbitrary_endpoints_and_http_errors(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient()

    with pytest.raises(AppHarnessError) as excinfo:
        client._request("POST", "/api/app/control/lease", {"op": "acquire"})

    assert excinfo.value.kind == "not_found"
    assert len(calls) == 1
    client.close_transport()


def test_relay_maps_unauthorized_http_error(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    fake_bridge.token = "cd" * 32
    client = AppClient()

    with pytest.raises(AppHarnessError) as excinfo:
        client.windows()

    assert excinfo.value.kind == "unauthorized"
    client.close_transport()


def test_relay_maps_connection_refused(monkeypatch):
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient(bridge=_windows_bridge(_unused_port()))

    with pytest.raises(BridgeUnavailable):
        client.windows()

    assert len(calls) == 1
    client.close_transport()


class _SlowHandler(BaseHTTPRequestHandler):
    """HTTP handler that answers too slowly for the configured timeout."""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        time.sleep(1.0)
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass


def test_relay_maps_timeout_to_uncertain(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    client = AppClient(
        bridge=_windows_bridge(int(server.server_address[1])),
        timeout_ms=100,
        transport="relay",
    )

    try:
        with pytest.raises(AppHarnessError) as excinfo:
            client.state()

        assert excinfo.value.kind == "uncertain"
    finally:
        client.close_transport()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_relay_restarts_after_helper_crash(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient()

    assert client.windows()[0].title == "Excel - Book1"
    relay = client._relay
    first = relay._process

    assert first is not None
    assert first.poll() is None

    first.kill()
    first.wait(timeout=5)

    assert client.windows()[0].title == "Excel - Book1"
    assert relay._process is not first
    assert len(calls) == 2
    client.close_transport()
    assert relay._process is None


def test_relay_cleans_up_process_on_close(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    client = AppClient()

    assert client.windows()[0].title == "Excel - Book1"
    relay = client._relay
    process = relay._process

    client.close_transport()

    assert client._relay is None
    assert process is not None
    assert process.poll() is not None

    with pytest.raises(RelayError) as excinfo:
        relay.request("GET", "/api/app/state")

    assert excinfo.value.kind == "unavailable"


def test_relay_timeout_kills_helper_and_restarts_cleanly(fake_bridge, monkeypatch):
    real_source = relay_module._helper_source()
    sleeping_source = (
        "import json, sys, time\n"
        "for line in sys.stdin.buffer:\n"
        "    request = json.loads(line)\n"
        "    if request.get('op') == 'ping':\n"
        "        response = {'id': request.get('id'), 'ok': True, 'pong': True}\n"
        "        sys.stdout.buffer.write(json.dumps(response).encode('utf-8') + b'\\n')\n"
        "        sys.stdout.buffer.flush()\n"
        "    else:\n"
        "        time.sleep(60)\n"
    )
    monkeypatch.setattr(relay_module, "_helper_source", lambda: sleeping_source)
    bridge = BridgeFile(
        version="0.1.0",
        platform="windows",
        host="127.0.0.1",
        port=fake_bridge.port,
        token=fake_bridge.token,
    )
    relay = WindowsBridgeRelay(bridge, timeout_ms=100, python=sys.executable)

    with pytest.raises(RelayError) as excinfo:
        relay.request("GET", "/api/app/state")

    assert excinfo.value.kind == "timeout"
    assert relay._process is None

    monkeypatch.setattr(relay_module, "_helper_source", lambda: real_source)

    result = relay.request("GET", "/api/app/state", timeout_ms=2000)

    assert result.status == 200
    assert b'"ok"' in result.body
    assert relay._process is not None
    relay.close()
    assert relay._process is None


def test_relay_is_thread_safe_and_reuses_one_process(fake_bridge, monkeypatch):
    _write_bridge(fake_bridge)
    _enable_wsl(monkeypatch)
    _use_local_python(monkeypatch)
    _force_direct_unreachable(monkeypatch)
    calls = _count_popens(monkeypatch)
    client = AppClient()

    def fetch_title(index: int) -> str:
        return client.windows()[0].title

    with ThreadPoolExecutor(max_workers=4) as pool:
        titles = list(pool.map(fetch_title, range(8)))

    assert titles == ["Excel - Book1"] * 8
    assert len(calls) == 1
    client.close_transport()
