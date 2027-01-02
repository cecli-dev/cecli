"""Tests for the computer-use mockup core."""

from __future__ import annotations

import io
import logging
import threading

import pytest
from PIL import Image

from cecli.helpers.computer_use import (  # LalcLocator removed
    BackendResult,
    ControlBusy,
    FakeScreenBackend,
    GoalLoop,
    GoalRequest,
    InMemoryControlLease,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.config import DEFAULT_POST_ACTION_DELAY_MS
from tests.computer_use._fake_locator import FakeLocator as LalcLocator


class SequencePlanner:
    """Planner returning a fixed sequence of action mappings."""

    def __init__(self, actions):
        self._actions = list(actions)
        self.states = []

    def next_action(self, state):
        self.states.append(state)

        if not self._actions:
            return {"type": "done"}

        return self._actions.pop(0)


class ScalingBackend(FakeScreenBackend):
    """Fake backend whose frames carry non-zero origin and scale."""

    def observe(self):
        frame = super().observe()

        return ScreenFrame(
            frame_id=frame.frame_id,
            png=frame.png,
            width=frame.width,
            height=frame.height,
            origin_x=100,
            origin_y=50,
            scale=2.0,
            captured_at=frame.captured_at,
        )


class FakeLalc:
    """Minimal async LALC stand-in tracking probe and locate calls."""

    def __init__(self):
        self.mode_family = None
        self.probe_calls = 0
        self.locate_calls = 0

    async def probe(self, image):
        self.probe_calls += 1
        self.mode_family = "choice"

        return object()

    async def locate(self, image, description, *, auto_probe=True):
        self.locate_calls += 1

        return {"x": 42, "y": 84, "confidence": 0.8, "description": description}


def test_fake_backend_records_actions_and_fresh_frames():
    backend = FakeScreenBackend(width=100, height=80)
    first = backend.observe()
    second = backend.observe()

    assert first.frame_id != second.frame_id
    assert first.png != second.png
    image = Image.open(io.BytesIO(first.png))
    assert image.size == (100, 80)

    assert backend.click(Point(10, 20), button="right", count=2).ok
    assert backend.move((5, 6)).ok
    assert backend.drag((1, 2), (3, 4), duration_ms=125).ok
    assert backend.scroll("down", 4, point=Point(7, 8)).ok
    assert backend.type_text("hello").ok
    assert backend.key(["ctrl", "s"]).ok

    assert backend.actions == [
        {"type": "click", "point": {"x": 10, "y": 20}, "button": "right", "count": 2},
        {"type": "move", "point": {"x": 5, "y": 6}},
        {
            "type": "drag",
            "start": {"x": 1, "y": 2},
            "end": {"x": 3, "y": 4},
            "duration_ms": 125,
        },
        {"type": "scroll", "direction": "down", "amount": 4, "point": {"x": 7, "y": 8}},
        {"type": "type_text", "text": "hello"},
        {"type": "key", "keys": ["ctrl", "s"]},
    ]


def test_lease_blocks_second_owner_and_releases():
    now = [10.0]
    lease = InMemoryControlLease(clock=lambda: now[0])
    info = lease.acquire("alice", "task-1", 1000)

    with pytest.raises(ControlBusy):
        lease.acquire("bob", "task-2", 1000)

    now[0] = 10.5
    renewed = lease.renew(info)
    assert renewed.expires_at == pytest.approx(11.5)

    with pytest.raises(ControlBusy):
        lease.renew("wrong-id")

    assert lease.release(info)
    assert not lease.release(info)

    bob = lease.acquire("bob", "task-2", 1000)
    assert bob.owner == "bob"

    now[0] = 12.0
    assert lease.current is None
    assert lease.acquire("carol", "task-3", 1000).owner == "carol"


def test_goal_loop_resolves_target_just_in_time_and_dispatches():
    backend = FakeScreenBackend(width=200, height=200)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save button", "button": "left", "count": 1},
            {"type": "type_text", "text": "done"},
            {"type": "drag", "start": {"x": 1, "y": 2}, "end": [3, 4], "duration_ms": 50},
            {"type": "scroll", "direction": "up", "amount": 2, "target": "document body"},
            {"type": "key", "keys": "enter"},
            {"type": "wait", "duration_ms": 25},
            {"type": "done", "summary": "Saved"},
        ]
    )
    sleeps = []
    locator = LalcLocator(
        locate_fn=lambda frame, description: {"x": 30, "y": 40, "confidence": 0.75}
    )
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=locator,
        sleep=sleeps.append,
    )

    result = loop.run(GoalRequest(goal="save file", success_criteria="saved", max_steps=10))

    assert result.status == "completed"
    assert result.summary == "Saved"
    assert result.ok
    assert [step.action for step in result.steps] == [
        "click",
        "type_text",
        "drag",
        "scroll",
        "key",
        "wait",
        "done",
    ]
    assert result.steps[0].resolved_point == Point(30, 40)
    assert result.steps[0].confidence == 0.75
    assert result.steps[0].target == "Save button"
    assert backend.actions == [
        {"type": "click", "point": {"x": 30, "y": 40}, "button": "left", "count": 1},
        {"type": "type_text", "text": "done"},
        {
            "type": "drag",
            "start": {"x": 1, "y": 2},
            "end": {"x": 3, "y": 4},
            "duration_ms": 50,
        },
        {"type": "scroll", "direction": "up", "amount": 2, "point": {"x": 30, "y": 40}},
        {"type": "key", "keys": "enter"},
    ]
    assert sleeps == [0.025]
    assert result.final_frame.frame_id == "frame-7"
    compact = result.to_dict()
    assert "png" not in compact["final_frame"]
    assert "frame" not in compact["steps"][0]


def test_goal_loop_applies_frame_origin_and_scale():
    backend = ScalingBackend(width=200, height=200)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "icon"},
            {"type": "done"},
        ]
    )
    locator = LalcLocator(locate_fn=lambda frame, description: {"x": 200, "y": 100})
    result = GoalLoop(backend=backend, planner=planner, locator=locator).run(
        GoalRequest(goal="click", success_criteria="clicked")
    )

    assert result.status == "completed"
    assert result.steps[0].resolved_point == Point(200, 100)
    assert backend.actions[0]["point"] == {"x": 200, "y": 100}


