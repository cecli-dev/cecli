"""Tests for computer-use planner helpers, config resolution, and the goal manager."""

from __future__ import annotations

import threading
import time

import pytest

from cecli.helpers.computer_use.config import (
    ComputerUseConfigError,
    ComputerUseSettings,
    parse_computer_use_config,
    resolve_computer_use_settings,
    resolve_decisions_config,
    select_vision_planner_model,
)
from cecli.helpers.computer_use.manager import (
    ComputerGoalManager,
    GoalAlreadyRunning,
)
from cecli.helpers.computer_use.planner import (
    parse_planner_action,
)
from cecli.helpers.computer_use.types import GoalResult
from cecli.helpers.decisions import DecisionsConfig


class FakeModel:
    """Minimal model metadata object used for vision selection."""

    def __init__(self, name, supports_vision):
        self.name = name
        self.info = {"supports_vision": supports_vision}
        self.weak_model = None
        self.agent_model = None


class BlockingLoop:
    """Fake loop that stays active until cancelled."""

    def __init__(self, started, observer):
        self.started = started
        self.observer = observer
        self.requests = []

    def run(self, request, cancel_event=None):
        self.requests.append(request)
        self.observer("planning", step=1, frame_id="fake-frame")
        self.started.set()

        while cancel_event is not None and not cancel_event.is_set():
            time.sleep(0.01)

        return GoalResult(status="cancelled", summary="Goal cancelled between steps", steps=[])


def _settings(max_steps=7):
    return ComputerUseSettings(
        enabled=True,
        planner_model=FakeModel("vision-main", True),
        planner_role="model",
        decisions_config=DecisionsConfig(),
        max_steps=max_steps,
    )


def test_select_vision_planner_model_prefers_weak_then_agent_then_main():
    weak = FakeModel("weak", False)
    agent = FakeModel("agent", True)
    main = FakeModel("main", True)
    main.weak_model = weak
    main.agent_model = agent

    chosen, role = select_vision_planner_model(main)

    assert chosen is agent
    assert role == "agent_model"

    weak.info["supports_vision"] = True
    chosen, role = select_vision_planner_model(main)

    assert chosen is weak
    assert role == "weak_model"

    weak.info["supports_vision"] = False
    agent.info["supports_vision"] = False
    chosen, role = select_vision_planner_model(main)

    assert chosen is main
    assert role == "model"


def test_select_vision_planner_model_errors_when_none_support_vision():
    weak = FakeModel("weak", False)
    agent = FakeModel("agent", False)
    main = FakeModel("main", False)
    main.weak_model = weak
    main.agent_model = agent

    with pytest.raises(ComputerUseConfigError, match="vision-capable"):
        select_vision_planner_model(main)


def test_resolve_decisions_config_requires_images_enabled():
    config = resolve_decisions_config(
        {"api": "openai", "model_name": "gpt-6-luna", "supports_images": True}
    )

    assert config.supports_images is True

    with pytest.raises(ComputerUseConfigError, match="supports_images: true"):
        resolve_decisions_config(
            {"api": "openai", "model_name": "gpt-6-luna", "supports_images": False}
        )


def test_parse_computer_use_config_accepts_nested_settings_and_decisions():
    parsed = parse_computer_use_config(
        {
            "computer_use": {
                "enabled": True,
                "max_steps": 12,
                "decisions": {"api": "gemini", "model_name": "gemini-decision-1"},
            }
        }
    )

    assert parsed["enabled"] is True
    assert parsed["max_steps"] == 12
    assert parsed["decisions"]["api"] == "gemini"


def test_parse_computer_use_config_preserves_settings_after_bool_normalization():
    raw = {
        "computer_use": {
            "enabled": True,
            "model": "vllm/gemma-4-e4b-it",
            "max_steps": 12,
            "debug": True,
        }
    }
    first = parse_computer_use_config(raw)
    normalized = {
        "computer_use": first["enabled"],
        "computer_use_settings": first["settings"],
        "computer_use_decisions": first["decisions"],
    }

    second = parse_computer_use_config(normalized)
    assert second["enabled"] is True
    assert second["model"] == "vllm/gemma-4-e4b-it"
    assert second["max_steps"] == 12
    assert second["debug"] is True


