"""Tests for the computer-use mockup core."""

from __future__ import annotations

import asyncio
import io
import logging
import threading

import pytest
from PIL import Image

from cecli.helpers.computer_use import (
    BackendResult,
    ControlBusy,
    FakeScreenBackend,
    GoalLoop,
    GoalRequest,
    InMemoryControlLease,
    LalcLocator,
    LocateResult,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.config import DEFAULT_POST_ACTION_DELAY_MS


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


def test_lalc_locator_caches_probe_and_supports_fake_locate():
    fake_lalc = FakeLalc()
    locator = LalcLocator(lalc=fake_lalc, session_id="s1")
    frame = FakeScreenBackend(width=20, height=20).observe()

    first = locator.locate(frame, "Save button")
    second = locator.locate(frame, "Cancel button")

    assert first.x == 42
    assert first.y == 84
    assert first.confidence == 0.8
    assert second.y == 84
    assert fake_lalc.probe_calls == 1
    assert fake_lalc.locate_calls == 2
    assert locator.probed_sessions == {"s1"}

    locator.locate(frame, "Other", session_id="s2")
    assert fake_lalc.probe_calls == 2

    calls = []

    def locate_fn(current_frame, description):
        calls.append((current_frame.frame_id, description))

        return Point(3, 4)

    fake_only = LalcLocator(locate_fn=locate_fn)
    located = fake_only.locate(frame, "target")

    assert located.x == 3
    assert located.y == 4
    assert calls == [(frame.frame_id, "target")]


def test_goal_loop_resolves_target_just_in_time_and_dispatches():
    backend = FakeScreenBackend(width=200, height=200)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save button", "button": "left", "count": 1},
            {"type": "type_text", "text": "done"},
            {"type": "drag", "start": {"x": 1, "y": 2}, "end": [3, 4], "duration_ms": 50},
            {"type": "scroll", "direction": "up", "amount": 2, "point": {"x": 9, "y": 8}},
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
        {"type": "scroll", "direction": "up", "amount": 2, "point": {"x": 9, "y": 8}},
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


def test_goal_loop_ask_user_and_unknown_action():
    backend = FakeScreenBackend(width=40, height=40)
    result = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "ask_user", "question": "Which file?"}]),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "needs_user"
    assert result.summary == "Which file?"

    unknown = GoalLoop(
        backend=backend,
        planner=SequencePlanner([{"type": "teleport"}]),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert unknown.status == "completed"
    assert unknown.steps[0].status == "error"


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
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=locator,
        sleep=sleeps.append,
        post_action_delay_ms=100,
    ).run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert result.steps[0].action_input == {"target": "Save", "button": "left", "count": 1}
    assert result.steps[1].action_input == {"text": "hello\\nworld", "length": 11}
    assert result.steps[2].action_input == {"keys": "{BACKSPACE}", "repeat": 2}
    assert sleeps == [0.1, 0.1, 0.1]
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

    assert result.status == "needs_user"
    assert "Repeated action" in result.summary
    assert len(backend.actions) == 1
    assert result.steps[-1].status == "needs_user"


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


def test_goal_loop_propagates_lalc_metadata_and_usage():
    backend = FakeScreenBackend(width=40, height=40)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save"},
            {"type": "done"},
        ]
    )
    locator = LalcLocator(
        locate_fn=lambda frame, description: {
            "x": 5,
            "y": 6,
            "confidence": 0.8,
            "step1_xy": [4, 5],
            "guesses_executed": 2,
            "gate_triggered": True,
            "gate_reasons": ["low_confidence"],
            "input_tokens": 100,
            "output_tokens": 40,
            "mode_family": "choice",
        }
    )
    result = GoalLoop(backend=backend, planner=planner, locator=locator).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    location = result.steps[0].location
    assert location == {
        "confidence": 0.8,
        "step1_xy": [4.0, 5.0],
        "guesses_executed": 2,
        "gate_triggered": True,
        "gate_reasons": ["low_confidence"],
        "input_tokens": 100,
        "output_tokens": 40,
        "mode_family": "choice",
    }
    assert result.usage["input_tokens"] == 100
    assert result.usage["output_tokens"] == 40
    assert result.usage["total_tokens"] == 140
    assert result.usage["locator_calls"] == 1
    assert result.usage["guesses_executed"] == 2