def test_goal_loop_observes_fresh_frame_per_step_and_hides_history():
    backend = FakeScreenBackend(width=50, height=50)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "target 1"},
            {"type": "click", "target": "target 2"},
            {"type": "done"},
        ]
    )
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(1, 1)),
    )
    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=5))

    assert result.status == "completed"
    assert backend.observe_count == 3
    frame_ids = [state.frame_id for state in planner.states]
    assert frame_ids == ["frame-1", "frame-2", "frame-3"]

    for state in planner.states:
        assert state.png is not None
        assert len(state.png) > 0
        assert not hasattr(state, "frames")
        assert not hasattr(state, "frame_history")

    assert planner.states[1].last_action["step"] == 1
    assert planner.states[1].last_action["action"] == "click"
    assert len(planner.states[1].scratchpad) == 1
    assert len(planner.states) == 3

    previous_png = planner.states[0].png
    assert planner.states[1].png != previous_png
    assert all(step.frame_id == f"frame-{index}" for index, step in enumerate(result.steps, 1))


def test_goal_loop_blocks_second_owner_and_releases_lease():
    lease = InMemoryControlLease()
    backend = FakeScreenBackend(width=40, height=40)
    busy_errors = []

    def planner(state):
        try:
            lease.acquire("other-owner", "other-task", 1000)
        except ControlBusy as exc:
            busy_errors.append(exc)

        return {"type": "done"}

    first = GoalLoop(
        backend=backend,
        planner=planner,
        lease=lease,
        owner="first-owner",
        task_id="task-1",
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert first.ok
    assert len(busy_errors) == 1
    assert lease.current is None

    second = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "done"}]),
        lease=lease,
        owner="second-owner",
        task_id="task-2",
    ).run(GoalRequest(goal="g2", success_criteria="c2"))

    assert second.ok
    assert lease.current is None


def test_goal_loop_lease_released_when_planner_fails():
    lease = InMemoryControlLease()
    backend = FakeScreenBackend(width=40, height=40)

    def bad_planner(state):
        raise RuntimeError("boom")

    result = GoalLoop(
        backend=backend,
        planner=bad_planner,
        lease=lease,
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "failed"
    assert lease.current is None


def test_goal_loop_cancellation_between_steps():
    backend = FakeScreenBackend(width=40, height=40)
    cancel_event = threading.Event()

    def planner(state):
        cancel_event.set()

        return {"type": "click", "target": "target"}

    lease = InMemoryControlLease()
    result = GoalLoop(
        backend=backend,
        planner=planner,
        lease=lease,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 5)),
    ).run(
        GoalRequest(goal="g", success_criteria="c", max_steps=10),
        cancel_event=cancel_event,
    )

    assert result.status == "cancelled"
    assert len(result.steps) == 1
    assert backend.observe_count == 1
    assert lease.current is None


def test_goal_loop_max_steps_budget():
    backend = FakeScreenBackend(width=40, height=40)
    lease = InMemoryControlLease()

    def always_click(state):
        return {"type": "click", "target": "target"}

    result = GoalLoop(
        backend=backend,
        planner=always_click,
        lease=lease,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(1, 1)),
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=2))

    assert result.status == "max_steps"
    assert "max_steps=2" in result.summary
    assert len(result.steps) == 2
    assert backend.observe_count == 2
    assert lease.current is None


def test_goal_loop_ask_delivers_message_and_continues():
    backend = FakeScreenBackend(width=40, height=40)
    asked = []
    result = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "ask", "question": "Which file?"}]),
        ask_fn=lambda question: asked.append(question) or "queued",
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=3))

    assert result.status == "completed"
    assert asked == ["Which file?"]
    assert result.steps[0].action == "ask"
    assert result.steps[0].status == "ok"
    assert result.steps[0].message == "Which file?"
    assert result.steps[0].result == {"delivered": "queued"}

    messaged = []
    msg_result = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "message", "text": "Finished downloading"}]),
        ask_fn=lambda msg: messaged.append(msg) or "queued",
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=3))

    assert msg_result.status == "completed"
    assert messaged == ["Finished downloading"]
    assert msg_result.steps[0].action == "message"
    assert msg_result.steps[0].status == "ok"
    assert msg_result.steps[0].message == "Finished downloading"
    assert msg_result.steps[0].action_input == {"message": "Finished downloading"}
    assert msg_result.steps[0].result == {"delivered": "queued"}

    unknown = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "teleport"}]),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert unknown.status == "completed"
    assert unknown.steps[0].status == "error"


def test_goal_loop_clear_reports_rejection_and_success():
    backend = FakeScreenBackend(width=40, height=40)
    outcomes = [
        {"cleared": False, "status": "too_early", "message": "wait longer"},
        {"cleared": True, "status": "cleared", "message": "cleared"},
    ]
    planner = SequencePlanner(
        [
            {"type": "clear"},
            {"type": "clear"},
            {"type": "done", "summary": "saved"},
        ]
    )
    planner.clear_history = lambda: outcomes.pop(0)

    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c", max_steps=3)
    )

    assert result.status == "completed"
    assert result.steps[0].action == "clear"
    assert result.steps[0].status == "rejected"
    assert result.steps[0].message == "wait longer"
    assert result.steps[1].action == "clear"
    assert result.steps[1].status == "ok"
    assert result.steps[1].result["cleared"] is True


