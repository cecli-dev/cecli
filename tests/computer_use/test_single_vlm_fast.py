"""Tests for single-VLM fast computer-use mode."""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace

from PIL import Image

from cecli.helpers.computer_use.config import (
    ComputerUseSettings,
    parse_computer_use_config,
    resolve_computer_use_settings,
)
from cecli.helpers.computer_use.goal_loop import GoalLoop
from cecli.helpers.computer_use.manager import ComputerGoalManager, ManagedGoal
from cecli.helpers.computer_use.planner import parse_planner_action
from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
from cecli.helpers.computer_use.types import (
    BackendResult,
    GoalRequest,
    Point,
    ScreenFrame,
)
from cecli.helpers.conversation.service import ConversationService
from cecli.helpers.conversation.tags import MessageTag
from cecli.hooks.helpers import HookHelpers
from tests.computer_use._fake_locator import FakeLocator


class _FakeModel:
    def __init__(self, name: str, supports_vision: bool) -> None:
        self.name = name
        self.info = {"supports_vision": supports_vision}
        self.weak_model = None
        self.agent_model = None
        self.use_temperature = None


class _ExplodingLocator:
    def locate(self, *args, **kwargs):
        raise AssertionError("locator must not be called in single-VLM mode")

    def locate_near_point(self, *args, **kwargs):
        raise AssertionError("locator must not be called in single-VLM mode")

    def prefetch(self, *args, **kwargs):
        raise AssertionError("locator must not be called in single-VLM mode")


class _RecordingBackend:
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

    def drag(self, start: Point, end: Point, duration_ms: int = 250) -> BackendResult:
        self.actions.append(
            {"type": "drag", "start": start, "end": end, "duration_ms": duration_ms}
        )
        return BackendResult(action="drag", delivered=True, verified=True)

    def select(self, start: Point, end: Point) -> BackendResult:
        self.actions.append({"type": "select", "start": start, "end": end})
        return BackendResult(action="select", delivered=True, verified=True)

    def scroll(self, direction: str, amount, point: Point | None = None) -> BackendResult:
        self.actions.append(
            {"type": "scroll", "direction": direction, "amount": amount, "point": point}
        )
        return BackendResult(action="scroll", delivered=True, verified=True)

    def key(self, keys: str, **kwargs) -> BackendResult:
        self.actions.append({"type": "key", "keys": keys})
        return BackendResult(action="key", delivered=True, verified=True)


class _FakeCoder:
    def __init__(self) -> None:
        self.uuid = uuid.uuid4().hex
        self.main_model = SimpleNamespace(system_prompt_prefix=None)
        self.total_tokens_sent = 0
        self.total_tokens_received = 0

    def reset_history(self) -> None:
        manager = ConversationService.get_manager(self)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_tag(MessageTag.DONE)
        manager.clear_tag(MessageTag.REMINDER)