def test_resolve_computer_use_settings_with_override_checks_vision(monkeypatch):
    main = FakeModel("main", True)
    coder = type(
        "Coder",
        (),
        {
            "agent_config": {"computer_use": {"model": "vision-override"}},
            "main_model": main,
        },
    )()

    def fake_model(name, from_model=None):
        return FakeModel(name, from_model is main)

    monkeypatch.setattr("cecli.models.Model", fake_model)
    settings = resolve_computer_use_settings(coder)

    assert settings.planner_role == "computer_model"
    assert settings.planner_model.name == "vision-override"
    assert settings.planner_model_name == "vision-override"

    monkeypatch.setattr("cecli.models.Model", lambda name, from_model=None: FakeModel(name, False))

    with pytest.raises(ComputerUseConfigError, match="vision-capable"):
        resolve_computer_use_settings(coder)


def test_resolve_computer_use_settings_default_selection_sets_planner_model_name():
    weak = FakeModel("weak", False)
    agent = FakeModel("agent", True)
    main = FakeModel("main", True)
    main.weak_model = weak
    main.agent_model = agent
    coder = type(
        "Coder",
        (),
        {
            "agent_config": {"computer_use": {"enabled": True}},
            "main_model": main,
        },
    )()

    settings = resolve_computer_use_settings(coder)

    assert settings.planner_model.name == "agent"
    assert settings.planner_model is not agent
    assert settings.planner_model.use_temperature is False
    assert settings.planner_role == "agent_model"
    assert settings.planner_model_name == "agent"


def test_parse_planner_action_maps_yield_and_fenced_json():
    assert parse_planner_action('```json\n{"type":"yield","summary":"done"}\n```') == {
        "type": "done",
        "summary": "done",
    }
    assert parse_planner_action('prefix {"action": "key", "keys": "enter"} suffix') == {
        "action": "key",
        "keys": "enter",
        "type": "key",
    }


def test_goal_manager_dispatches_asynchronously_and_tracks_live_state():
    started = threading.Event()
    loops = []

    def factory(record, observer):
        loop = BlockingLoop(started, observer)
        loops.append(loop)
        return loop

    manager = ComputerGoalManager(settings=_settings(), loop_factory=factory)

    try:
        dispatched = manager.start_goal("open the app", max_steps=4)

        assert dispatched["dispatched"]["status"] == "queued"
        assert started.wait(1.0)
        status = manager.status()
        active = status["active"]
        assert active["status"] == "running"
        assert active["phase"] == "planning"
        assert active["goal"] == "open the app"
        assert active["max_steps"] == 4

        manager.cancel()
        deadline = time.time() + 1.0

        while time.time() < deadline:
            active = manager.status()["active"]

            if active and active["status"] == "cancelled":
                break

            time.sleep(0.01)

        assert manager.status()["active"]["status"] == "cancelled"
        assert loops[0].requests[0].goal == "open the app"
    finally:
        manager.close()


def test_goal_manager_rejects_second_goal_without_replace_and_replaces_with_it():
    started = []
    started_events = []

    def factory(record, observer):
        event = threading.Event()
        started_events.append((record.goal_id, event))
        loop = BlockingLoop(event, observer)
        started.append(loop)
        return loop

    manager = ComputerGoalManager(settings=_settings(), loop_factory=factory)

    try:
        first = manager.start_goal("first goal")["dispatched"]["goal_id"]
        deadline = time.time() + 1.0

        while time.time() < deadline and not started_events:
            time.sleep(0.01)

        assert started_events[0][1].wait(1.0)

        with pytest.raises(GoalAlreadyRunning):
            manager.start_goal("second goal")

        replaced = manager.start_goal("replacement goal", replace=True)

        assert replaced["dispatched"]["status"] == "queued"
        assert replaced["dispatched"]["goal"] == "replacement goal"
        assert replaced["active"]["goal_id"] == first
        assert replaced["active"]["status"] == "cancelling"

        deadline = time.time() + 2.0

        while time.time() < deadline and len(started_events) < 2:
            time.sleep(0.01)

        assert len(started_events) == 2
        assert started_events[1][1].wait(1.0)
        assert manager.status()["active"]["goal"] == "replacement goal"
        assert manager.status()["active"]["status"] == "running"
    finally:
        manager.close()


def test_parse_planner_action_normalizes_action_batch():
    parsed = parse_planner_action(
        '{"actions": [{"type": "press", "keys": "~r"}, {"type": "type", "text": "notepad"}], "note": "open"}'
    )

    assert parsed == {
        "type": "batch",
        "actions": [
            {"type": "key", "keys": "~r"},
            {"type": "type_text", "text": "notepad"},
        ],
        "note": "open",
    }


