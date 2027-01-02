"""Tests for Computer tool gating and async goal-loop dispatch."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from cecli.coders.agent_coder import AgentCoder
from cecli.helpers.computer_use.config import ComputerUseSettings
from cecli.helpers.computer_use.manager import ComputerGoalManager
from cecli.helpers.computer_use.types import GoalResult
from cecli.helpers.decisions import DecisionsConfig
from cecli.tools.computer import computer as computer_tool
from cecli.tools.utils.registry import ToolRegistry


class VisionModel:
    """Minimal vision-capable model stand-in."""

    def __init__(self, name="vision-model"):
        self.name = name
        self.info = {"supports_vision": True}
        self.weak_model = None
        self.agent_model = None


class BlockingLoop:
    """Fake goal loop that waits for cancellation."""

    def __init__(self, started):
        self.started = started

    def run(self, request, cancel_event=None):
        self.started.set()

        while cancel_event is not None and not cancel_event.is_set():
            time.sleep(0.01)

        return GoalResult(status="cancelled", summary="cancelled", steps=[])


def _settings():
    return ComputerUseSettings(
        enabled=True,
        planner_model=VisionModel(),
        planner_role="model",
        decisions_config=DecisionsConfig(),
    )


def _coder(computer_use=True):
    return SimpleNamespace(
        args=None,
        start_up_errors=[],
        agent_config={"computer_use": bool(computer_use)},
        main_model=VisionModel(),
    )


def test_registry_hides_computer_tool_by_default_and_enables_with_flag():
    ToolRegistry._tools.clear()
    ToolRegistry._registry.clear()
    ToolRegistry.initialize_registry()

    default = ToolRegistry.build_registry({})
    assert "computer" not in default

    enabled = ToolRegistry.build_registry({"computer_use": True})
    assert "computer" in enabled


def test_registry_does_not_enable_computer_via_includelist_without_flag():
    ToolRegistry._tools.clear()
    ToolRegistry._registry.clear()
    ToolRegistry.initialize_registry()

    registry = ToolRegistry.build_registry(
        {"tools_includelist": ["computer"], "computer_use": False}
    )

    assert "computer" not in registry


def test_agent_config_leaves_gated_tool_lists_to_registry():
    coder = SimpleNamespace(args=None, start_up_errors=[])
    config = AgentCoder._get_agent_config(coder, {"tools_includelist": ["computer", "shell"]})

    assert config["computer_use"] is False
    assert config["tools_includelist"] == ["computer", "shell", "yield"]
    assert "computer" not in config["tools_excludelist"]
    assert not coder.start_up_errors


def test_registry_adds_gated_tool_when_enabled():
    ToolRegistry._tools.clear()
    ToolRegistry._registry.clear()
    ToolRegistry.initialize_registry()

    registry = ToolRegistry.build_registry({"computer_use": True, "tools_includelist": ["shell"]})

    assert "computer" in registry
    assert "shell" in registry


def test_registry_respects_excludelist_for_gated_tools_when_enabled():
    ToolRegistry._tools.clear()
    ToolRegistry._registry.clear()
    ToolRegistry.initialize_registry()

    registry = ToolRegistry.build_registry(
        {
            "computer_use": True,
            "tools_includelist": ["shell"],
            "tools_excludelist": ["computer"],
        }
    )

    assert "computer" not in registry
    assert "shell" in registry


def test_agent_config_parses_nested_decisions_config():
    coder = SimpleNamespace(args=None, start_up_errors=[])
    config = AgentCoder._get_agent_config(
        coder,
        {
            "computer_use": {
                "enabled": True,
                "max_steps": 9,
                "decisions": {
                    "api": "openai",
                    "model_name": "gpt-6-luna",
                    "supports_images": True,
                },
            }
        },
    )

    assert config["computer_use"] is True
    assert config["computer_use_settings"]["max_steps"] == 9
    assert config["computer_use_decisions"]["api"] == "openai"


@pytest.mark.asyncio
async def test_computer_tool_dispatches_without_waiting_for_goal_completion(monkeypatch):
    started = threading.Event()
    coder = _coder(computer_use=True)
    settings = _settings()
    manager = ComputerGoalManager(
        coder,
        settings,
        loop_factory=lambda record, observer: BlockingLoop(started),
    )
    coder._computer_goal_manager = manager
    monkeypatch.setattr(computer_tool, "resolve_computer_use_settings", lambda _coder: settings)

    try:
        response = await computer_tool.Tool.execute(coder, goal="open calculator")
        payload = json.loads(str(response))

        assert not payload["errors"]
        result = json.loads(payload["result"][0]["content"])
        assert result["dispatched"]["status"] == "queued"
        assert started.wait(1.0)

        status_response = await computer_tool.Tool.execute(coder, action="status")
        status_payload = json.loads(str(status_response))
        status = json.loads(status_payload["result"][0]["content"])
        assert status["active"]["status"] == "running"

        cancel_response = await computer_tool.Tool.execute(coder, action="cancel")
        cancel_payload = json.loads(str(cancel_response))

        assert not cancel_payload["errors"]

        deadline = time.time() + 1.0

        while time.time() < deadline:
            if manager.status()["active"]["status"] == "cancelled":
                break

            time.sleep(0.01)

        assert manager.status()["active"]["status"] == "cancelled"
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_computer_tool_refuses_when_computer_use_disabled():
    coder = _coder(computer_use=False)

    response = await computer_tool.Tool.execute(coder, goal="open calculator")
    payload = json.loads(str(response))

    assert payload["errors"]
    assert "computer_use: true" in payload["errors"][0]


def test_computer_tool_schema_exposes_goal_options():
    properties = computer_tool.Tool.SCHEMA["function"]["parameters"]["properties"]

    assert set(properties) == {"action", "goal", "goal_id", "success_criteria"}

    for omitted in ("max_steps", "app", "inputs"):
        assert omitted not in properties


@pytest.mark.asyncio
async def test_computer_tool_dispatch_forwards_structured_goal_fields(monkeypatch):
    captured = []
    coder = _coder(computer_use=True)
    settings = _settings()

    class CaptureLoop:
        def run(self, request, cancel_event=None):
            captured.append(request)

            return GoalResult(
                status="completed",
                summary="done",
                steps=[],
                usage={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
            )

    manager = ComputerGoalManager(
        coder,
        settings,
        loop_factory=lambda record, observer: CaptureLoop(),
    )
    coder._computer_goal_manager = manager
    monkeypatch.setattr(computer_tool, "resolve_computer_use_settings", lambda _coder: settings)

    try:
        response = await computer_tool.Tool.execute(
            coder,
            goal="open Notepad",
            success_criteria="Notepad is visible",
        )
        payload = json.loads(str(response))

        assert not payload["errors"]
        deadline = time.time() + 1.0

        while time.time() < deadline and (
            not captured or manager.status()["active"]["status"] != "completed"
        ):
            time.sleep(0.01)

        assert captured[0].goal == "open Notepad"
        assert captured[0].success_criteria == "Notepad is visible"
        assert captured[0].max_steps == settings.max_steps
        assert captured[0].app is None
        assert captured[0].inputs is None
        assert manager.status()["active"]["usage"]["total_tokens"] == 7
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_computer_tool_steer_queues_message_to_active_goal(monkeypatch):
    started = threading.Event()
    coder = _coder(computer_use=True)
    settings = _settings()
    manager = ComputerGoalManager(
        coder,
        settings,
        loop_factory=lambda record, observer: BlockingLoop(started),
    )
    coder._computer_goal_manager = manager
    monkeypatch.setattr(computer_tool, "resolve_computer_use_settings", lambda _coder: settings)

    try:
        await computer_tool.Tool.execute(coder, goal="open calculator")
        assert started.wait(1.0)

        response = await computer_tool.Tool.execute(
            coder, action="steer", goal="skip the calculator, open notepad"
        )
        payload = json.loads(str(response))

        assert not payload["errors"]
        result = json.loads(payload["result"][0]["content"])
        assert result["steered"] is True
        assert result["message"] == "skip the calculator, open notepad"
        assert result["active"]["steering"] == ["skip the calculator, open notepad"]

        missing = await computer_tool.Tool.execute(coder, action="steer")
        missing_payload = json.loads(str(missing))
        assert missing_payload["errors"]
        assert "requires a non-empty goal" in missing_payload["errors"][0]
    finally:
        manager.close()
