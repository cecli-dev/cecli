"""Tests for local contrast click refinement."""

from __future__ import annotations

import io

from PIL import Image

from cecli.helpers.computer_use.config import parse_computer_use_config
from cecli.helpers.computer_use.goal_loop import GoalLoop
from cecli.helpers.computer_use.types import (
    BackendResult,
    GoalRequest,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.utils.click_refine import refine_click_point
from tests.computer_use._fake_locator import FakeLocator


def _make_frame(image: Image.Image, frame_id: str = "frame") -> ScreenFrame:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return ScreenFrame(
        frame_id=frame_id,
        png=buffer.getvalue(),
        width=image.width,
        height=image.height,
    )


def _edge_frame() -> ScreenFrame:
    image = Image.new("RGB", (48, 48), (255, 255, 255))

    for y in range(image.height):
        for x in range(24, image.width):
            image.putpixel((x, y), (0, 0, 0))

    return _make_frame(image, frame_id="edge")


class RecordingBackend:
    """Backend stub that records click and move calls."""

    def __init__(self, frame: ScreenFrame) -> None:
        self.frame = frame
        self.actions: list[dict] = []

    def observe(self) -> ScreenFrame:
        return self.frame

    def click(self, point: Point, button: str = "left", count: int = 1) -> BackendResult:
        self.actions.append({"type": "click", "point": point, "button": button, "count": count})
        return BackendResult(action="click", delivered=True, verified=True)

    def move(self, point: Point) -> BackendResult:
        self.actions.append({"type": "move", "point": point})
        return BackendResult(action="move", delivered=True, verified=True)


def test_refine_click_point_leaves_uniform_area_unchanged():
    frame = _make_frame(Image.new("RGB", (48, 48), (255, 255, 255)))
    refined = refine_click_point(frame, 20, 20)

    assert refined.applied is False
    assert (refined.x, refined.y) == (20.0, 20.0)


def test_refine_click_point_snaps_toward_dominant_edge():
    refined = refine_click_point(_edge_frame(), 20, 20)

    assert refined.applied is True
    assert (refined.x, refined.y) == (22.0, 20.0)
    assert (refined.shift_x, refined.shift_y) == (2.0, 0.0)
    assert refined.gradient >= 100.0


def test_refine_click_point_ignores_weak_contrast():
    image = Image.new("RGB", (48, 48), (255, 255, 255))

    for y in range(image.height):
        for x in range(24, image.width):
            image.putpixel((x, y), (250, 250, 250))

    refined = refine_click_point(_make_frame(image), 20, 20)

    assert refined.applied is False


def test_goal_loop_click_refines_grounded_point_when_enabled():
    frame = _edge_frame()
    backend = RecordingBackend(frame)
    locator = FakeLocator(locate_fn=lambda frame, description: Point(20, 20))
    loop = GoalLoop(
        backend=backend,
        planner=None,
        locator=locator,
        click_refine=True,
    )
    request = GoalRequest(goal="click edge", success_criteria="clicked")
    step, stop = loop._execute_click(
        1,
        "click",
        {"type": "click", "target": "edge"},
        frame,
        request,
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions == [
        {"type": "click", "point": Point(22, 20), "button": "left", "count": 1}
    ]
    assert step.action_input["refine"]["shift_x"] == 2.0


def test_goal_loop_click_refinement_is_opt_in():
    frame = _edge_frame()
    backend = RecordingBackend(frame)
    locator = FakeLocator(locate_fn=lambda frame, description: Point(20, 20))
    loop = GoalLoop(backend=backend, planner=None, locator=locator)
    request = GoalRequest(goal="click edge", success_criteria="clicked")
    step, _ = loop._execute_click(
        1,
        "click",
        {"type": "click", "target": "edge"},
        frame,
        request,
        stop_check=lambda: None,
    )

    assert backend.actions[0]["point"] == Point(20, 20)
    assert "refine" not in step.action_input


def test_goal_loop_move_then_click_refines_but_hover_does_not():
    frame = _edge_frame()
    backend = RecordingBackend(frame)
    locator = FakeLocator(locate_fn=lambda frame, description: Point(20, 20))
    loop = GoalLoop(
        backend=backend,
        planner=None,
        locator=locator,
        click_refine=True,
    )
    request = GoalRequest(goal="click edge", success_criteria="clicked")
    step, _ = loop._execute_move(
        1,
        "move",
        {"type": "move", "target": "edge", "then": "click"},
        frame,
        request,
        stop_check=lambda: None,
    )

    assert backend.actions[0]["point"] == Point(22, 20)
    assert step.action_input["refine"]["shift_x"] == 2.0

    step2, _ = loop._execute_move(
        2,
        "move",
        {"type": "move", "target": "edge", "then": "hover"},
        frame,
        request,
        stop_check=lambda: None,
    )

    assert backend.actions[1]["point"] == Point(20, 20)
    assert "refine" not in step2.action_input


def test_parse_computer_use_click_refine_config():
    defaults = parse_computer_use_config({})
    assert defaults["click_refine"] is True
    assert defaults["click_refine_window"] == 10

    configured = parse_computer_use_config(
        {"computer_use": {"enabled": True, "click_refine": False, "click_refine_window": 6}}
    )
    assert configured["click_refine"] is False
    assert configured["click_refine_window"] == 6