def test_goal_loop_steering_is_included_in_next_planner_state():
    backend = FakeScreenBackend(width=40, height=40)
    steering = [["Stop and save the file instead"]]
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save"},
            {"type": "done", "summary": "saved"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
        steering_fn=lambda: steering.pop(0) if steering else [],
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert planner.states[0].steering == ["Stop and save the file instead"]
    assert planner.states[1].steering == []


def test_debug_logging_off_by_default_and_on_when_enabled(caplog):
    backend = FakeScreenBackend(width=40, height=40)
    request = GoalRequest(goal="g", success_criteria="c")
    planner = SequencePlanner([{"type": "done"}])

    with caplog.at_level(logging.DEBUG, logger="cecli.helpers.computer_use.goal_loop"):
        caplog.clear()
        GoalLoop(backend=backend, planner=planner, debug=False).run(request)

        assert caplog.records == []

        GoalLoop(backend=backend, planner=SequencePlanner([{"type": "done"}]), debug=True).run(
            request
        )

        messages = [record.getMessage() for record in caplog.records]

    assert any("goal_started" in message for message in messages)
    assert any("step_finished" in message for message in messages)
    assert any("goal_finished" in message for message in messages)


class UnverifiedBackend(FakeScreenBackend):
    """Backend returning delivered-but-unverified results like the bridge."""

    def click(self, point, button="left", count=1):
        return BackendResult(
            action="click",
            delivered=True,
            verified=False,
            message="dispatched",
        )


class UncertainBackend(FakeScreenBackend):
    """Backend returning results with an uncertain outcome."""

    def click(self, point, button="left", count=1):
        return BackendResult(
            action="click",
            delivered=True,
            verified=False,
            uncertain=True,
            message="uncertain outcome",
        )


def test_goal_loop_accepts_delivered_unverified_backend_result():
    backend = UnverifiedBackend(width=40, height=40)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "target"},
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert result.steps[0].status == "ok"
    assert result.steps[0].result["delivered"] is True
    assert result.steps[0].result["verified"] is False


def test_goal_loop_marks_uncertain_backend_result_as_error():
    backend = UncertainBackend(width=40, height=40)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "target"},
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert result.steps[0].status == "error"
    assert result.steps[0].message == "uncertain outcome"


def test_goal_loop_click_supports_right_button():
    backend = FakeScreenBackend(width=50, height=50)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "context item", "button": "right"},
            {"type": "done"},
        ]
    )
    locator = LalcLocator(locate_fn=lambda frame, description: {"x": 10, "y": 20})
    result = GoalLoop(backend=backend, planner=planner, locator=locator).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert backend.actions[0]["button"] == "right"


def test_goal_loop_logs_action_inputs_and_post_action_delay():
    backend = FakeScreenBackend(width=80, height=80)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save", "button": "left", "count": 1},
            {"type": "type_text", "text": "hello\nworld"},
            {"type": "key", "keys": "{BACKSPACE}", "repeat": 2},
            {"type": "done"},
        ]
    )
    locator = LalcLocator(locate_fn=lambda frame, description: Point(5, 6))
    sleeps = []
    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=locator,
        sleep=fake_sleep,
        post_action_delay_ms=100,
    )
    loop._clock = lambda: now[0]
    result = loop.run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert result.steps[0].action_input == {"target": "Save", "button": "left", "count": 1}
    assert result.steps[1].action_input == {"text": "hello\\nworld", "length": 11}
    assert result.steps[2].action_input == {"keys": "{BACKSPACE}", "repeat": 2}
    assert sleeps == [0.1, 0.05, 0.05]
    assert sum(1 for action in backend.actions if action["type"] == "key") == 2
    assert any(
        entry.endswith("-> ok: " + result.steps[2].message)
        and "keys='{BACKSPACE}' repeat=2" in entry
        for entry in planner.states[-1].scratchpad
    )
    assert result.usage["elapsed_ms"] >= 0


def test_goal_loop_stops_repeated_action_on_unchanged_screen():
    class StaticFrameBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame = None

        def observe(self):
            if self.frame is None:
                self.frame = super().observe()

            return self.frame

    backend = StaticFrameBackend()
    planner = SequencePlanner([{"type": "type_text", "text": "x"}] * 5)
    result = GoalLoop(
        backend=backend,
        planner=planner,
        stuck_repeat_limit=2,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=5))

    assert result.status == "max_steps"
    warnings = [step for step in result.steps if step.status == "warning"]
    assert len(warnings) == 2
    assert "Repeated action" in warnings[0].message
    assert "[ref: " in warnings[0].message
    assert warnings[0].message != warnings[1].message
    assert len(backend.actions) == 3


def test_perceptual_frame_digest_ignores_tiny_pixel_noise():
    from PIL import ImageDraw

    from cecli.helpers.computer_use.utils.frame_bundle import (
        frame_fingerprints_match,
        frame_perceptual_digest,
    )

    frames = []

    for offset in (1, 2):
        image = Image.new("RGB", (320, 240), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 150, 240), fill=(20, 20, 20))
        draw.rectangle((180, 30, 300, 60), fill=(60, 120, 200))
        draw.rectangle((50, 100, 250, 180), fill=(230, 220, 100))
        image.putpixel((10 + offset, 10), (255, 0, 0))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        frames.append(buffer.getvalue())

    assert frames[0] != frames[1]
    first = frame_perceptual_digest(frames[0])
    second = frame_perceptual_digest(frames[1])
    assert frame_fingerprints_match(first, second)

    changed = Image.new("RGB", (320, 240), "black")
    buffer = io.BytesIO()
    changed.save(buffer, format="PNG")

    assert not frame_fingerprints_match(first, frame_perceptual_digest(buffer.getvalue()))


def test_goal_loop_stops_repeated_action_on_perceptually_unchanged_frames():
    from PIL import ImageDraw

    class NoisyFrameBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=320, height=240)
            self.counter = 0

        def observe(self):
            self.counter += 1
            image = Image.new("RGB", (320, 240), "white")
            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, 150, 240), fill=(20, 20, 20))
            draw.rectangle((180, 30, 300, 60), fill=(60, 120, 200))
            draw.rectangle((50, 100, 250, 180), fill=(230, 220, 100))
            image.putpixel((10 + self.counter, 10), (255, 0, 0))
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")

            return ScreenFrame(
                frame_id=f"noisy-{self.counter}",
                png=buffer.getvalue(),
                width=320,
                height=240,
            )

    backend = NoisyFrameBackend()
    planner = SequencePlanner([{"type": "type_text", "text": "x"}] * 5)
    result = GoalLoop(
        backend=backend,
        planner=planner,
        stuck_repeat_limit=2,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=5))

    assert result.status == "max_steps"
    warnings = [step for step in result.steps if step.status == "warning"]
    assert len(warnings) == 2
    assert "Repeated action" in warnings[0].message
    assert "[ref: " in warnings[0].message
    assert len(backend.actions) == 3
    assert any(
        state.last_action and state.last_action.get("status") == "warning"
        for state in planner.states
    )
    assert any(
        state.last_action and state.last_action.get("screen_unchanged") for state in planner.states
    )