def test_lalc_locator_rescales_coordinates_and_preserves_metadata():
    class MetadataLalc(FakeLalc):
        async def locate(self, image, description, *, auto_probe=True):
            self.locate_calls += 1

            return LocateResult(
                x=1000.0,
                y=400.0,
                step1_xy=(800.0, 300.0),
                guesses_executed=2,
                gate_triggered=True,
                gate_reasons=["low_confidence"],
                input_tokens=12,
                output_tokens=8,
                mode_family="choice",
            )

    frame = FakeScreenBackend(width=1600, height=800).observe()
    located = LalcLocator(lalc=MetadataLalc()).locate(frame, "target")
    scale_x = 1600 / 1560
    scale_y = 800 / 780

    assert located.x == pytest.approx(1000.0 * scale_x)
    assert located.y == pytest.approx(400.0 * scale_y)
    assert located.step1_xy == pytest.approx((800.0 * scale_x, 300.0 * scale_y))
    assert located.guesses_executed == 2
    assert located.gate_triggered is True
    assert located.gate_reasons == ("low_confidence",)
    assert located.input_tokens == 12
    assert located.output_tokens == 8
    assert located.mode_family == "choice"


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


def test_goal_loop_drag_preserves_both_target_locations():
    backend = FakeScreenBackend(width=80, height=80)
    planner = SequencePlanner(
        [
            {"type": "drag", "start": "source item", "end": "dest item"},
            {"type": "done"},
        ]
    )

    def locate(frame, description):
        return {
            "x": 5,
            "y": 6,
            "confidence": 0.6,
            "guesses_executed": 1,
            "input_tokens": 10 if description == "source item" else 11,
            "output_tokens": 1,
        }

    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=locate),
    ).run(GoalRequest(goal="g", success_criteria="c"))

    location = result.steps[0].location
    assert location["locator_calls"] == 2
    assert location["guesses_executed"] == 2
    assert location["input_tokens"] == 21
    assert location["output_tokens"] == 2
    assert result.usage["locator_calls"] == 2
    assert result.usage["input_tokens"] == 21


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


def test_lalc_locator_refines_high_res_frames_with_full_res_crop():
    class TwoPassLalc(FakeLalc):
        def __init__(self):
            super().__init__()
            self.seen_sizes = []

        async def locate(self, image, description, *, auto_probe=True):
            self.locate_calls += 1
            self.seen_sizes.append(image.size)

            if self.locate_calls == 1:
                return LocateResult(
                    x=780.0,
                    y=80.0,
                    step1_xy=(760.0, 75.0),
                    guesses_executed=1,
                    gate_triggered=False,
                    gate_reasons=[],
                    input_tokens=100,
                    output_tokens=20,
                    mode_family="choice",
                )

            return LocateResult(
                x=332.0,
                y=96.0,
                step1_xy=(320.0, 90.0),
                guesses_executed=2,
                gate_triggered=True,
                gate_reasons=["near_edge"],
                input_tokens=80,
                output_tokens=15,
                mode_family="choice",
            )

    fake_lalc = TwoPassLalc()
    frame = FakeScreenBackend(width=1920, height=1080).observe()
    located = LalcLocator(lalc=fake_lalc).locate(frame, "Insert Line Chart icon")

    assert fake_lalc.probe_calls == 1
    assert fake_lalc.locate_calls == 2
    assert fake_lalc.seen_sizes[0] == (1560, 878)
    assert fake_lalc.seen_sizes[1] == (640, 640)

    coarse_x = 780.0 * (1920 / 1560)
    coarse_y = 80.0 * (1080 / 878)
    expected_left = round(coarse_x - 320.0)
    expected_top = 0

    assert located.x == pytest.approx(expected_left + 332.0)
    assert located.y == pytest.approx(expected_top + 96.0)
    assert located.step1_xy == pytest.approx((coarse_x, coarse_y))
    assert located.guesses_executed == 3
    assert located.gate_triggered is True
    assert located.gate_reasons == ("near_edge",)
    assert located.input_tokens == 180
    assert located.output_tokens == 35
    assert located.mode_family == "choice"