def _frame(width: int = 1000, height: int = 1000, frame_id: str = "frame") -> ScreenFrame:
    image = Image.new("RGB", (width, height), (255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return ScreenFrame(
        frame_id=frame_id,
        png=buffer.getvalue(),
        width=width,
        height=height,
    )


def _loop(
    backend: _RecordingBackend | None = None,
    frame: ScreenFrame | None = None,
    **kwargs,
) -> tuple[GoalLoop, _RecordingBackend, ScreenFrame]:
    frame = frame or _frame()
    backend = backend or _RecordingBackend(frame)
    has_locator = "locator" in kwargs
    locator = kwargs.pop("locator") if has_locator else _ExplodingLocator()
    loop = GoalLoop(
        backend=backend,
        planner=None,
        locator=locator,
        single_vlm=True,
        **kwargs,
    )
    return loop, backend, frame


def _request() -> GoalRequest:
    return GoalRequest(goal="test goal", success_criteria="test criteria")


def _single_vlm_settings(**overrides) -> ComputerUseSettings:
    values = dict(
        enabled=True,
        planner_model=_FakeModel("vision-main", True),
        planner_role="model",
        decisions_config=None,
        single_vlm=True,
        streaming=True,
        lookahead_after_first_action=True,
        enable_slot_b_race=False,
        screen_change_threshold=18.0,
        verify_done=True,
    )
    values.update(overrides)
    return ComputerUseSettings(**values)


def _coder_config(config: dict, main_model: _FakeModel | None = None):
    return type(
        "Coder",
        (),
        {
            "agent_config": {"computer_use": config},
            "main_model": main_model or _FakeModel("main", True),
        },
    )()


def test_parse_config_single_vlm_aliases_and_defaults():
    defaults = parse_computer_use_config({"computer_use": {"enabled": True}})
    assert defaults["single_vlm"] is True
    assert defaults["streaming"] is True
    assert defaults["lookahead_after_first_action"] is True
    assert defaults["enable_slot_b_race"] is False
    assert defaults["verify_done"] is True

    parsed = parse_computer_use_config(
        {
            "computer_use": {
                "enabled": True,
                "fast_mode": True,
                "streaming": False,
                "lookahead": False,
                "slot_b_race": True,
                "screen_change_threshold": 9,
                "verify_done": False,
            }
        }
    )
    assert parsed["single_vlm"] is True
    assert parsed["streaming"] is True
    assert parsed["lookahead_after_first_action"] is True
    assert parsed["enable_slot_b_race"] is True
    assert parsed["screen_change_threshold"] == 9.0
    assert parsed["verify_done"] is True

    assert (
        parse_computer_use_config({"computer_use": {"enabled": True, "mode": "fast"}})["single_vlm"]
        is True
    )


def test_resolve_single_vlm_settings_skip_decisions_and_reject_grounding_model():
    coder = _coder_config({"single_vlm": True})
    settings = resolve_computer_use_settings(coder)

    assert settings.single_vlm is True
    assert settings.decisions_config is None
    assert settings.grounding_model is None

    overridden = resolve_computer_use_settings(
        _coder_config({"single_vlm": False, "grounding_model": _FakeModel("other-vision", True)})
    )
    assert overridden.single_vlm is True
    assert overridden.decisions_config is None
    assert overridden.grounding_model is not None
    assert overridden.grounding_model.name == "other-vision"


def test_single_vlm_click_uses_inline_normalized_coordinates():
    locator = FakeLocator(locate_fn=lambda crop, description: Point(270, 260))
    loop, backend, frame = _loop(locator=locator)
    step, stop = loop._execute_click(
        1,
        "click",
        {"type": "click", "x": 500, "y": 400, "target": "Save button"},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert locator.calls == [("frame-qcrop", "Save button")]
    assert backend.actions == [
        {"type": "click", "point": Point(520, 410), "button": "left", "count": 1}
    ]


def test_single_vlm_move_then_click_uses_inline_coordinates():
    locator = FakeLocator(locate_fn=lambda crop, description: Point(260, 270))
    loop, backend, frame = _loop(locator=locator)
    step, stop = loop._execute_move(
        1,
        "move",
        {
            "type": "move",
            "x": 250,
            "y": 500,
            "target": "Submit button",
            "then": "click",
        },
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert locator.calls == [("frame-qcrop", "Submit button")]
    assert backend.actions == [
        {"type": "click", "point": Point(260, 520), "button": "left", "count": 1}
    ]


def test_single_vlm_move_then_select_uses_normalized_end_coordinates():
    loop, backend, frame = _loop()
    step, stop = loop._execute_move(
        1,
        "move",
        {
            "type": "move",
            "x": 100,
            "y": 200,
            "then": "select",
            "end": {"x": 900, "y": 800},
            "copy": True,
        },
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions == [
        {"type": "select", "start": Point(100, 200), "end": Point(900, 800)},
        {"type": "key", "keys": "^c"},
    ]


def test_single_vlm_select_grounds_end_description_and_reports_clipboard():
    def _locate(crop, description):
        if description == "start of range":
            return Point(110, 210)
        return Point(410, 310)

    locator = FakeLocator(locate_fn=_locate)
    frame = _frame()
    backend = _RecordingBackend(frame)
    backend.clipboard_text = lambda: "copied selection"
    loop, backend, frame = _loop(backend=backend, frame=frame, locator=locator)
    step, stop = loop._execute_move(
        1,
        "move",
        {
            "type": "move",
            "x": 100,
            "y": 200,
            "target": "start of range",
            "then": "select",
            "end": {"x": 900, "y": 800, "target": "end of range"},
            "copy": True,
        },
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert locator.calls == [
        ("frame-qcrop", "start of range"),
        ("frame-qcrop", "end of range"),
    ]
    assert backend.actions == [
        {"type": "select", "start": Point(110, 210), "end": Point(910, 810)},
        {"type": "key", "keys": "^c"},
    ]
    assert "clipboard: 16 chars (copied selection)" in step.message


def test_single_vlm_drag_uses_normalized_coordinates():
    loop, backend, frame = _loop()
    step, stop = loop._execute_drag(
        1,
        "drag",
        {"type": "drag", "start": {"x": 100, "y": 200}, "end": [900, 800]},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions == [
        {
            "type": "drag",
            "start": Point(100, 200),
            "end": Point(900, 800),
            "duration_ms": 250,
        }
    ]


def test_single_vlm_scroll_uses_inline_normalized_anchor():
    loop, backend, frame = _loop()
    step, stop = loop._execute_scroll(
        1,
        "scroll",
        {"type": "scroll", "direction": "down", "amount": 3, "x": 500, "y": 500},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert backend.actions == [
        {
            "type": "scroll",
            "direction": "down",
            "amount": 3,
            "point": Point(500, 500),
        }
    ]


def test_single_vlm_descriptions_without_coordinates_return_deterministic_errors():
    loop, backend, frame = _loop()

    click_step, _ = loop._execute_click(
        1,
        "click",
        {"type": "click", "target": "Save button"},
        frame,
        _request(),
        stop_check=lambda: None,
    )
    move_step, _ = loop._execute_move(
        1,
        "move",
        {"type": "move", "target": "Save button"},
        frame,
        _request(),
        stop_check=lambda: None,
    )
    drag_step, _ = loop._execute_drag(
        1,
        "drag",
        {"type": "drag", "start": "A", "end": "B"},
        frame,
        _request(),
        stop_check=lambda: None,
    )
    scroll_step, _ = loop._execute_scroll(
        1,
        "scroll",
        {"type": "scroll", "direction": "down", "target": "Save button"},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    for step in (click_step, move_step, drag_step, scroll_step):
        assert step.status == "error"
        assert "single-VLM mode requires" in step.message

    assert backend.actions == []


def test_single_vlm_click_and_move_then_click_require_plain_language_target():
    loop, backend, frame = _loop()

    steps = [
        loop._execute_click(
            1,
            "click",
            {"type": "click", "x": 500, "y": 400},
            frame,
            _request(),
            stop_check=lambda: None,
        )[0],
        loop._execute_click(
            1,
            "click",
            {"type": "click", "x": 500, "y": 400, "target": "target"},
            frame,
            _request(),
            stop_check=lambda: None,
        )[0],
        loop._execute_move(
            1,
            "move",
            {"type": "move", "x": 250, "y": 500, "then": "click"},
            frame,
            _request(),
            stop_check=lambda: None,
        )[0],
        loop._execute_move(
            1,
            "move",
            {"type": "move", "x": 250, "y": 500, "target": "point", "then": "click"},
            frame,
            _request(),
            stop_check=lambda: None,
        )[0],
    ]

    for step in steps:
        assert step.status == "error"
        assert "plain-language target description" in step.message

    assert backend.actions == []


def test_single_vlm_look_uses_direct_vlm_locator_for_description_crop():
    locator = FakeLocator(locate_fn=lambda frame, description: Point(500, 400))
    loop, backend, frame = _loop(locator=locator)
    step, stop = loop._execute_inspect(
        1,
        "inspect",
        {"type": "inspect", "target": "top comment", "size": 400},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "ok"
    assert step.target == "top comment"
    assert locator.calls == [("frame", "top comment")]
    assert loop._pending_inspect is not None
    assert backend.actions == []


def test_single_vlm_inspect_without_locator_requires_coordinates():
    frame = _frame()
    backend = _RecordingBackend(frame)
    loop = GoalLoop(backend=backend, planner=None, locator=None, single_vlm=True)
    step, stop = loop._execute_inspect(
        1,
        "inspect",
        {"type": "inspect", "target": "Save button"},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert stop is None
    assert step.status == "error"
    assert "configured look locator" in step.message
    assert backend.actions == []


def test_single_vlm_done_skips_separate_verifier():
    def _fail_verify(*args):
        raise AssertionError("verifier called")

    loop, _, frame = _loop(verify_done_fn=_fail_verify)
    step, stop = loop._execute_done(
        1,
        "done",
        {"type": "done", "summary": "finished"},
        frame,
        _request(),
        stop_check=lambda: None,
    )

    assert step.status == "done"
    assert stop == ("completed", "finished")


def test_single_vlm_planner_skips_background_critic_and_adds_prompt():
    coder = _FakeCoder()
    planner = ComputerCoderPlanner(
        coder,
        single_vlm=True,
        enable_background_critic=False,
        critic_fn=lambda state: "warning",
    )

    planner._start_background_critic(
        SimpleNamespace(
            active_window="changed",
            last_action={"action": "note"},
        )
    )

    assert planner._critic_task is None

    planner._ensure_system_message()
    system_messages = HookHelpers.get_messages(coder, tag="system")
    combined = "\n".join(str(message.get("content", "")) for message in system_messages)
    assert "Single-VLM fast mode is active" not in combined
    assert '{"drag"' not in combined
    assert '{"select":' in combined


def test_manager_builds_single_vlm_planner_and_loop_without_locator(monkeypatch):
    captured: dict = {}

    class _FakePlanner:
        def __init__(self, coder, **kwargs) -> None:
            captured["coder"] = coder
            captured["planner_kwargs"] = kwargs

    monkeypatch.setattr(
        "cecli.helpers.computer_use.planner.coder.ComputerCoderPlanner", _FakePlanner
    )
    manager = ComputerGoalManager(coder=_FakeCoder(), settings=_single_vlm_settings())

    try:
        monkeypatch.setattr(manager, "_can_build_computer_coder", lambda: True)
        monkeypatch.setattr(
            manager,
            "_build_computer_coder",
            lambda: SimpleNamespace(main_model=object()),
        )
        planner = manager._get_planner()

        assert planner is not None
        assert captured["planner_kwargs"]["single_vlm"] is True
        assert captured["planner_kwargs"]["enable_background_critic"] is False
        assert callable(captured["planner_kwargs"]["critic_fn"])
        assert captured["planner_kwargs"]["use_streaming"] is True
        assert captured["planner_kwargs"]["lookahead_after_first_action"] is True
        assert captured["planner_kwargs"]["enable_slot_b_race"] is False
        assert captured["planner_kwargs"]["screen_change_threshold"] == 18.0

        monkeypatch.setattr(manager, "_get_planner", lambda: object())
        monkeypatch.setattr(
            "cecli.helpers.computer_use.manager._create_app_client",
            lambda: SimpleNamespace(close_transport=lambda: None),
        )
        monkeypatch.setattr(
            "cecli.helpers.app_harness.computer.create_goal_loop",
            lambda **kwargs: captured.setdefault("loop_kwargs", kwargs) or object(),
        )
        record = ManagedGoal(
            goal_id="goal-test",
            request=GoalRequest(goal="test", success_criteria="done"),
        )
        loop, close = manager._build_loop(record, lambda *args: None)

        assert loop is not None
        assert manager._locator is not None
        assert manager._locator.model is manager.settings.planner_model
        assert captured["loop_kwargs"]["locator"] is manager._locator
        assert captured["loop_kwargs"]["single_vlm"] is True
        assert close() is None
    finally:
        manager.close()


def test_parse_planner_action_supports_coordinate_shorthand():
    assert parse_planner_action('{"click":{"x":500,"y":400,"target":"Save button"}}') == {
        "type": "move",
        "x": 500,
        "y": 400,
        "target": "Save button",
        "then": "click",
    }
    assert parse_planner_action('{"click":[500,400]}') == {
        "type": "move",
        "x": 500,
        "y": 400,
        "then": "click",
    }
    assert parse_planner_action('{"move":{"x":100,"y":200,"target":"OK button"}}') == {
        "type": "move",
        "x": 100,
        "y": 200,
        "target": "OK button",
    }
    assert parse_planner_action('{"key":"^s"}') == {
        "type": "key",
        "keys": "^s",
    }
    assert parse_planner_action('{"text":"hello"}') == {
        "type": "type_text",
        "text": "hello",
    }
    assert parse_planner_action('{"click":"Save button","xy":[500,400]}') == {
        "type": "move",
        "x": 500,
        "y": 400,
        "target": "Save button",
        "then": "click",
    }
    assert parse_planner_action('{"move":"OK button","pos":[100,200]}') == {
        "type": "move",
        "x": 100,
        "y": 200,
        "target": "OK button",
    }
    assert parse_planner_action(
        '{"move":"start","xy":[100,200],"then":"select","end":{"target":"end","xy":[600,500]}}'
    ) == {
        "type": "move",
        "x": 100,
        "y": 200,
        "target": "start",
        "then": "select",
        "end": {"target": "end", "x": 600, "y": 500},
    }


def test_type_text_strips_inline_key_tokens_and_honors_doubled_braces():
    from cecli.helpers.app_harness.models import ActionResult
    from cecli.helpers.computer_use.goal_loop import _strip_inline_key_tokens
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend

    assert _strip_inline_key_tokens("https://www.reddit.com/r/popular/{ENTER}") == (
        "https://www.reddit.com/r/popular/",
        ["{ENTER}"],
    )
    assert _strip_inline_key_tokens("hello{TAB}world{enter}") == (
        "helloworld",
        ["{TAB}", "{enter}"],
    )
    assert _strip_inline_key_tokens("https://example.com/{{ENTER}}") == (
        "https://example.com/{ENTER}",
        [],
    )
    assert _strip_inline_key_tokens("{{foo}}") == ("{foo}", [])
    assert _strip_inline_key_tokens("const x = {foo: 1}") == ("const x = {foo: 1}", [])
    assert _strip_inline_key_tokens("{ENTER}") == ("", ["{ENTER}"])

    backend = FakeScreenBackend(width=20, height=20)
    typed = []
    backend.type_text = lambda t: typed.append(t) or ActionResult(
        action="type_text", delivered=True, verified=True
    )
    calls = []

    def planner(_state):
        calls.append(1)

        if len(calls) == 1:
            return {"type": "type_text", "text": "https://www.reddit.com/r/popular/{ENTER}"}

        if len(calls) == 2:
            return {"type": "type_text", "text": "literal {{ENTER}}"}

        if len(calls) == 3:
            return {"type": "type_text", "text": "{ENTER}"}

        return {"type": "done", "summary": "ok"}

    loop = GoalLoop(backend=backend, planner=planner)
    result = loop.run(GoalRequest(goal="type urls", success_criteria="done", max_steps=5))

    assert result.status == "completed"
    assert typed == ["https://www.reddit.com/r/popular/", "literal {ENTER}"]
    assert "stripped inline key token(s): {ENTER}" in result.steps[0].message
    assert result.steps[1].status == "ok"
    assert result.steps[2].status == "error"
    assert "use a key action instead" in result.steps[2].message


def test_parse_planner_action_expands_scroll_list_shorthand():
    from cecli.helpers.computer_use.planner.parsing import parse_planner_action

    assert parse_planner_action('{"scroll":[500,600,"down"],"amount":10}') == {
        "type": "move",
        "then": "scroll",
        "x": 500,
        "y": 600,
        "direction": "down",
        "amount": 10,
    }
    assert parse_planner_action('{"scroll":[500,600,"up",5]}') == {
        "type": "move",
        "then": "scroll",
        "x": 500,
        "y": 600,
        "direction": "up",
        "amount": 5,
    }


def test_parse_planner_action_treats_free_text_type_key_as_type_text():
    from cecli.helpers.computer_use.planner.parsing import parse_planner_action

    assert parse_planner_action('{"type":"\\n\\n--- Top comment (r/AskUK) ---\\n"}') == {
        "type": "type_text",
        "text": "\n\n--- Top comment (r/AskUK) ---\n",
    }
    assert parse_planner_action('{"type":"bogus_action"}') == {"type": "bogus_action"}