def test_goal_loop_allows_paste_after_clipboard_changes():
    class ClipboardBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.clipboard = ""

        def key(self, keys):
            result = super().key(keys)

            if str(keys).strip().lower() == "^c":
                self.clipboard = "comment text"

            return result

        def clipboard_text(self):
            return self.clipboard

    backend = ClipboardBackend()
    planner = SequencePlanner(
        [
            {"type": "key", "keys": "^v"},
            {"type": "key", "keys": "^v"},
            {"type": "key", "keys": "^c"},
            {"type": "key", "keys": "^v"},
            {"type": "done", "summary": "pasted"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        stuck_repeat_limit=3,
        sleep=lambda _seconds: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=6))

    assert result.status == "completed"
    assert result.steps[-1].status == "done"
    assert len([action for action in backend.actions if action["type"] == "key"]) == 4


def test_goal_loop_times_out_before_action():
    backend = FakeScreenBackend(width=40, height=40)
    planner = SequencePlanner([{"type": "type_text", "text": "x"}])
    loop = GoalLoop(backend=backend, planner=planner, timeout_s=1.0)
    ticks = iter([0.0, 0.1, 10.0, 10.0])
    loop._clock = lambda: next(ticks)

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=3))

    assert result.status == "timeout"
    assert result.steps[-1].status == "timeout"
    assert backend.actions == []


def test_goal_loop_does_not_trip_stuck_detection_on_waits():
    class StaticFrameBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame = None

        def observe(self):
            if self.frame is None:
                self.frame = super().observe()

            return self.frame

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 10},
            {"type": "wait", "duration_ms": 10},
            {"type": "wait", "duration_ms": 10},
            {"type": "done", "summary": "loaded"},
        ]
    )
    result = GoalLoop(
        backend=StaticFrameBackend(),
        planner=planner,
        stuck_repeat_limit=3,
        sleep=lambda _seconds: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=6))

    assert result.status == "completed"
    assert result.steps[-1].status == "done"


def test_goal_loop_key_repeat_stops_after_failed_backend_result():
    class FailingKeyBackend(FakeScreenBackend):
        def key(self, keys):
            self.actions.append({"type": "key", "keys": keys})

            return BackendResult(
                action="keys",
                delivered=True,
                uncertain=True,
                message="key outcome uncertain",
            )

    backend = FailingKeyBackend(width=40, height=40)
    planner = SequencePlanner(
        [
            {"type": "key", "keys": "{BACKSPACE}", "repeat": 5},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.steps[0].status == "error"
    assert len([action for action in backend.actions if action["type"] == "key"]) == 1
    assert result.steps[0].action_input == {"keys": "{BACKSPACE}", "repeat": 5}


def test_goal_loop_stops_repeating_multi_step_cycle():
    class StaticCycleBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame = None

        def observe(self):
            if self.frame is None:
                self.frame = super().observe()

            return self.frame

    backend = StaticCycleBackend()
    cycle = [
        {"type": "key", "keys": "^a"},
        {"type": "key", "keys": "{BACKSPACE}"},
    ] * 5
    planner = SequencePlanner(cycle)
    result = GoalLoop(backend=backend, planner=planner, stuck_repeat_limit=2).run(
        GoalRequest(goal="edit text", success_criteria="edited", max_steps=10)
    )

    assert result.status == "max_steps"
    warnings = [step for step in result.steps if step.status == "warning"]
    assert len(warnings) == 2
    assert "2-step action cycle" in warnings[0].message
    assert "[ref: " in warnings[0].message
    assert len(result.steps) == 10


def test_goal_loop_allows_repeating_cycle_when_screen_changes():
    from PIL import ImageDraw

    class ChangingFrameBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=160, height=160)
            self.counter = 0

        def observe(self):
            self.counter += 1
            image = Image.new("RGB", (160, 160), "white")
            draw = ImageDraw.Draw(image)
            # Move distinct high-contrast blocks across a 4x4 grid (like 2048 tiles)
            for idx in range(3):
                cell = (self.counter * 3 + idx * 5) % 16
                col = cell % 4
                row = cell // 4
                x0, y0 = col * 40 + 4, row * 40 + 4
                draw.rectangle((x0, y0, x0 + 32, y0 + 32), fill="black")
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")

            return ScreenFrame(
                frame_id=f"changing-{self.counter}",
                png=buffer.getvalue(),
                width=160,
                height=160,
            )

    backend = ChangingFrameBackend()
    cycle = [
        {"type": "key", "keys": "{LEFT}"},
        {"type": "key", "keys": "{DOWN}"},
    ] * 4
    planner = SequencePlanner(cycle)
    result = GoalLoop(backend=backend, planner=planner, stuck_repeat_limit=2).run(
        GoalRequest(goal="play 2048", success_criteria="high score", max_steps=8)
    )

    assert result.status == "max_steps"
    assert not [step for step in result.steps if step.status == "warning"]
    assert len(backend.actions) == 8


def test_goal_loop_reports_clipboard_feedback_after_copy():
    class ClipboardBackend(FakeScreenBackend):
        def __init__(self, text):
            super().__init__(width=80, height=80)
            self.text = text
            self.clipboard_reads = 0

        def clipboard_text(self):
            self.clipboard_reads += 1

            return self.text

    backend = ClipboardBackend("That's actually a good point.\nSecond line")
    planner = SequencePlanner([{"type": "key", "keys": "^c"}, {"type": "done"}])
    sleeps = []
    result = GoalLoop(backend=backend, planner=planner, sleep=sleeps.append).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert backend.clipboard_reads == 1
    assert sleeps == [0.015]
    assert result.steps[0].message == (
        "pressed ^c; clipboard: 41 chars (That's actually a good point.\\nSecond line)"
    )
    assert "clipboard: 41 chars" in planner.states[-1].scratchpad[-1]


def test_goal_loop_reports_empty_and_unavailable_clipboard_feedback():
    class EmptyClipboardBackend(FakeScreenBackend):
        def clipboard_text(self):
            return ""

    backend = EmptyClipboardBackend(width=80, height=80)
    planner = SequencePlanner([{"type": "key", "keys": "^x"}, {"type": "done"}])
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.steps[0].message == "pressed ^x; clipboard: EMPTY (nothing copied)"

    class UnavailableClipboardBackend(FakeScreenBackend):
        def clipboard_text(self):
            return None

    backend = UnavailableClipboardBackend(width=80, height=80)
    planner = SequencePlanner([{"type": "key", "keys": "~c"}, {"type": "done"}])
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.steps[0].message == "pressed ~c; clipboard: unavailable"


def test_goal_loop_only_reads_clipboard_after_copy_shortcuts():
    class ClipboardBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=80, height=80)
            self.clipboard_reads = 0

        def clipboard_text(self):
            self.clipboard_reads += 1

            return "should not be read"

    backend = ClipboardBackend()
    planner = SequencePlanner(
        [{"type": "key", "keys": "{ENTER}"}, {"type": "key", "keys": "^c"}, {"type": "done"}]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert backend.clipboard_reads == 1
    assert "clipboard:" not in result.steps[0].message
    assert "clipboard:" in result.steps[1].message


def test_goal_loop_move_tracks_cursor_and_allows_targetless_click():
    backend = FakeScreenBackend(width=200, height=200)
    planner = SequencePlanner(
        [
            {"type": "hover", "target": "Line chart icon"},
            {"type": "click", "button": "left", "count": 1},
            {"type": "done", "summary": "clicked"},
        ]
    )
    locate_calls = []

    def locate(frame, description):
        locate_calls.append(description)
        return {"x": 75, "y": 40, "confidence": 0.9}

    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=locate),
    ).run(GoalRequest(goal="hover then click", success_criteria="clicked"))

    assert result.status == "completed"
    assert locate_calls == ["Line chart icon"]
    assert backend.actions == [
        {"type": "move", "point": {"x": 75, "y": 40}},
        {"type": "click", "point": {"x": 75, "y": 40}, "button": "left", "count": 1},
    ]
    assert result.steps[1].action_input == {"at_cursor": True, "button": "left", "count": 1}


