"""Tests for app launch/close, element and full-screen screenshots, and chords."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cecli.helpers.app_harness import cli  # noqa: E402
from cecli.helpers.app_harness.client import AppClient, AppHarnessError  # noqa: E402


def test_client_launch_posts_app_args_and_options(fake_bridge):
    result = AppClient().launch("notepad", ["a", "b"], cwd="/tmp", wait_ms=500)

    assert fake_bridge.launch_requests[-1] == {
        "app": "notepad",
        "args": ["a", "b"],
        "cwd": "/tmp",
        "wait_ms": 500,
    }
    assert result.app == "notepad"
    assert result.pid == 4242
    assert result.window is not None
    assert result.window.title == "Excel - Book1"


def test_client_launch_defaults_to_an_empty_argument_list(fake_bridge):
    AppClient().launch("notepad")

    assert fake_bridge.launch_requests[-1] == {"app": "notepad", "args": []}


def test_client_launch_surfaces_bridge_errors(fake_bridge):
    fake_bridge.launch_error = {"type": "launch_failed", "message": "boom"}

    with pytest.raises(AppHarnessError) as info:
        AppClient().launch("notepad")

    assert info.value.kind == "launch_failed"


def test_client_launch_requires_an_app(fake_bridge):
    with pytest.raises(AppHarnessError) as info:
        AppClient().launch("")

    assert info.value.kind == "invalid_request"
    assert not fake_bridge.launch_requests


def test_client_launch_returns_no_window_when_the_bridge_has_none(fake_bridge):
    fake_bridge.launch_window = None
    fake_bridge.launch_pid = None

    result = AppClient().launch("notepad")

    assert result.pid is None
    assert result.window is None


def test_client_close_uses_the_close_action(fake_bridge):
    result = AppClient().close("Excel")

    assert result.ok
    assert fake_bridge.action_requests[-1]["action"] == "close"


def test_launch_command_prints_json(fake_bridge, capsys):
    code = cli.main(
        [
            "--json",
            "launch",
            "notepad",
            "--arg",
            "a",
            "--arg",
            "b",
            "--cwd",
            "/tmp",
            "--wait-ms",
            "500",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["app"] == "notepad"
    assert payload["pid"] == 4242
    assert payload["window"]["title"] == "Excel - Book1"
    assert fake_bridge.launch_requests[-1]["args"] == ["a", "b"]


def test_launch_command_prints_a_human_summary(fake_bridge, capsys):
    assert cli.main(["launch", "notepad"]) == 0

    assert "launched notepad (pid=4242)" in capsys.readouterr().out


def test_close_command_reports_the_action(fake_bridge, capsys):
    code = cli.main(["--json", "close", "--window", "Excel"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["action"] == "close"
    assert fake_bridge.action_requests[-1]["action"] == "close"


def test_close_command_requires_a_window(fake_bridge, capsys):
    assert cli.main(["close"]) == 2

    assert "missing --window" in capsys.readouterr().err


def test_screenshot_full_screen_needs_no_window(fake_bridge, tmp_path, capsys):
    out_path = tmp_path / "screen.png"

    code = cli.main(["--json", "screenshot", "--full-screen", "--out", str(out_path)])
    json.loads(capsys.readouterr().out)
    body = fake_bridge.requests[-2]["body"]

    assert code == 0
    assert body["full_screen"] is True
    assert body["window"] == ""
    assert out_path.read_bytes() == fake_bridge.screenshot_png


def test_screenshot_selector_sends_the_resolved_target(fake_bridge, tmp_path, capsys):
    out_path = tmp_path / "element.png"

    code = cli.main(
        [
            "--json",
            "screenshot",
            "--window",
            "Excel",
            "--selector",
            "Button",
            "--out",
            str(out_path),
        ]  # noqa: E501
    )
    json.loads(capsys.readouterr().out)
    body = fake_bridge.requests[-2]["body"]

    assert code == 0
    assert body["window"] == "Excel"
    assert body["target"]["id"] == 2


def test_screenshot_name_flag_sends_a_target(fake_bridge, tmp_path, capsys):
    out_path = tmp_path / "save.png"

    code = cli.main(
        ["--json", "screenshot", "--window", "Excel", "--name", "Save", "--out", str(out_path)]
    )
    json.loads(capsys.readouterr().out)
    body = fake_bridge.requests[-2]["body"]

    assert code == 0
    assert body["target"] == {"name": "Save"}
    assert "full_screen" not in body


def test_screenshot_rejects_full_screen_with_a_selector(fake_bridge, tmp_path, capsys):
    out_path = tmp_path / "nope.png"

    code = cli.main(
        [
            "screenshot",
            "--full-screen",
            "--window",
            "Excel",
            "--selector",
            "Button",
            "--out",
            str(out_path),
        ]
    )

    assert code == 2
    assert "--full-screen" in capsys.readouterr().err
    assert not out_path.exists()


def test_screenshot_rejects_full_screen_with_target_flags(fake_bridge, tmp_path, capsys):
    out_path = tmp_path / "x.png"
    code = cli.main(["screenshot", "--full-screen", "--name", "Save", "--out", str(out_path)])

    assert code == 2
    assert "--full-screen" in capsys.readouterr().err


def test_client_screenshot_rejects_full_screen_with_a_target(fake_bridge):
    with pytest.raises(AppHarnessError) as info:
        AppClient().screenshot(full_screen=True, target={"id": 2})

    assert info.value.kind == "invalid_request"


def test_client_screenshot_requires_a_window_without_full_screen(fake_bridge):
    with pytest.raises(AppHarnessError) as info:
        AppClient().screenshot()

    assert info.value.kind == "invalid_request"


def test_locator_screenshot_crops_to_the_element(fake_bridge):
    data = AppClient().locator("Excel", "Button").screenshot()

    assert data == fake_bridge.screenshot_png
    assert fake_bridge.requests[-1]["body"]["target"]["id"] == 2


def test_keys_command_accepts_a_chord(fake_bridge):
    code = cli.main(["keys", "--window", "Excel", "--chord", "Ctrl+Shift+S"])

    assert code == 0
    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^+s"


def test_keys_command_accepts_several_chords(fake_bridge):
    code = cli.main(["keys", "--window", "Excel", "--chords", "Ctrl+A", "Delete"])

    assert code == 0
    assert fake_bridge.action_requests[-1]["args"]["keys"] == "^a{DELETE}"


def test_keys_command_rejects_two_specifications(fake_bridge):
    with pytest.raises(SystemExit) as info:
        cli.main(["keys", "--window", "Excel", "--keys", "^s", "--chord", "Ctrl+S"])

    assert info.value.code == 2


def test_keys_command_with_a_bad_chord_refuses(fake_bridge, capsys):
    assert cli.main(["keys", "--window", "Excel", "--chord", "Hyper+X"]) == 2

    assert "unknown modifier" in capsys.readouterr().err


def test_script_namespace_exposes_the_new_helpers(fake_bridge, monkeypatch, capsys):
    script = (
        "launched = launch('notepad')\n"
        "print(launched.pid)\n"
        "send_keys('Ctrl+A', window='Excel')\n"
        "close(window='Excel')\n"
        "screenshot(full_screen=True)\n"
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(script))

    code = cli.main([])

    assert code == 0
    assert "4242" in capsys.readouterr().out
    assert any(request["action"] == "keys" for request in fake_bridge.action_requests)
    assert any(request["action"] == "close" for request in fake_bridge.action_requests)
    shots = [
        request for request in fake_bridge.requests if request["path"] == "/api/app/screenshot"
    ]

    assert shots[-1]["body"]["full_screen"] is True
