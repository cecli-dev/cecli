"""Unit tests for per-window last-seen thumbnail caching on done verification."""

from __future__ import annotations

import io

from PIL import Image

from cecli.helpers.computer_use.goal_loop import GoalLoop
from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
from cecli.helpers.computer_use.types import ScreenFrame


def _make_frame(color: tuple[int, int, int]) -> ScreenFrame:
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), color).save(buf, format="PNG")
    return ScreenFrame(frame_id="f", png=buf.getvalue(), width=640, height=360)


def test_window_last_frames_lru_and_exclude_current():
    loop = GoalLoop(backend=FakeScreenBackend(width=640, height=360), planner=None)
    loop._remember_window_frame("Chrome", _make_frame((255, 0, 0)))
    loop._remember_window_frame("Notepad", _make_frame((0, 255, 0)))
    loop._remember_window_frame("Terminal", _make_frame((0, 0, 255)))
    loop._remember_window_frame("Settings", _make_frame((255, 255, 0)))

    assert list(loop._window_last_frames.keys()) == ["Notepad", "Terminal", "Settings"]

    others = loop._recent_other_window_thumbnails(exclude_window="Settings", limit=2)
    assert [title for title, _thumb in others] == ["Terminal", "Notepad"]
    assert all(thumb.startswith(b"\xff\xd8\xff") for _title, thumb in others)

    loop._reset_run_state()
    assert loop._window_last_frames == {}