def test_goal_loop_executes_micro_batch_and_reports_unchanged_clipboard():
    class StaticClipboardBackend(FakeScreenBackend):
        def clipboard_text(self):
            return "Comment Image"

    backend = StaticClipboardBackend(width=100, height=100)
    sleeps = []
    planner = SequencePlanner(
        [
            {
                "type": "batch",
                "actions": [
                    {"type": "click", "target": "top comment", "count": 3},
                    {"type": "key", "keys": "^c"},
                ],
            },
            {"type": "key", "keys": "^c"},
            {"type": "done", "summary": "checked"},
        ]
    )
    locator = LalcLocator(locate_fn=lambda frame, description: Point(20, 30))
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=locator,
        sleep=sleeps.append,
    ).run(GoalRequest(goal="copy", success_criteria="copied"))

    assert result.status == "completed"
    assert len(result.steps) == 3
    assert result.steps[0].action == "batch"
    assert "clipboard: 13 chars (Comment Image)" in (result.steps[0].message or "")
    assert "clipboard: UNCHANGED (still 13 chars: Comment Image)" in (result.steps[1].message or "")
    assert backend.actions[0] == {
        "type": "click",
        "point": {"x": 20, "y": 30},
        "button": "left",
        "count": 3,
    }
    assert backend.actions[1] == {"type": "key", "keys": "^c"}


def test_goal_loop_scroll_until_stops_when_visible_and_on_boundary():
    backend = FakeScreenBackend(width=80, height=80)
    sleeps = []
    checks = []

    def visibility(frame, description):
        checks.append((frame.frame_id, description))
        return (len(checks) >= 2, 100, 10)

    planner = SequencePlanner(
        [
            {
                "type": "scroll",
                "direction": "down",
                "amount": 5,
                "until": "comments section",
                "target": "post body",
                "max_scrolls": 5,
            },
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        sleep=sleeps.append,
        visibility_fn=visibility,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(10, 20)),
    ).run(GoalRequest(goal="find comments", success_criteria="comments visible"))

    assert result.status == "completed"
    assert len(backend.actions) == 2
    assert len(checks) == 2
    assert result.steps[0].action_input["scrolls"] == 2
    assert result.steps[0].action_input["found"] is True
    assert "target visible after 2 scroll(s)" in (result.steps[0].message or "")
    assert result.usage["locator_input_tokens"] == 200
    assert result.usage["locator_output_tokens"] == 20

    class StaticScrollBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=60, height=60)
            self.frame = None

        def observe(self):
            if self.frame is None:
                self.frame = super().observe()

            return self.frame

    boundary_backend = StaticScrollBackend()
    boundary_result = GoalLoop(
        backend=boundary_backend,
        planner=SequencePlanner(
            [
                {
                    "type": "scroll",
                    "direction": "down",
                    "amount": 5,
                    "until": "bottom footer",
                    "target": "page content",
                    "max_scrolls": 5,
                },
                {"type": "done"},
            ]
        ),
        sleep=lambda _s: None,
        visibility_fn=lambda _frame, _desc: False,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(10, 20)),
    ).run(GoalRequest(goal="scroll", success_criteria="done"))

    assert boundary_result.status == "completed"
    assert len(boundary_backend.actions) == 1
    assert boundary_result.steps[0].action_input["boundary_reached"] is True
    assert "reached scroll boundary" in (boundary_result.steps[0].message or "")


def test_goal_loop_drag_defaults_start_to_current_cursor():
    backend = FakeScreenBackend(width=100, height=100)
    planner = SequencePlanner(
        [
            {"type": "move", "point": {"x": 15, "y": 25}},
            {"type": "drag", "end": {"x": 60, "y": 70}},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="drag from cursor", success_criteria="dragged")
    )

    assert result.status == "completed"
    assert backend.actions[1] == {
        "type": "drag",
        "start": {"x": 15, "y": 25},
        "end": {"x": 60, "y": 70},
        "duration_ms": 250,
    }
    assert result.steps[1].action_input["from_cursor"] is True


