"""Tests for the whole-screen script helper and its client endpoints."""

from __future__ import annotations

import base64
import json
import struct

import pytest

from cecli.helpers.app_harness import cli
from cecli.helpers.app_harness.client import AppClient, AppHarnessError
from cecli.helpers.app_harness.models import ActionResult
from cecli.helpers.app_harness.screen import Screen
from cecli.helpers.computer_use.types import Point, ScreenFrame


def _png(width=800, height=600):
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


class FakeAppClient:
    """Minimal AppClient stand-in that records lease and screen calls."""

    def __init__(self):
        self.png = _png()
        self.calls = []
        self.screenshot_calls = []
        self.lease_response = {
            "active": True,
            "lease_id": "lease-1",
            "owner": "agent",
            "task_id": "task-1",
            "expires_in_ms": 30000,
        }

    def control_lease(self, op, *, owner=None, task_id=None, ttl_ms=None, lease_id=None):
        self.calls.append(
            (
                "lease",
                op,
                {
                    "owner": owner,
                    "task_id": task_id,
                    "ttl_ms": ttl_ms,
                    "lease_id": lease_id,
                },
            )
        )

        if op == "acquire":
            return dict(self.lease_response)

        if op == "renew":
            return {**self.lease_response, "lease_id": lease_id or "lease-1"}

        if op == "release":
            return {"active": False}

        return {"active": True, "lease_id": lease_id}

    def screenshot(self, *, full_screen=False):
        self.screenshot_calls.append({"full_screen": full_screen})
        return self.png

    def screen_action(self, action, lease_id, **kwargs):
        self.calls.append(("action", action, lease_id, kwargs))
        return ActionResult(action=action, delivered=True, verified=True)


def _actions(client):
    return [call for call in client.calls if call[0] == "action"]


def test_script_namespace_exposes_screen_without_window():
    client = FakeAppClient()
    results = []
    emissions = []

    namespace = cli._script_namespace(client, None, results, emissions)

    assert isinstance(namespace["screen"], Screen)

    frame = namespace["screen"].observe()

    assert isinstance(frame, ScreenFrame)
    assert frame.width == 800
    assert frame.height == 600
    assert client.screenshot_calls == [{"full_screen": True}]

    namespace["screen"].acquire()
    namespace["screen"].click(10, 20)

    assert len(results) == 1
    assert results[0].action == "click"


def test_observe_returns_unique_screen_frames_without_window():
    client = FakeAppClient()
    screen = Screen(client)

    first = screen.observe()
    second = screen.observe()

    assert isinstance(first, ScreenFrame)
    assert first.frame_id != second.frame_id
    assert first.png == client.png
    assert (first.width, first.height) == (800, 600)
    assert first.origin_x == 0
    assert first.origin_y == 0
    assert first.captured_at > 0
    assert client.screenshot_calls == [{"full_screen": True}, {"full_screen": True}]


def test_screen_actions_require_a_lease():
    client = FakeAppClient()
    screen = Screen(client)

    actions = (
        lambda: screen.move(1, 2),
        lambda: screen.click(1, 2),
        lambda: screen.drag((1, 2), (3, 4)),
        lambda: screen.scroll("down", 2),
        lambda: screen.type_text("hello"),
        lambda: screen.key("enter"),
    )

    for action in actions:
        with pytest.raises(AppHarnessError) as exc:
            action()

        assert exc.value.kind == "lease_required"

    assert _actions(client) == []


def test_lease_methods_and_session_lifecycle():
    client = FakeAppClient()
    screen = Screen(client)

    with screen.session(owner="tester", task_id="task-9", ttl_ms=5000) as active:
        assert active is screen
        assert screen.lease_id == "lease-1"
        screen.renew()
        screen.click(10, 20)

    assert screen.lease_id is None

    ops = [(call[1], call[2]) for call in client.calls if call[0] == "lease"]

    assert ops[0] == (
        "acquire",
        {"owner": "tester", "task_id": "task-9", "ttl_ms": 5000, "lease_id": None},
    )
    assert ops[1] == (
        "renew",
        {"owner": None, "task_id": None, "ttl_ms": None, "lease_id": "lease-1"},
    )
    assert ops[2] == (
        "release",
        {"owner": None, "task_id": None, "ttl_ms": None, "lease_id": "lease-1"},
    )