def test_parse_planner_response_extracts_native_tool_calls_single_and_batch():
    from types import SimpleNamespace

    from cecli.helpers.computer_use.planner import parse_planner_response

    single_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            function=SimpleNamespace(
                                name="click",
                                arguments='{"target": "Save button", "count": 2}',
                            )
                        )
                    ],
                )
            )
        ]
    )
    assert parse_planner_response(None, single_resp) == {
        "type": "click",
        "target": "Save button",
        "count": 2,
    }

    batch_resp = {
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "click",
                                "arguments": '{"target": "top comment", "count": 3}',
                            }
                        },
                        {
                            "function": {
                                "name": "key",
                                "arguments": '{"keys": "^c"}',
                            }
                        },
                    ],
                }
            }
        ]
    }
    assert parse_planner_response("", batch_resp) == {
        "type": "batch",
        "actions": [
            {"type": "click", "target": "top comment", "count": 3},
            {"type": "key", "keys": "^c"},
        ],
    }


def test_parse_planner_response_extracts_unified_computer_actions_tool():
    from cecli.helpers.computer_use.planner import parse_planner_response

    unified_single = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "function": {
                                "name": "computer_actions",
                                "arguments": (
                                    '{"actions": [{"type": "scroll", "direction": "down", '
                                    '"amount": 5, "until": "comments"}]}'
                                ),
                            }
                        }
                    ],
                }
            }
        ]
    }
    assert parse_planner_response(None, unified_single) == {
        "type": "move",
        "then": "scroll",
        "direction": "down",
        "amount": 5,
        "until": "comments",
    }

    unified_chain = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "function": {
                                "name": "computer_actions",
                                "arguments": (
                                    '{"actions": [{"type": "click", "target": "comment", '
                                    '"count": 3}, {"type": "key", "keys": "^c"}]}'
                                ),
                            }
                        }
                    ],
                }
            }
        ]
    }
    assert parse_planner_response(None, unified_chain) == {
        "type": "batch",
        "actions": [
            {"type": "click", "target": "comment", "count": 3},
            {"type": "key", "keys": "^c"},
        ],
    }


def test_resolve_computer_use_settings_defaults_to_model_reasoning_and_allows_override():
    main = FakeModel("deepseek/deepseek-flash", True)
    main.info["litellm_provider"] = "deepseek"
    main.extra_params = {"extra_body": {"reasoning_effort": "high"}}

    default_coder = type(
        "Coder",
        (),
        {
            "agent_config": {"computer_use": {"enabled": True}},
            "main_model": main,
        },
    )()
    default_settings = resolve_computer_use_settings(default_coder)
    assert default_settings.planner_model is not main
    assert default_settings.reasoning_effort == "none"
    assert default_settings.planner_model.use_temperature is False
    assert default_settings.planner_model.extra_params["extra_body"] == {
        "thinking": {"type": "disabled"}
    }
    assert main.extra_params == {"extra_body": {"reasoning_effort": "high"}}

    override_coder = type(
        "Coder",
        (),
        {
            "agent_config": {"computer_use": {"enabled": True, "reasoning_effort": "none"}},
            "main_model": main,
        },
    )()
    settings = resolve_computer_use_settings(override_coder)

    assert settings.planner_model is not main
    assert settings.reasoning_effort == "none"
    assert settings.planner_model.use_temperature is False
    assert settings.planner_model.extra_params["extra_body"] == {"thinking": {"type": "disabled"}}
    assert main.extra_params == {"extra_body": {"reasoning_effort": "high"}}


def test_create_app_client_prefers_live_windows_bridge_on_wsl(monkeypatch, tmp_path):
    from cecli.helpers.app_harness import client as client_module
    from cecli.helpers.app_harness import interop
    from cecli.helpers.computer_use.manager import _create_app_client

    win_bridge = client_module.BridgeFile(
        version=client_module.EXPECTED_BRIDGE_VERSION,
        platform="windows",
        host="127.0.0.1",
        port=56431,
        token="tok",
        path=tmp_path / "windows.json",
    )
    created = []

    class FakeAppClient:
        def __init__(self, bridge=None):
            self.bridge = bridge
            self.closed = False
            created.append(self)

        def state(self):
            return {"platform": "windows"}

        def close_transport(self):
            self.closed = True

    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    monkeypatch.setattr(interop, "is_wsl", lambda: True)
    monkeypatch.setattr(
        client_module,
        "discover_bridge_file",
        lambda *, prefer_windows=False: win_bridge.path if prefer_windows else None,
    )
    monkeypatch.setattr(client_module, "load_bridge_file", lambda path=None: win_bridge)
    monkeypatch.setattr(client_module, "AppClient", FakeAppClient)

    result = _create_app_client()

    assert result.bridge is win_bridge
    assert len(created) == 1
    assert not result.closed