def test_lalc_locator_skips_refinement_when_disabled():
    fake_lalc = FakeLalc()
    frame = FakeScreenBackend(width=1920, height=1080).observe()

    LalcLocator(lalc=fake_lalc, refine_crop_side=0).locate(frame, "Save button")

    assert fake_lalc.locate_calls == 1


def test_goal_loop_inspect_attaches_ephemeral_zoom_crop_only_for_next_step():
    backend = FakeScreenBackend(width=800, height=600)
    planner = SequencePlanner(
        [
            {"type": "inspect", "target": "Charts group", "size": 200},
            {"type": "click", "target": "Line chart icon"},
            {"type": "done", "summary": "clicked"},
        ]
    )
    locator = LalcLocator(
        locate_fn=lambda frame, description: {
            "x": 400,
            "y": 100,
            "input_tokens": 25,
            "output_tokens": 5,
            "guesses_executed": 1,
        }
    )
    result = GoalLoop(backend=backend, planner=planner, locator=locator).run(
        GoalRequest(goal="insert line chart", success_criteria="chart inserted")
    )

    assert result.status == "completed"
    assert planner.states[0].inspect_frame is None
    assert planner.states[1].inspect_frame is not None
    assert planner.states[1].inspect_frame.width == 200
    assert planner.states[1].inspect_frame.height == 200
    assert "Charts group" in (planner.states[1].inspect_label or "")
    assert planner.states[2].inspect_frame is None
    assert result.usage["locator_calls"] == 2
    assert result.usage["locator_input_tokens"] == 50


def test_goal_loop_stops_repeating_multi_step_cycle():
    backend = FakeScreenBackend(width=40, height=40)
    cycle = [
        {"type": "key", "keys": "^a"},
        {"type": "key", "keys": "{BACKSPACE}"},
    ] * 5
    planner = SequencePlanner(cycle)
    result = GoalLoop(backend=backend, planner=planner, stuck_repeat_limit=2).run(
        GoalRequest(goal="edit text", success_criteria="edited", max_steps=10)
    )

    assert result.status == "needs_user"
    assert "2-step action cycle" in result.summary
    assert len(result.steps) == 4


def test_goal_loop_aggregates_planner_and_locator_usage():
    class MeteredPlanner(SequencePlanner):
        def __init__(self, actions):
            super().__init__(actions)
            self.last_usage = {}

        def next_action(self, state):
            self.last_usage = {"input_tokens": 50, "output_tokens": 12}
            return super().next_action(state)

    backend = FakeScreenBackend(width=80, height=80)
    planner = MeteredPlanner(
        [
            {"type": "click", "target": "Save"},
            {"type": "done"},
        ]
    )
    locator = LalcLocator(
        locate_fn=lambda frame, description: {
            "x": 10,
            "y": 10,
            "input_tokens": 100,
            "output_tokens": 20,
            "guesses_executed": 1,
        }
    )
    result = GoalLoop(backend=backend, planner=planner, locator=locator).run(
        GoalRequest(goal="save", success_criteria="saved")
    )

    assert result.usage["planner_calls"] == 2
    assert result.usage["planner_input_tokens"] == 100
    assert result.usage["planner_output_tokens"] == 24
    assert result.usage["locator_input_tokens"] == 100
    assert result.usage["locator_output_tokens"] == 20
    assert result.usage["input_tokens"] == 200
    assert result.usage["output_tokens"] == 44
    assert result.usage["total_tokens"] == 244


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
    assert sleeps == [0.08]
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


