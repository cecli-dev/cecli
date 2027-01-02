"""Unit tests for direct voice auto-submit routing to the computer goal agent."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cecli.helpers.computer_use.voice_router import maybe_route_voice_to_computer


class _FakeDecisionsClient:
    def __init__(self, prob: float = 0.9, exc: Exception | None = None):
        self.prob = prob
        self.exc = exc
        self.calls = []

    async def evaluate(self, state, questions):
        self.calls.append((state, questions))

        if self.exc is not None:
            raise self.exc

        return {"computer_use": SimpleNamespace(probability=self.prob)}


class _FakeManager:
    def __init__(self, active=None):
        self._active = active
        self.started = []
        self.steered = []

    def status(self):
        return {"active": self._active, "pending": []}

    def start_goal(self, goal, *, replace=False, **kwargs):
        self.started.append((goal, replace))
        return {"dispatched": {"goal_id": "goal-new123", "status": "queued"}, "active": None}

    def steer(self, message, *, goal_id=None):
        self.steered.append((message, goal_id))
        return {"goal_id": goal_id, "status": "running"}


def _make_coder(enabled=True, manager=None):
    return SimpleNamespace(
        agent_config={"computer_use": enabled, "computer_use_decisions": {"model": "test"}},
        _computer_goal_manager=manager,
    )


def test_voice_router_skips_when_disabled_or_slash_command():
    client = _FakeDecisionsClient(prob=0.95)
    coder_off = _make_coder(enabled=False)
    assert (
        asyncio.run(maybe_route_voice_to_computer(coder_off, "open Chrome", decision_client=client))
        is None
    )

    coder_on = _make_coder(enabled=True)
    assert (
        asyncio.run(maybe_route_voice_to_computer(coder_on, "/voice", decision_client=client))
        is None
    )
    assert client.calls == []


def test_voice_router_falls_back_to_primary_below_threshold_or_error():
    coder = _make_coder(enabled=True)
    low = _FakeDecisionsClient(prob=0.2)
    assert (
        asyncio.run(
            maybe_route_voice_to_computer(coder, "refactor goal_loop.py", decision_client=low)
        )
        is None
    )

    broken = _FakeDecisionsClient(exc=RuntimeError("boom"))
    assert (
        asyncio.run(maybe_route_voice_to_computer(coder, "open Chrome", decision_client=broken))
        is None
    )


def test_voice_router_dispatches_new_goal_and_steers_active_goal(monkeypatch):
    import cecli.helpers.computer_use.config as cfg_mod
    import cecli.helpers.computer_use.manager as mgr_mod

    manager = _FakeManager(active=None)
    monkeypatch.setattr(cfg_mod, "resolve_computer_use_settings", lambda _coder: object())
    monkeypatch.setattr(mgr_mod, "get_goal_manager", lambda _coder, _settings: manager)

    coder = _make_coder(enabled=True, manager=manager)
    client = _FakeDecisionsClient(prob=0.9)

    dispatched = asyncio.run(
        maybe_route_voice_to_computer(coder, "Open Chrome and check Reddit", decision_client=client)
    )
    assert dispatched["mode"] == "dispatch"
    assert dispatched["goal_id"] == "goal-new123"
    assert manager.started == [("Open Chrome and check Reddit", False)]

    manager._active = {"goal_id": "goal-act1", "status": "running", "goal": "Open Chrome"}
    steered = asyncio.run(
        maybe_route_voice_to_computer(coder, "Click the second tab", decision_client=client)
    )
    assert steered["mode"] == "steer"
    assert steered["goal_id"] == "goal-act1"
    assert manager.steered == [("Click the second tab", "goal-act1")]