def test_goal_loop_marks_last_action_screen_unchanged():
    class StaticBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame = None

        def observe(self):
            if self.frame is None:
                self.frame = super().observe()

            return self.frame

    planner = SequencePlanner(
        [
            {"type": "scroll", "direction": "down", "amount": 5, "target": "main pane"},
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=StaticBackend(),
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(10, 20)),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert planner.states[1].last_action["screen_unchanged"] is True


def test_goal_loop_wait_until_changed_returns_early_on_change():
    class ChangeAfterBackend(FakeScreenBackend):
        def __init__(self, observations_before_change):
            super().__init__(width=40, height=40)
            self.initial = super().observe()
            self.observations = 0
            self.change_after = observations_before_change

        def observe(self):
            self.observations += 1

            if self.observations <= self.change_after:
                return self.initial

            return super().observe()

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 1000, "until_changed": True},
            {"type": "done", "summary": "changed"},
        ]
    )
    loop = GoalLoop(
        backend=ChangeAfterBackend(observations_before_change=3),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    wait_result = result.steps[0]
    assert wait_result.result["until_changed"] is True
    assert wait_result.result["changed"] is True
    assert wait_result.result["waited_ms"] == pytest.approx(500.0)
    assert wait_result.action_input["changed"] is True
    assert wait_result.action_input["waited_ms"] == pytest.approx(500.0)
    assert kinds_changed(wait_result.message)
    assert sleeps == pytest.approx([0.25, 0.25])


def test_goal_loop_wait_until_changed_times_out_when_unchanged():
    class StaticBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.initial = super().observe()

        def observe(self):
            return self.initial

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 600, "until_changed": True},
            {"type": "done", "summary": "loaded"},
        ]
    )
    loop = GoalLoop(
        backend=StaticBackend(),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    wait_result = result.steps[0]
    assert wait_result.status == "ok"
    assert wait_result.result["changed"] is False
    assert wait_result.result["waited_ms"] == pytest.approx(600.0)
    assert wait_result.action_input["changed"] is False
    assert "screen unchanged" in (wait_result.message or "")
    assert sleeps == pytest.approx([0.25, 0.25, 0.1])


def test_default_post_action_delay_is_50():
    assert DEFAULT_POST_ACTION_DELAY_MS == 50


def kinds_changed(message):

    return bool(message) and "screen changed" in message


def test_goal_loop_wait_settles_early_after_change():
    class SettlingBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frames = [
                _solid_frame("initial", (255, 255, 255)),
                _solid_frame("changed", (0, 0, 0)),
                _solid_frame("changed", (0, 0, 0)),
            ]
            self.last = self.frames[0]

        def observe(self):
            if self.frames:
                self.last = self.frames.pop(0)

            return self.last

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 1000},
            {"type": "done", "summary": "settled"},
        ]
    )
    loop = GoalLoop(
        backend=SettlingBackend(),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    wait_result = result.steps[0]
    assert wait_result.status == "ok"
    assert wait_result.result["settle"] is True
    assert wait_result.result["changed"] is True
    expected_ms = (1000.0 / 3.0) + 250.0
    assert wait_result.result["waited_ms"] == pytest.approx(expected_ms)
    assert wait_result.action_input["changed"] is True
    assert wait_result.action_input["waited_ms"] == pytest.approx(expected_ms)
    assert kinds_changed(wait_result.message)
    assert sleeps == pytest.approx([1.0 / 3.0, 0.25])


def test_goal_loop_wait_settle_times_out_when_unchanged():
    class StaticBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.initial = _solid_frame("static", (255, 255, 255))

        def observe(self):
            return self.initial

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 600},
            {"type": "done", "summary": "done"},
        ]
    )
    loop = GoalLoop(
        backend=StaticBackend(),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    wait_result = result.steps[0]
    assert wait_result.status == "ok"
    assert wait_result.result["settle"] is True
    assert wait_result.result["changed"] is False
    assert wait_result.result["waited_ms"] == pytest.approx(600.0)
    assert "screen unchanged" in (wait_result.message or "")
    assert sleeps == pytest.approx([0.2, 0.25, 0.15])


def test_goal_loop_skips_redundant_back_to_back_wait():
    class StaticBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.initial = _solid_frame("static", (255, 255, 255))

        def observe(self):
            return self.initial

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 600},
            {"type": "wait", "duration_ms": 1500},
            {"type": "done", "summary": "done"},
        ]
    )
    loop = GoalLoop(
        backend=StaticBackend(),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=5))

    assert result.steps[0].result["waited_ms"] == pytest.approx(600.0)
    assert result.steps[1].result["skipped"] is True
    assert result.steps[1].result["waited_ms"] == pytest.approx(0.0)
    assert "skipped redundant wait" in (result.steps[1].message or "")
    assert sleeps == pytest.approx([0.2, 0.25, 0.15])


def test_goal_loop_skips_redundant_wait_after_settled_window_change():
    class WindowChangingBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.initial = _solid_frame("static", (255, 255, 255))
            self.window_calls = 0

        def observe(self):
            return self.initial

        def windows(self):
            self.window_calls += 1
            title = (
                "New Tab - Google Chrome" if self.window_calls == 1 else "Reddit - Google Chrome"
            )
            return [{"title": title, "foreground": True}]

    now = [0.0]
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 600},
            {"type": "wait", "duration_ms": 1500},
            {"type": "done", "summary": "done"},
        ]
    )
    loop = GoalLoop(
        backend=WindowChangingBackend(),
        planner=planner,
        sleep=fake_sleep,
    )
    loop._clock = lambda: now[0]

    result = loop.run(GoalRequest(goal="g", success_criteria="c", max_steps=5))

    assert result.steps[0].result["waited_ms"] == pytest.approx(600.0)
    assert result.steps[1].result["skipped"] is True
    assert result.steps[1].result["waited_ms"] == pytest.approx(0.0)
    assert sleeps == pytest.approx([0.2, 0.25, 0.15])