def test_goal_loop_near_cursor_refines_in_tight_crop_around_cursor():
    class CursorCropLalc(FakeLalc):
        def __init__(self):
            super().__init__()
            self.seen_sizes = []

        async def locate(self, image, description, *, auto_probe=True):
            self.locate_calls += 1
            self.seen_sizes.append(image.size)

            if self.locate_calls == 1:
                return LocateResult(
                    x=400.0,
                    y=200.0,
                    step1_xy=(390.0, 195.0),
                    guesses_executed=1,
                    gate_triggered=False,
                    gate_reasons=[],
                    input_tokens=50,
                    output_tokens=10,
                    mode_family="choice",
                )

            return LocateResult(
                x=172.0,
                y=155.0,
                step1_xy=(170.0, 150.0),
                guesses_executed=1,
                gate_triggered=False,
                gate_reasons=[],
                input_tokens=40,
                output_tokens=8,
                mode_family="choice",
            )

    fake_lalc = CursorCropLalc()
    backend = FakeScreenBackend(width=1000, height=800)
    planner = SequencePlanner(
        [
            {"type": "move", "target": "Charts group"},
            {"type": "click", "target": "Insert Line Chart icon", "near_cursor": True},
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(lalc=fake_lalc),
    ).run(GoalRequest(goal="refine click", success_criteria="clicked"))

    assert result.status == "completed"
    assert fake_lalc.locate_calls == 2
    assert fake_lalc.seen_sizes == [(1000, 800), (320, 320)]
    # Crop around (400, 200) with side 320 -> left=240, top=40
    assert backend.actions[1]["point"] == {"x": 240 + 172, "y": 40 + 155}
    assert result.steps[1].action_input["near_cursor"] is True


def test_lalc_locator_draws_cursor_marker_on_locate_and_near_point_images():
    class ImageCapturingLalc(FakeLalc):
        def __init__(self):
            super().__init__()
            self.probe_images = []
            self.locate_images = []

        async def probe(self, image):
            self.probe_images.append(image.copy())
            return await super().probe(image)

        async def locate(self, image, description, *, auto_probe=True):
            self.locate_images.append(image.copy())
            return await super().locate(image, description, auto_probe=auto_probe)

    raw_img = Image.new("RGB", (200, 200), (255, 255, 255))
    buf = io.BytesIO()
    raw_img.save(buf, format="PNG")
    frame = ScreenFrame(frame_id="f-white", png=buf.getvalue(), width=200, height=200)

    fake_lalc = ImageCapturingLalc()
    locator = LalcLocator(lalc=fake_lalc)
    locator.locate(frame, "button", cursor_xy=(100.0, 100.0))

    assert fake_lalc.probe_images[0].getpixel((110, 100)) == (255, 255, 255)
    assert fake_lalc.locate_images[0].getpixel((100, 100)) == (255, 255, 255)
    assert fake_lalc.locate_images[0].getpixel((110, 100)) != (255, 255, 255)

    locator.locate_near_point(frame, "button", (100.0, 100.0), crop_side=100)
    near_img = fake_lalc.locate_images[1]
    assert near_img.size == (100, 100)
    assert near_img.getpixel((50, 50)) == (255, 255, 255)
    assert near_img.getpixel((60, 50)) != (255, 255, 255)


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


def test_goal_loop_scroll_target_skips_high_res_refinement():
    fake_lalc = FakeLalc()
    backend = FakeScreenBackend(width=1920, height=1080)
    planner = SequencePlanner(
        [
            {"type": "scroll", "direction": "down", "amount": 5, "point": "main feed"},
            {"type": "done"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(lalc=fake_lalc),
    ).run(GoalRequest(goal="scroll", success_criteria="scrolled"))

    assert result.status == "completed"
    assert fake_lalc.locate_calls == 1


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
                    "max_scrolls": 5,
                },
                {"type": "done"},
            ]
        ),
        sleep=lambda _s: None,
        visibility_fn=lambda _frame, _desc: False,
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
            {"type": "scroll", "direction": "down", "amount": 5},
            {"type": "done"},
        ]
    )
    result = GoalLoop(backend=StaticBackend(), planner=planner).run(
        GoalRequest(goal="g", success_criteria="c")
    )

    assert result.status == "completed"
    assert planner.states[1].last_action["screen_unchanged"] is True


def test_lalc_locator_caps_coarse_guess_when_refining():
    class RecordingLalc:
        def __init__(self):
            self.calls = []
            self.mode_family = None

        async def probe(self, image):
            return object()

        async def locate(self, image, description, *, auto_probe=True, max_guesses=None):
            self.calls.append((image.size, max_guesses))

            if len(self.calls) == 1:
                return {"x": 800, "y": 450}

            return {"x": 320, "y": 320}

    lalc = RecordingLalc()
    frame = FakeScreenBackend(width=1600, height=900).observe()
    located = LalcLocator(lalc=lalc).locate(frame, "target")

    assert len(lalc.calls) == 2
    assert lalc.calls[0][1] == 1
    assert lalc.calls[1][1] is None
    assert located.x > 0
    assert located.y > 0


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
    assert wait_result.result["waited_ms"] == pytest.approx(400.0)
    assert wait_result.action_input["changed"] is True
    assert wait_result.action_input["waited_ms"] == pytest.approx(400.0)
    assert kinds_changed(wait_result.message)
    assert sleeps == pytest.approx([0.2, 0.2])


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
    assert sleeps == pytest.approx([0.2, 0.2, 0.2])


