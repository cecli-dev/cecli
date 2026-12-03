"""Tests for the ``raise`` command and screenshot scale reporting."""

from __future__ import annotations

import json
import sys
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cecli.helpers.app_harness import cli  # noqa: E402


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buffer, format="PNG")

    return buffer.getvalue()


def test_raise_command_activates_the_window(fake_bridge, capsys):
    code = cli.main(["--json", "raise", "--window", "Excel"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["action"] == "activate"
    assert payload["delivered"] is True
    assert fake_bridge.action_requests[0]["action"] == "activate"


def test_screenshot_reports_image_to_window_scale(fake_bridge, tmp_path, capsys):
    fake_bridge.screenshot_png = _png(400, 300)
    out_path = tmp_path / "shot.png"

    code = cli.main(["--json", "screenshot", "--window", "Excel", "--out", str(out_path)])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["image_width"] == 400
    assert payload["image_height"] == 300
    assert payload["window"]["bounds"]["width"] == 800
    assert payload["scale_x"] == 0.5
    assert payload["scale_y"] == 0.5


def test_screenshot_rescale_matches_window_bounds(fake_bridge, tmp_path, capsys):
    from PIL import Image

    fake_bridge.screenshot_png = _png(400, 300)
    out_path = tmp_path / "shot.png"

    code = cli.main(
        ["--json", "screenshot", "--window", "Excel", "--out", str(out_path), "--rescale"]
    )
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert payload["rescaled"] is True
    assert payload["original_width"] == 400
    assert payload["image_width"] == 800
    assert payload["image_height"] == 600
    assert payload["scale_x"] == 1.0
    assert payload["scale_y"] == 1.0
    assert payload["original_scale_x"] == 0.5

    with Image.open(out_path) as image:
        assert image.size == (800, 600)
