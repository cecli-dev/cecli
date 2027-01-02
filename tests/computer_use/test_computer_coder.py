"""Tests for the ComputerCoder-backed planner architecture."""

from __future__ import annotations

import asyncio
import io
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from cecli.coders import Coder
from cecli.helpers.computer_use import (  # LalcLocator removed
    ComputerCoderPlanner,
    FakeScreenBackend,
    GoalLoop,
    GoalRequest,
    GoalState,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.config import ComputerUseSettings
from cecli.helpers.computer_use.manager import ComputerGoalManager
from cecli.helpers.conversation.service import ConversationService
from cecli.helpers.conversation.tags import MessageTag
from cecli.hooks.helpers import HookHelpers
from tests.computer_use._fake_locator import FakeLocator as LalcLocator


class FakeComputerCoder:
    """Minimal coder stand-in backed by a real ConversationManager."""

    def __init__(self):
        self.uuid = uuid.uuid4().hex
        self.main_model = SimpleNamespace(system_prompt_prefix=None)
        self.total_tokens_sent = 0
        self.total_tokens_received = 0
        self.reset_calls = 0

    def reset_history(self):
        self.reset_calls += 1
        manager = ConversationService.get_manager(self)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_tag(MessageTag.DONE)
        manager.clear_tag(MessageTag.REMINDER)


class FakeModel:
    def __init__(self, name="vision-model"):
        self.name = name
        self.info = {"supports_vision": True}
        self.weak_model = None
        self.agent_model = None


def _frame(color, frame_id="frame-1", width=20, height=20):
    image = Image.new("RGB", (width, height), color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    return ScreenFrame(frame_id=frame_id, png=buffer.getvalue(), width=width, height=height)


def _state(step, goal="open app", frame=None):
    return GoalState(
        goal=goal,
        success_criteria="app is open",
        app=None,
        inputs=None,
        step=step,
        max_steps=5,
        frame=frame,
    )


def _count_images(messages):
    count = 0

    for message in messages:
        content = message.get("content")

        if isinstance(content, list):
            count += sum(1 for part in content if part.get("type") == "image_url")

    return count


def _message_text(message):
    content = message.get("content")

    if isinstance(content, str):
        return content

    return "\n".join(str(part.get("text", "")) for part in content if part.get("type") == "text")


def test_coder_planner_retains_screenshots_until_explicit_clear():
    coder = FakeComputerCoder()
    calls = []

    def complete(messages):
        calls.append(messages)
        last = messages[-1]
        text = _message_text(last)

        if "Summarize the computer-use actions" in text:
            return "SUMMARY-STEP-1"

        return '{"type": "click", "target": "Save button"}'

    planner = ComputerCoderPlanner(
        coder,
        compaction_step_limit=2,
        complete_fn=complete,
    )
    first = planner.next_action(_state(1, frame=_frame((255, 0, 0), "f1")))
    second = planner.next_action(_state(2, frame=_frame((0, 255, 0), "f2")))

    assert first == {"type": "click", "target": "Save button"}
    assert second == {"type": "click", "target": "Save button"}
    assert len(calls) == 2
    cur_messages = HookHelpers.get_messages(coder, tag="cur")
    assert _count_images(cur_messages) == 2

    outcome = planner.clear_history()

    assert outcome["cleared"] is True
    assert outcome["status"] == "cleared"
    cur_messages = HookHelpers.get_messages(coder, tag="cur")
    assert "Step: 1/5" in _message_text(cur_messages[0])
    assert "[screenshot omitted]" in _message_text(cur_messages[0])
    assert _count_images(cur_messages) == 0
    summary_call = calls[-1]
    assert _count_images(summary_call) == 0
    assert any("[screenshot omitted]" in _message_text(message) for message in summary_call)

    planner.next_action(_state(3, frame=_frame((0, 0, 255), "f3")))
    cur_messages = HookHelpers.get_messages(coder, tag="cur")
    assert any(
        "Prior progress summary:\nSUMMARY-STEP-1" in _message_text(message)
        for message in cur_messages
    )
    assert _count_images(cur_messages) == 1


def test_coder_planner_clear_blocks_until_minimum_turns():
    coder = FakeComputerCoder()
    summary_calls = []

    def complete(messages):
        if "Summarize the computer-use actions" in _message_text(messages[-1]):
            summary_calls.append(messages)
            return "SUMMARY-STEP-1"

        return '{"type": "click", "target": "Save button"}'

    planner = ComputerCoderPlanner(
        coder,
        compaction_step_limit=3,
        complete_fn=complete,
    )
    planner.next_action(_state(1, frame=_frame((255, 0, 0), "f1")))

    outcome = planner.clear_history()

    assert outcome["cleared"] is False
    assert outcome["status"] == "too_early"
    assert outcome["remaining_turns"] == 2
    assert summary_calls == []
    assert _count_images(HookHelpers.get_messages(coder, tag="cur")) == 1

    planner.next_action(_state(2, frame=_frame((0, 255, 0), "f2")))
    outcome = planner.clear_history()

    assert outcome["status"] == "too_early"
    assert outcome["remaining_turns"] == 1
    assert summary_calls == []
    assert _count_images(HookHelpers.get_messages(coder, tag="cur")) == 2

    planner.next_action(_state(3, frame=_frame((0, 0, 255), "f3")))
    outcome = planner.clear_history()

    assert outcome["cleared"] is True
    assert len(summary_calls) == 1
    assert _count_images(HookHelpers.get_messages(coder, tag="cur")) == 0

    outcome = planner.clear_history()

    assert outcome["status"] == "too_early"
    assert outcome["remaining_turns"] == 3


def test_coder_planner_persists_across_goals_and_resets_explicitly():
    coder = FakeComputerCoder()
    replies = [
        '{"type": "click", "target": "one"}',
        '{"type": "click", "target": "two"}',
        '{"type": "click", "target": "three"}',
    ]

    def complete(_messages):
        return replies.pop(0)

    planner = ComputerCoderPlanner(coder, complete_fn=complete)
    planner.next_action(_state(1, goal="first goal", frame=_frame((1, 2, 3), "a")))
    planner.next_action(_state(1, goal="follow-up goal", frame=_frame((4, 5, 6), "b")))
    cur_messages = HookHelpers.get_messages(coder, tag="cur")
    assert len(cur_messages) == 4
    assert _count_images(cur_messages) == 2
    assert "first goal" in _message_text(cur_messages[0])
    assert "follow-up goal" in _message_text(cur_messages[2])

    planner.reset()
    assert HookHelpers.get_messages(coder, tag="cur") == []
    assert coder.reset_calls == 1


def test_coder_planner_runs_through_goal_loop():
    backend = FakeScreenBackend(width=30, height=30)
    coder = FakeComputerCoder()
    replies = ['{"type": "click", "target": "Save"}', '{"type": "done", "summary": "saved"}']

    def complete(_messages):
        return replies.pop(0)

    loop = GoalLoop(
        backend=backend,
        planner=ComputerCoderPlanner(coder, complete_fn=complete),
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
    )
    result = loop.run(GoalRequest(goal="save", success_criteria="saved", max_steps=4))

    assert result.status == "completed"
    assert len(result.steps) == 2
    assert result.steps[0].resolved_point == Point(5, 6)


def test_coder_planner_runs_explicit_clear_through_goal_loop():
    backend = FakeScreenBackend(width=30, height=30)
    coder = FakeComputerCoder()
    replies = [
        '{"type": "click", "target": "Save"}',
        '{"type": "clear"}',
        '{"type": "done", "summary": "saved"}',
    ]

    def complete(messages):
        if "Summarize the computer-use actions" in _message_text(messages[-1]):
            return "SUMMARY-STEP-1"

        return replies.pop(0)

    loop = GoalLoop(
        backend=backend,
        planner=ComputerCoderPlanner(
            coder,
            compaction_step_limit=2,
            complete_fn=complete,
        ),
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
    )
    result = loop.run(GoalRequest(goal="save", success_criteria="saved", max_steps=4))

    assert result.status == "completed"
    assert [step.action for step in result.steps] == ["click", "clear", "done"]
    assert result.steps[1].status == "ok"
    cur_messages = HookHelpers.get_messages(coder, tag="cur")
    assert any(
        "Prior progress summary:\nSUMMARY-STEP-1" in _message_text(message)
        for message in cur_messages
    )
    assert _count_images(cur_messages) == 1


def test_computer_coder_creation_uses_empty_context():
    parent = asyncio.run(_create_parent_coder())

    async def create_child():
        return await Coder.create(
            main_model=parent.main_model,
            edit_format="computer",
            from_coder=parent,
            fnames=[],
            read_only_fnames=[],
            read_only_stubs_fnames=[],
            rules_fnames=[],
            map_tokens=0,
            auto_memory=False,
            auto_lint=False,
            auto_test=False,
            use_git=False,
            repo=None,
            file_watcher=None,
            mcp_manager=None,
            cur_messages=[],
            done_messages=[],
            uuid=uuid.uuid4().hex,
            parent_uuid=parent.uuid,
            registered_tools={"included": set(), "excluded": set()},
            registered_servers={"included": set(), "excluded": set()},
            init_metadata={"agent_config": {}},
        )

    child = asyncio.run(create_child())
    assert type(child).__name__ == "ComputerCoder"
    assert child.edit_format == "computer"
    assert child.prompt_format == "computer"
    assert child.abs_fnames == set()
    assert child.abs_read_only_fnames == set()
    assert child.repo is None
    assert child.mcp_manager is None
    assert child.uuid != parent.uuid
    child.close_resources()
    ConversationService.destroy_instances(parent.uuid)


async def _create_parent_coder():
    io = MagicMock()
    args = MagicMock()
    args.agent_config = "{}"
    args.verbose = False
    args.tui = False
    args.auto_save = False
    args.file_diffs = True
    args.max_reflections = 3
    main_model = MagicMock()
    main_model.edit_format = "diff"
    main_model.agent_model = None
    main_model.weak_model = main_model
    main_model.editor_model = None
    main_model.get_repo_map_tokens.return_value = 1024
    main_model.info = {"supports_vision": True, "max_input_tokens": 128000}
    main_model.name = "test-model"
    main_model.reasoning_tag = "think"
    main_model.get_active_model.return_value = main_model
    main_model.use_repo_map = False
    main_model.system_prompt_prefix = None

    return await Coder.create(main_model=main_model, edit_format="ask", io=io, args=args)


def test_goal_manager_reuses_persistent_coder_planner_until_reset():
    coder = FakeComputerCoder()
    settings = ComputerUseSettings(
        enabled=True,
        planner_model=FakeModel(),
        planner_role="model",
        decisions_config=None,
        planner_model_name="vision-model",
    )
    manager = ComputerGoalManager(coder=None, settings=settings)
    manager._can_build_computer_coder = lambda: True
    manager._build_computer_coder = lambda: coder

    try:
        first = manager._get_planner()
        second = manager._get_planner()
        assert isinstance(first, ComputerCoderPlanner)
        assert first is second

        manager.reset_session()
        assert manager._computer_planner is None
        assert coder.reset_calls == 2
    finally:
        manager.close()


def test_build_step_content_downscales_frame_and_keeps_inspect_crop_native():
    import base64

    from cecli.helpers.computer_use.coder_planner import _build_step_content

    full_png = _frame((255, 255, 255), "full", width=2000, height=1000).png
    crop_png = _frame((255, 255, 255), "crop", width=480, height=480).png
    state = GoalState(
        goal="click",
        success_criteria="clicked",
        app=None,
        inputs=None,
        step=1,
        max_steps=5,
        frame=ScreenFrame(frame_id="full", png=full_png, width=2000, height=1000),
        inspect_frame=ScreenFrame(
            frame_id="crop",
            png=crop_png,
            width=480,
            height=480,
            origin_x=900,
            origin_y=500,
        ),
        cursor_xy=(960.0, 540.0),
    )

    content = _build_step_content(state)
    images = [item for item in content if item["type"] == "image_url"]

    assert len(images) == 2
    assert state.frame.png == full_png

    frame_url = images[0]["image_url"]["url"]
    assert frame_url.startswith("data:image/jpeg;base64,")
    frame_image = Image.open(io.BytesIO(base64.b64decode(frame_url.split(",", 1)[1])))
    assert frame_image.format == "JPEG"
    assert frame_image.size == (1280, 640)

    inspect_url = images[1]["image_url"]["url"]
    assert inspect_url.startswith("data:image/png;base64,")
    inspect_image = Image.open(io.BytesIO(base64.b64decode(inspect_url.split(",", 1)[1])))
    assert inspect_image.format == "PNG"
    assert inspect_image.size == (480, 480)
    assert inspect_image.getpixel((70, 40)) == (255, 255, 255)
    text_blob = "\n".join(item["text"] for item in content if item["type"] == "text")
    assert "Current cursor: [480, 540] (normalized 0..1000)" in text_blob
    assert "crosshair" not in text_blob.lower()


def test_coder_planner_exposes_non_streaming_reasoning():
    coder = FakeComputerCoder()
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(reasoning_content="need to wait"))]
    )

    def complete(_messages):
        return '{"type": "wait"}', response

    planner = ComputerCoderPlanner(coder, complete_fn=complete)
    try:
        action = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        assert action == {"type": "wait"}
        assert planner.last_reasoning == "need to wait"
    finally:
        planner.reset()

    assert planner.last_reasoning == ""