def test_screen_methods_normalize_point_forms_and_record_results():
    client = FakeAppClient()
    recorded = []
    screen = Screen(client, recorded.append)
    screen.acquire()

    screen.click(Point(10, 20), button="right", count=2)
    screen.click((30, 40))
    screen.click({"x": 50, "y": 60})
    screen.move(70, 80)
    screen.drag((1, 2), Point(3, 4), duration_ms=100)
    screen.scroll("up", 5, x=90, y=100)
    screen.scroll()
    screen.type_text("hello")
    screen.key("ctrl+c")
    screen.key(["ctrl", "v"])

    wait_result = screen.wait(0)
    actions = _actions(client)

    assert actions[0][1:] == (
        "click",
        "lease-1",
        {"point": {"x": 10, "y": 20}, "button": "right", "count": 2},
    )
    assert actions[1][3] == {"point": {"x": 30, "y": 40}, "button": "left", "count": 1}
    assert actions[2][3] == {"point": {"x": 50, "y": 60}, "button": "left", "count": 1}
    assert actions[3][1:] == ("hover", "lease-1", {"point": {"x": 70, "y": 80}})
    assert actions[4][1:] == (
        "drag",
        "lease-1",
        {
            "point": {"x": 1, "y": 2},
            "to_point": {"x": 3, "y": 4},
            "duration_ms": 100,
        },
    )
    assert actions[5][3] == {
        "direction": "up",
        "amount": 5,
        "point": {"x": 90, "y": 100},
    }
    assert actions[6][3] == {"direction": "down", "amount": 3}
    assert actions[7][1:] == ("type_text", "lease-1", {"text": "hello"})
    assert actions[8][1:] == ("keys", "lease-1", {"keys": "ctrl+c"})
    assert actions[9][1:] == ("keys", "lease-1", {"keys": "ctrl+v"})
    assert wait_result.ok
    assert wait_result.action == "wait"
    assert len(recorded) == 11
    assert recorded[-1] is wait_result


def test_screen_invalid_point_raises():
    client = FakeAppClient()
    screen = Screen(client)
    screen.acquire()

    with pytest.raises(AppHarnessError) as exc:
        screen.click("not-a-point")

    assert exc.value.kind == "invalid_request"
    assert _actions(client) == []


def _client_with_request(monkeypatch, response):
    client = AppClient.__new__(AppClient)
    client.timeout_ms = 1000
    client.last_notes = []
    client._snapshot_cache = {("cached",): object()}
    calls = []

    def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        return response

    monkeypatch.setattr(client, "_request", fake_request)
    return client, calls


def test_control_lease_posts_expected_payload(monkeypatch):
    response = {
        "active": True,
        "lease_id": "lease-1",
        "owner": "agent",
        "task_id": "task-1",
        "expires_in_ms": 30000,
    }
    client, calls = _client_with_request(monkeypatch, response)

    data = client.control_lease("acquire", owner="agent", task_id="task-1", ttl_ms=5000)

    assert data == response
    assert calls == [
        (
            "POST",
            "/api/app/control/lease",
            {
                "op": "acquire",
                "owner": "agent",
                "task_id": "task-1",
                "ttl_ms": 5000,
                "lease_id": None,
            },
        )
    ]


def test_screen_action_posts_points_and_clears_snapshot_cache(monkeypatch):
    response = {
        "action": "click",
        "delivered": True,
        "verified": True,
        "uncertain": False,
    }
    client, calls = _client_with_request(monkeypatch, response)

    result = client.screen_action(
        "click",
        "lease-1",
        point=Point(10, 20),
        button="left",
        count=1,
    )

    assert result.ok
    assert result.action == "click"
    assert client._snapshot_cache == {}
    assert calls == [
        (
            "POST",
            "/api/app/screen/action",
            {
                "action": "click",
                "point": {"x": 10, "y": 20},
                "to_point": None,
                "button": "left",
                "count": 1,
                "duration_ms": None,
                "direction": None,
                "amount": None,
                "text": None,
                "keys": None,
                "lease_id": "lease-1",
            },
        )
    ]


def test_observe_uses_capture_metadata():
    class MetadataClient(FakeAppClient):
        def capture_screen(self):
            return self.png, {"origin_x": -1920, "origin_y": -40, "scale": 1.25}

    frame = Screen(MetadataClient()).observe()

    assert frame.width == 800
    assert frame.height == 600
    assert frame.origin_x == -1920
    assert frame.origin_y == -40
    assert frame.scale == 1.25


def test_app_client_capture_screen_decodes_metadata():
    client = AppClient.__new__(AppClient)
    png = _png()
    envelope = {
        "ok": True,
        "data": {
            "png_base64": base64.b64encode(png).decode("ascii"),
            "metadata": {"origin_x": 12, "origin_y": -3, "scale": 2.0},
        },
    }
    captured = {}

    def request_raw(method, path, payload=None):
        captured["request"] = (method, path, payload)
        return json.dumps(envelope).encode("utf-8")

    client._request_raw = request_raw
    decoded, metadata = client.capture_screen()

    assert decoded == png
    assert metadata == {"origin_x": 12, "origin_y": -3, "scale": 2.0}
    assert captured["request"] == (
        "POST",
        "/api/app/screenshot",
        {
            "window": "",
            "full_screen": True,
            "include_metadata": True,
            "format": "jpeg",
            "quality": 85,
            "max_side": 1280,
        },
    )