def test_create_app_client_falls_back_when_windows_bridge_unreachable(monkeypatch, tmp_path):
    from cecli.helpers.app_harness import client as client_module
    from cecli.helpers.app_harness import interop
    from cecli.helpers.computer_use.manager import _create_app_client

    win_bridge = client_module.BridgeFile(
        version=client_module.EXPECTED_BRIDGE_VERSION,
        platform="windows",
        host="127.0.0.1",
        port=56431,
        token="tok",
        path=tmp_path / "windows.json",
    )
    created = []

    class FakeAppClient:
        def __init__(self, bridge=None):
            self.bridge = bridge
            self.closed = False
            created.append(self)

        def state(self):
            if self.bridge is win_bridge:
                raise client_module.BridgeUnavailable("stale windows bridge")
            return {"platform": "linux"}

        def close_transport(self):
            self.closed = True

    monkeypatch.delenv("CECLI_BRIDGE_FILE", raising=False)
    monkeypatch.setattr(interop, "is_wsl", lambda: True)
    monkeypatch.setattr(
        client_module,
        "discover_bridge_file",
        lambda *, prefer_windows=False: win_bridge.path if prefer_windows else None,
    )
    monkeypatch.setattr(client_module, "load_bridge_file", lambda path=None: win_bridge)
    monkeypatch.setattr(client_module, "AppClient", FakeAppClient)

    result = _create_app_client()

    assert result.bridge is None
    assert len(created) == 2
    assert created[0].closed is True


def test_goal_manager_steers_active_goal_and_asks_primary(monkeypatch):
    from types import SimpleNamespace

    from cecli.helpers.agents.service import AgentService
    from cecli.helpers.computer_use.manager import ManagedGoal
    from cecli.helpers.computer_use.types import GoalRequest

    started = threading.Event()
    manager = ComputerGoalManager(
        coder=SimpleNamespace(uuid="primary-uuid"),
        settings=_settings(),
        loop_factory=lambda record, observer: BlockingLoop(started, observer),
    )
    captured = {}

    class FakeService:
        def wake_primary(self, coder, message):
            captured["coder"] = coder
            captured["message"] = message
            return "started"

    monkeypatch.setattr(AgentService, "get_instance", classmethod(lambda cls, coder: FakeService()))

    try:
        dispatched = manager.start_goal("open the app")
        assert started.wait(1.0)

        steered = manager.steer("use the keyboard shortcut")
        assert steered["steered"] is True
        assert steered["active"]["steering"] == ["use the keyboard shortcut"]

        record = ManagedGoal(
            goal_id=dispatched["dispatched"]["goal_id"],
            request=GoalRequest(goal="open the app", success_criteria=""),
        )
        assert manager._ask_primary(record, "Which window?") == "started"
        assert captured["coder"] is manager.coder
        assert "Which window?" in captured["message"]
        assert "action='steer'" in captured["message"]
    finally:
        manager.close()


def test_resolve_computer_use_settings_enables_debug_logging_and_transcripts():
    from types import SimpleNamespace

    def resolve(settings, *, cli_debug=False):
        coder = type(
            "Coder",
            (),
            {
                "agent_config": {"computer_use": {"enabled": True, **settings}},
                "main_model": FakeModel("main", True),
                "args": SimpleNamespace(debug=cli_debug),
            },
        )()

        return resolve_computer_use_settings(coder)

    default = resolve({})
    assert default.debug is False
    assert default.save_transcript is False

    transcript_only = resolve({"debug_transcript": True})
    assert transcript_only.debug is False
    assert transcript_only.save_transcript is True

    debug_settings = resolve({"debug": True})
    assert debug_settings.debug is True
    assert debug_settings.save_transcript is True

    cli_debug = resolve({}, cli_debug=True)
    assert cli_debug.debug is True
    assert cli_debug.save_transcript is True