def test_goal_loop_wait_fixed_true_disables_settle():
    backend = FakeScreenBackend(width=40, height=40)
    sleeps = []
    planner = SequencePlanner(
        [
            {"type": "wait", "duration_ms": 1000, "fixed": True},
            {"type": "done", "summary": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        sleep=sleeps.append,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    wait_result = result.steps[0]
    assert wait_result.status == "ok"
    assert sleeps == pytest.approx([1.0])
    assert "waited_ms" not in wait_result.result
    assert "settle" not in wait_result.result


def test_goal_loop_batch_refreshes_frame_for_visual_subactions():
    backend = FakeScreenBackend(width=80, height=80)
    locate_frames = []

    def locate(frame, description):
        locate_frames.append((description, frame.frame_id))

        return Point(10, 10)

    planner = SequencePlanner(
        [
            {
                "type": "batch",
                "actions": [
                    {"type": "click", "target": "first"},
                    {"type": "click", "target": "second"},
                ],
            },
            {"type": "done", "summary": "clicked"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=locate),
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert locate_frames == [("first", "frame-1"), ("second", "frame-2")]


def test_goal_loop_batch_interrupts_on_unexpected_screen_change():
    white = _solid_frame("white", (255, 255, 255))
    black = _solid_frame("black", (0, 0, 0))

    class SwitchingBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frames = [white, black]
            self.last = white

        def observe(self):
            self.observe_count += 1

            if self.frames:
                self.last = self.frames.pop(0)

            return self.last

    backend = SwitchingBackend()
    planner = SequencePlanner(
        [
            {
                "type": "batch",
                "actions": [
                    {"type": "type_text", "text": "first"},
                    {"type": "type_text", "text": "second"},
                ],
            },
            {"type": "done", "summary": "interrupted"},
        ]
    )
    result = GoalLoop(backend=backend, planner=planner).run(
        GoalRequest(goal="g", success_criteria="c", max_steps=4)
    )

    batch_result = result.steps[0]
    assert batch_result.status == "ok"
    assert "batch interrupted: unexpected screen change" in (batch_result.message or "")
    assert batch_result.result["interrupted"] is True
    assert backend.actions == [{"type": "type_text", "text": "first"}]
    assert planner.states[1].frame_id == "black"
    assert result.final_frame.frame_id == "black"


def _solid_frame(frame_id, color):
    image = Image.new("RGB", (40, 40), color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    return ScreenFrame(
        frame_id=frame_id,
        png=buffer.getvalue(),
        width=40,
        height=40,
    )


def test_goal_loop_batch_assertion_fast_fails_remaining_actions():
    class WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame_a = _solid_frame("fa", (255, 255, 255))
            self.frame_b = _solid_frame("fb", (0, 0, 0))
            self.active_window = "Google Chrome"
            self.keys_sent = []
            self.current = self.frame_a

        def observe(self):
            return self.current

        def windows(self):
            return [{"title": self.active_window, "foreground": True}]

        def key(self, keys, repeat=1):
            self.keys_sent.append(keys)

            return {"ok": True}

    backend = WindowBackend()
    planner = SequencePlanner(
        [
            {
                "actions": [
                    {"type": "key", "keys": "~r", "expect": "window_changed"},
                    {"type": "key", "keys": "{ENTER}"},
                ]
            },
            {"type": "done", "summary": "ok"},
        ]
    )
    loop = GoalLoop(backend=backend, planner=planner, sleep=lambda _s: None)
    loop._last_active_window = "Google Chrome"
    request = GoalRequest(goal="g", success_criteria="c", max_steps=4)
    step_res, _terminal = loop._execute_batch(
        1,
        "batch",
        {
            "actions": [
                {"type": "key", "keys": "~r", "expect": "window_changed"},
                {"type": "key", "keys": "{ENTER}"},
            ]
        },
        backend.frame_a,
        request,
        stop_check=lambda: None,
    )

    assert step_res.status == "failed"
    assert "batch assertion failed: expected window_changed" in step_res.message
    assert "skipped 1 remaining action" in step_res.message
    assert backend.keys_sent == ["~r"]


def test_goal_loop_batch_assertion_passes_and_continues():
    class WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.frame_a = _solid_frame("fa", (255, 255, 255))
            self.frame_b = _solid_frame("fb", (0, 0, 0))
            self.active_window = "Google Chrome"
            self.keys_sent = []
            self.current = self.frame_a

        def observe(self):
            return self.current

        def windows(self):
            return [{"title": self.active_window, "foreground": True}]

        def key(self, keys, repeat=1):
            self.keys_sent.append(keys)

            if keys == "~r":
                self.active_window = "Run"
                self.current = self.frame_b

            return {"ok": True}

    backend = WindowBackend()
    planner = SequencePlanner([])
    loop = GoalLoop(backend=backend, planner=planner, sleep=lambda _s: None)
    loop._last_active_window = "Google Chrome"
    request = GoalRequest(goal="g", success_criteria="c", max_steps=4)
    step_res, _terminal = loop._execute_batch(
        1,
        "batch",
        {
            "actions": [
                {
                    "type": "key",
                    "keys": "~r",
                    "expect": {
                        "window_changed": True,
                        "screen_changed": True,
                        "active_window_contains": "run",
                    },
                },
                {"type": "key", "keys": "{ENTER}"},
            ]
        },
        backend.frame_a,
        request,
        stop_check=lambda: None,
    )

    assert step_res.status == "ok"
    assert backend.keys_sent == ["~r", "{ENTER}"]


def test_goal_loop_skips_full_screen_and_repeat_inspect():
    from cecli.helpers.computer_use.grounding.direct_vlm import LocatedPoint

    locator_calls = []

    class CountingLocator:
        def locate(self, frame, description, **_kwargs):
            locator_calls.append((frame.frame_id, description))
            return LocatedPoint(x=20.0, y=20.0, confidence=0.9)

    class StaticBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.initial = _solid_frame("static", (255, 255, 255))

        def observe(self):
            return self.initial

    backend = StaticBackend()
    planner = SequencePlanner(
        [
            {"type": "inspect", "target": "current desktop screenshot", "size": 800},
            {"type": "inspect", "target": "Save button icon", "size": 200},
            {"type": "inspect", "target": "Save button icon", "size": 200},
            {"type": "done", "summary": "ok"},
        ]
    )
    loop = GoalLoop(
        backend=backend, planner=planner, locator=CountingLocator(), sleep=lambda _s: None
    )
    request = GoalRequest(goal="g", success_criteria="c", max_steps=6)

    result = loop.run(request)

    assert result.status == "completed"
    assert result.steps[0].result["skipped"] is True
    assert "full desktop screenshot" in (result.steps[0].message or "")
    assert result.steps[2].result["skipped"] is True
    assert "already inspected" in (result.steps[2].message or "")
    assert len(locator_calls) == 1


def test_goal_loop_redirects_taskbar_click_to_focus_window():
    locator_calls = []

    class WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.focused = []

        def windows(self):
            return [
                {"title": "Untitled - Notepad", "process": "notepad.exe", "hwnd": 1},
                {"title": "Google Chrome", "process": "chrome.exe", "hwnd": 2},
            ]

        def activate(self, window=None, **_kwargs):
            self.focused.append(window)
            return {"ok": True, "message": f"focused {window}"}

    class CountingLocator:
        def locate(self, frame, description, **_kwargs):
            locator_calls.append(description)
            return Point(10, 10)

    backend = WindowBackend()
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Notepad icon in taskbar"},
            {"type": "done", "summary": "ok"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=CountingLocator(),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert result.steps[0].action == "focus_window"
    assert backend.focused == ["Untitled - Notepad"]
    assert locator_calls == []
    assert not any(action["type"] == "click" for action in backend.actions)


def test_goal_loop_scroll_target_optional():
    backend = FakeScreenBackend(width=40, height=40)
    locate_calls = []

    def tracking_locate(frame, description):
        locate_calls.append(description)
        return Point(10, 20)

    planner = SequencePlanner(
        [
            {"type": "scroll", "direction": "down", "amount": 5},
            {"type": "scroll", "direction": "down", "amount": 5, "target": "comments"},
            {"type": "done", "summary": "ok"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=tracking_locate),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert result.steps[0].status == "ok"
    assert result.steps[1].status == "ok"
    assert locate_calls == ["comments"]
    assert len(backend.actions) == 2


def test_goal_loop_skips_focus_window_when_already_active():
    class WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.activated = []

        def windows(self):
            return [
                {
                    "title": "New Tab - Google Chrome",
                    "process": "chrome.exe",
                    "hwnd": 1,
                    "foreground": True,
                },
            ]

        def activate(self, window=None, **_kwargs):
            self.activated.append(window)
            return {"ok": True, "message": f"focused {window}"}

    sleeps = []
    backend = WindowBackend()
    planner = SequencePlanner(
        [
            {"type": "focus_window", "window": "New Tab"},
            {"type": "done", "summary": "ok"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        sleep=sleeps.append,
        post_action_delay_ms=100,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert result.steps[0].status == "ok"
    assert result.steps[0].result["skipped"] is True
    assert "already active" in (result.steps[0].message or "")
    assert backend.activated == []
    assert sleeps == []


def test_goal_loop_launch_app_focuses_open_or_launches_closed():
    class WindowBackend(FakeScreenBackend):
        def __init__(self, entries):
            super().__init__(width=40, height=40)
            self._entries = entries
            self.activated = []

        def windows(self):
            return list(self._entries)

        def activate(self, window=None, **_kwargs):
            self.activated.append(window)
            return {"ok": True, "message": f"focused {window}"}

    open_backend = WindowBackend([{"title": "Google Chrome", "process": "chrome.exe", "hwnd": 1}])
    res_open = GoalLoop(
        backend=open_backend,
        planner=SequencePlanner([{"type": "launch_app", "app": "chrome"}, {"type": "done"}]),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert res_open.status == "completed"
    assert res_open.steps[0].action == "focus_window"
    assert open_backend.activated == ["Google Chrome"]
    assert open_backend.actions == []

    closed_backend = WindowBackend([])
    res_closed = GoalLoop(
        backend=closed_backend,
        planner=SequencePlanner(
            [
                {"type": "launch_app"},
                {"type": "launch_app", "app": "notepad"},
                {"type": "done"},
            ]
        ),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert res_closed.status == "completed"
    assert res_closed.steps[0].status == "error"
    assert res_closed.steps[0].message == "launch_app requires an app name"
    assert res_closed.steps[1].action == "launch_app"
    assert res_closed.steps[1].status == "ok"
    assert res_closed.steps[1].message == "launched app notepad"
    assert closed_backend.actions == [
        {"type": "key", "keys": "~r"},
        {"type": "type_text", "text": "notepad"},
        {"type": "key", "keys": "{ENTER}"},
    ]

    spaced_backend = WindowBackend([])
    res_spaced = GoalLoop(
        backend=spaced_backend,
        planner=SequencePlanner(
            [
                {"type": "launch_app", "app": "Google Chrome"},
                {"type": "done"},
            ]
        ),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=3))

    assert res_spaced.status == "completed"
    assert spaced_backend.actions == [
        {"type": "key", "keys": "^{ESC}"},
        {"type": "type_text", "text": "Google Chrome"},
        {"type": "key", "keys": "{ENTER}"},
    ]

    already_quoted_backend = WindowBackend([])
    GoalLoop(
        backend=already_quoted_backend,
        planner=SequencePlanner(
            [
                {"type": "launch_app", "app": '"Google Chrome"'},
                {"type": "done"},
            ]
        ),
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=3))

    assert already_quoted_backend.actions[1] == {"type": "type_text", "text": '"Google Chrome"'}


def test_should_skip_prefetch_restricts_to_non_visual_continuations():
    from cecli.helpers.computer_use.utils.action_results import _should_skip_prefetch

    for skipped in ("wait", "click", "launch_app", "focus_window", "done", "ask", "message"):
        assert _should_skip_prefetch(skipped, {"type": skipped}) is True

    assert _should_skip_prefetch("scroll", {"type": "scroll", "until": "comments"}) is True
    assert _should_skip_prefetch("key", {"type": "key", "keys": "^c"}) is False
    assert _should_skip_prefetch("type_text", {"type": "type_text", "text": "hello"}) is False


def test_goal_loop_skips_observe_after_skipped_focus_window_with_queued_action():
    class CountingWindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=40, height=40)
            self.observe_calls = 0

        def observe(self):
            self.observe_calls += 1
            return super().observe()

        def activate(self, window=None, **_kwargs):
            return {"ok": True, "message": f"focused {window}"}

        def windows(self):
            return [
                {
                    "title": "New Tab - Google Chrome",
                    "process": "chrome.exe",
                    "hwnd": 1,
                    "foreground": True,
                },
            ]

    class QueuedPlanner(SequencePlanner):
        def has_queued_deterministic_action(self):
            return len(self._actions) > 0 and self._actions[0].get("type") in ("key", "type_text")

    backend = CountingWindowBackend()
    planner = QueuedPlanner(
        [
            {"type": "focus_window", "window": "New Tab"},
            {"type": "key", "keys": "^l"},
            {"type": "done", "summary": "ok"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        sleep=lambda _s: None,
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert result.steps[0].result["skipped"] is True
    assert backend.observe_calls == 2