def test_default_post_action_delay_is_100():
    assert DEFAULT_POST_ACTION_DELAY_MS == 100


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
    assert wait_result.result["waited_ms"] == pytest.approx(200.0)
    assert wait_result.action_input["changed"] is True
    assert wait_result.action_input["waited_ms"] == pytest.approx(200.0)
    assert kinds_changed(wait_result.message)
    assert sleeps == pytest.approx([0.2])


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
    assert wait_result.result["waited_ms"] == pytest.approx(400.0)
    assert "screen unchanged" in (wait_result.message or "")
    assert sleeps == pytest.approx([0.2, 0.2])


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

    assert result.steps[0].result["waited_ms"] == pytest.approx(400.0)
    assert result.steps[1].result["skipped"] is True
    assert result.steps[1].result["waited_ms"] == pytest.approx(0.0)
    assert "skipped redundant wait" in (result.steps[1].message or "")
    assert sleeps == pytest.approx([0.2, 0.2])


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


def test_goal_loop_drag_grounds_descriptions_concurrently():
    class ConcurrentLalc(FakeLalc):
        def __init__(self):
            super().__init__()
            self.active = 0
            self.max_active = 0

        async def locate(self, image, description, *, auto_probe=True):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            self.locate_calls += 1

            return {
                "x": 10 if description == "source item" else 60,
                "y": 20,
                "confidence": 0.9,
            }

    lalc = ConcurrentLalc()
    backend = FakeScreenBackend(width=80, height=80)
    planner = SequencePlanner(
        [
            {"type": "drag", "start": "source item", "end": "dest item"},
            {"type": "done", "summary": "dragged"},
        ]
    )
    result = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(lalc=lalc),
    ).run(GoalRequest(goal="g", success_criteria="c", max_steps=4))

    assert result.status == "completed"
    assert lalc.probe_calls == 1
    assert lalc.locate_calls == 2
    assert lalc.max_active == 2
    assert backend.actions[0]["start"] == {"x": 10, "y": 20}
    assert backend.actions[0]["end"] == {"x": 60, "y": 20}


def test_lalc_locator_saves_probe_cache_after_fresh_probe(monkeypatch, tmp_path):
    import cecli.helpers.computer_use.grounding.probe_cache as probe_cache

    saved = []

    def fake_save(api, model_name, mode_family, *, cache_path=None):
        saved.append((api, model_name, mode_family, cache_path))

    monkeypatch.setattr(probe_cache, "save_cached_mode_family", fake_save)
    cache_path = tmp_path / "probe_cache.json"
    frame = FakeScreenBackend(width=20, height=20).observe()

    fake_lalc = FakeLalc()
    locator = LalcLocator(
        lalc=fake_lalc,
        probe_cache_key=("system_one", "von-latest"),
        probe_cache_path=cache_path,
    )
    located = locator.locate(frame, "button")

    assert located.x == 42
    assert saved == [("system_one", "von-latest", "choice", cache_path)]

    locator.locate(frame, "cancel")
    assert len(saved) == 1

    preset_lalc = FakeLalc()
    preset_lalc.mode_family = "choice"
    preset_locator = LalcLocator(
        lalc=preset_lalc,
        probe_cache_key=("other", "model"),
        probe_cache_path=cache_path,
    )
    preset_locator.locate(frame, "button")
    assert len(saved) == 1

    near_lalc = FakeLalc()
    near_locator = LalcLocator(
        lalc=near_lalc,
        probe_cache_key=("api", "model"),
        probe_cache_path=cache_path,
    )
    near_locator.locate_near_point(frame, "button", (10.0, 10.0), crop_side=20)
    assert saved[-1] == ("api", "model", "choice", cache_path)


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
