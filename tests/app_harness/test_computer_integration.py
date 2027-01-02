"""Integration tests between the goal loop and the app-harness screen API."""

from __future__ import annotations

import struct

import pytest

from cecli.helpers.app_harness.client import AppHarnessError
from cecli.helpers.app_harness.computer import (
    AppHarnessScreenBackend,
    ScreenControlLease,
    create_goal_loop,
)
from cecli.helpers.app_harness.models import ActionResult
from cecli.helpers.app_harness.screen import Screen
from cecli.helpers.computer_use import ControlBusy, GoalRequest
from tests.computer_use._fake_locator import FakeLocator as LalcLocator


def _png(width=800, height=600):
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


class FakeGoalClient:
    """Client stand-in returning unverified synthetic screen action results."""

    def __init__(self, verified=False, uncertain=False):
        self.verified = verified
        self.uncertain = uncertain
        self.calls = []
        self.screenshot_calls = []
        self.lease_error = None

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

        if self.lease_error is not None:
            raise self.lease_error

        if op == "acquire":
            return {
                "active": True,
                "lease_id": "lease-42",
                "owner": owner,
                "task_id": task_id,
                "expires_in_ms": ttl_ms,
            }

        if op == "renew":
            return {"active": True, "lease_id": lease_id or "lease-42"}

        return {"active": False}

    def screenshot(self, *, full_screen=False):
        self.screenshot_calls.append({"full_screen": full_screen})

        return _png()

    def screen_action(self, action, lease_id, **kwargs):
        self.calls.append(("action", action, lease_id, kwargs))

        return ActionResult(
            action=action,
            delivered=True,
            verified=self.verified,
            uncertain=self.uncertain,
            message="dispatched" if not self.uncertain else "uncertain outcome",
        )


class SequencePlanner:
    """Planner returning a fixed action sequence."""

    def __init__(self, actions):
        self._actions = list(actions)

    def next_action(self, state):
        if not self._actions:
            return {"type": "done"}

        return self._actions.pop(0)


def test_goal_loop_drives_screen_backend_and_bridge_lease():
    locate_calls = []

    def locate_fn(frame, description):
        locate_calls.append((frame.frame_id, description))

        return {"x": 100, "y": 200, "confidence": 0.9}

    client = FakeGoalClient(verified=False)
    locator = LalcLocator(locate_fn=locate_fn)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "Save button"},
            {"type": "scroll", "direction": "up", "amount": 2, "point": {"x": 5, "y": 6}},
            {"type": "type_text", "text": "hello"},
            {"type": "drag", "start": {"x": 1, "y": 2}, "end": {"x": 3, "y": 4}},
            {"type": "key", "keys": "enter"},
            {"type": "done", "summary": "Finished"},
        ]
    )
    loop = create_goal_loop(
        client=client,
        planner=planner,
        locator=locator,
        owner="tester",
        task_id="task-1",
        lease_ttl_ms=5000,
    )

    assert isinstance(loop.backend, AppHarnessScreenBackend)
    assert isinstance(loop.lease, ScreenControlLease)

    result = loop.run(GoalRequest(goal="finish task", success_criteria="done", max_steps=10))

    assert result.status == "completed"
    assert result.summary == "Finished"
    assert [step.status for step in result.steps] == ["ok"] * 5 + ["done"]
    assert all(step.result and step.result.get("delivered") for step in result.steps[:5])
    assert len(locate_calls) == 1
    assert locate_calls[0][1] == "Save button"

    lease_calls = [(call[1], call[2]) for call in client.calls if call[0] == "lease"]
    actions = [call for call in client.calls if call[0] == "action"]

    assert lease_calls[0] == (
        "acquire",
        {"owner": "tester", "task_id": "task-1", "ttl_ms": 5000, "lease_id": None},
    )
    assert lease_calls[-1][0] == "release"
    assert lease_calls[-1][1]["lease_id"] == "lease-42"
    assert all(op == "renew" for op, _ in lease_calls[1:-1])
    assert [call[1] for call in actions] == [
        "click",
        "scroll",
        "type_text",
        "drag",
        "keys",
    ]
    assert all(call[2] == "lease-42" for call in actions)
    assert actions[0][3] == {"point": {"x": 100, "y": 200}, "button": "left", "count": 1}
    assert actions[1][3] == {
        "direction": "up",
        "amount": 2,
        "point": {"x": 5, "y": 6},
    }
    assert actions[2][3] == {"text": "hello"}
    assert actions[3][3] == {
        "point": {"x": 1, "y": 2},
        "to_point": {"x": 3, "y": 4},
        "duration_ms": 250,
    }
    assert actions[4][3] == {"keys": "{ENTER}"}
    assert len(client.screenshot_calls) == 6
    assert all(call["full_screen"] for call in client.screenshot_calls)


def test_goal_loop_marks_uncertain_screen_action_as_error():
    client = FakeGoalClient(verified=False, uncertain=True)
    planner = SequencePlanner(
        [
            {"type": "click", "target": "target"},
            {"type": "done"},
        ]
    )
    loop = create_goal_loop(
        client=client,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: {"x": 1, "y": 2}),
    )
    result = loop.run(GoalRequest(goal="g", success_criteria="c"))

    assert result.status == "completed"
    assert result.steps[0].status == "error"
    assert result.steps[0].message == "uncertain outcome"


def test_screen_control_lease_translates_busy_errors():
    client = FakeGoalClient()
    client.lease_error = AppHarnessError("control_busy", "desktop is busy")
    lease = ScreenControlLease(Screen(client))

    with pytest.raises(ControlBusy):
        lease.acquire("owner", "task", 1000)


def test_goal_loop_releases_lease_when_screen_action_raises():
    class FailingClient(FakeGoalClient):
        def screen_action(self, action, lease_id, **kwargs):
            raise AppHarnessError("bridge_unavailable", "gone")

    client = FailingClient()
    planner = SequencePlanner(
        [
            {"type": "click", "target": "target"},
            {"type": "done"},
        ]
    )
    loop = create_goal_loop(
        client=client,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: {"x": 1, "y": 2}),
    )
    result = loop.run(GoalRequest(goal="g", success_criteria="c"))

    assert result.steps[0].status == "error"
    lease_ops = [call[1] for call in client.calls if call[0] == "lease"]
    assert lease_ops[0] == "acquire"
    assert lease_ops[-1] == "release"
