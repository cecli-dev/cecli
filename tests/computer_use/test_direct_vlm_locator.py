"""Unit tests for DirectVlmLocator and grounding_mode config resolution."""

from __future__ import annotations

import asyncio
import io

from PIL import Image

from cecli.helpers.computer_use.config import parse_computer_use_config
from cecli.helpers.computer_use.grounding.direct_vlm import (
    DirectVlmLocator,
    parse_norm1000_xy,
)
from cecli.helpers.computer_use.types import ScreenFrame


def _make_frame(width: int = 1920, height: int = 1080) -> ScreenFrame:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (255, 255, 255)).save(buf, format="PNG")
    return ScreenFrame(
        frame_id="frame-1",
        png=buf.getvalue(),
        width=width,
        height=height,
    )


def test_parse_norm1000_xy_variants():
    assert parse_norm1000_xy('{"x": 500, "y": 250}', 1920, 1080) == (960.0, 270.0)
    assert parse_norm1000_xy('```json\n{"x": 219, "y": 370}\n```', 1920, 1080) == (
        420.48,
        399.6,
    )
    assert parse_norm1000_xy('{"x": [811], "y": [35]}', 1000, 1000) == (811.0, 35.0)
    bbox_pt = parse_norm1000_xy('{"x": [426, 511], "y": [703, 761]}', 1920, 1080)
    assert bbox_pt is not None
    assert (round(bbox_pt[0], 2), round(bbox_pt[1], 2)) == (899.52, 790.56)
    assert parse_norm1000_xy('{"x": 1200, "y": 500}', 1920, 1080) is None
    assert parse_norm1000_xy("no coords here", 1920, 1080) is None

    assert parse_norm1000_xy('{"box": [400, 200, 600, 300]}', 1920, 1080) == (960.0, 270.0)
    assert parse_norm1000_xy('{"bbox": [400, 200, 600, 300]}', 1920, 1080) == (960.0, 270.0)
    assert parse_norm1000_xy('{"x1": 400, "y1": 200, "x2": 600, "y2": 300}', 1920, 1080) == (
        960.0,
        270.0,
    )
    assert parse_norm1000_xy('{"box": [400, 200, 1200, 300]}', 1920, 1080) is None


def test_direct_vlm_locator_image_first_and_cache():
    calls = []

    def complete_fn(messages, frame, description):
        calls.append((messages, description))
        return {
            "choices": [{"message": {"content": '{"x": 500, "y": 537}'}}],
            "usage": {"prompt_tokens": 1045, "completion_tokens": 12},
        }

    locator = DirectVlmLocator(complete_fn=complete_fn, cache_max=128)
    frame = _make_frame()
    first = locator.locate(frame, "Open Comments")
    second = locator.locate(frame, "  open   comments ")

    assert first.x == 960.0
    assert round(first.y, 1) == 580.0
    assert first.mode_family == "direct_vlm_norm1000"
    assert first.input_tokens == 1045
    assert first.output_tokens == 12
    assert second == first
    assert len(calls) == 1
    assert locator.grounding_stats == {"hits": 1, "misses": 1, "size": 1}

    user_content = calls[0][0][1]["content"]
    assert user_content[0]["type"] == "text"
    assert user_content[1]["type"] == "image_url"


def test_direct_vlm_locator_raises_on_parse_error():
    import pytest

    locator = DirectVlmLocator(
        complete_fn=lambda messages, frame, desc: "not valid coords",
    )
    frame = _make_frame()

    with pytest.raises(ValueError, match="Could not parse norm1000 coordinates"):
        asyncio.run(locator.allocate(frame, "Submit"))


def test_direct_vlm_locator_retries_once_on_parse_error():
    calls = []

    def complete_fn(messages, frame, description):
        calls.append(messages)

        if len(calls) == 1:
            return {
                "choices": [{"message": {"content": "Hmm, let me think..."}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }

        return {
            "choices": [{"message": {"content": '{"x": 400, "y": 250}'}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 12},
        }

    locator = DirectVlmLocator(complete_fn=complete_fn)
    result = asyncio.run(locator.allocate(_make_frame(1000, 1000), "Submit"))

    assert len(calls) == 2
    assert result.x == 400.0
    assert result.y == 250.0
    assert result.guesses_executed == 2
    assert result.input_tokens == 220
    assert result.output_tokens == 22


def test_direct_vlm_locator_retries_gemini_minimal_thinking():
    efforts = []

    class FakeModel:
        name = "gemini/gemini-4-hydrogen"

        async def send_completion(self, messages, **kwargs):
            effort = kwargs["override_kwargs"].get("reasoning_effort")
            efforts.append(effort)

            if effort == "none":
                raise RuntimeError("Thinking level MINIMAL is not supported for this model.")

            return (
                "hash",
                {
                    "choices": [{"message": {"content": '{"x": 250, "y": 500}'}}],
                    "usage": {"prompt_tokens": 1200, "completion_tokens": 17},
                },
            )

    locator = DirectVlmLocator(model=FakeModel(), reasoning_effort="none")
    result = locator.locate(_make_frame(1000, 1000), "Submit")

    assert efforts == ["none", "low"]
    assert result.x == 250.0
    assert result.y == 500.0


def test_parse_computer_use_config_grounding_mode():
    assert parse_computer_use_config({"computer_use": True})["grounding_mode"] == "direct_vlm"
    assert (
        parse_computer_use_config(
            {"computer_use": {"enabled": True, "grounding_mode": "direct_vlm"}}
        )["grounding_mode"]
        == "direct_vlm"
    )
    assert (
        parse_computer_use_config({"computer_use": {"enabled": True, "locator-mode": "norm1000"}})[
            "grounding_mode"
        ]
        == "direct_vlm"
    )


def test_parse_computer_use_config_grounding_model():
    assert parse_computer_use_config({"computer_use": True})["grounding_model"] is None
    assert (
        parse_computer_use_config(
            {
                "computer_use": {
                    "enabled": True,
                    "grounding_mode": "direct_vlm",
                    "grounding_model": "vllm/qwen4-35b-a3b-nvfp4",
                }
            }
        )["grounding_model"]
        == "vllm/qwen4-35b-a3b-nvfp4"
    )
    assert (
        parse_computer_use_config(
            {
                "computer_use": {
                    "enabled": True,
                    "locator-model": "openai/gpt-6-luna",
                }
            }
        )["grounding_model"]
        == "openai/gpt-6-luna"
    )


def test_extract_closed_target_description():
    from cecli.utils import IncrementalJsonExtractor, extract_closed_target_description

    assert extract_closed_target_description('{"type":"click","target":"Sav') is None
    assert (
        extract_closed_target_description('{"type":"click","target":"Save button"') == "Save button"
    )
    assert extract_closed_target_description('{"type":"type_text","target":"box"') is None

    extractor = IncrementalJsonExtractor()
    extractor.feed('{"type":"click","target":"Open ')
    assert extractor.peek_closed_target() is None
    extractor.feed('Comments",')
    assert extractor.peek_closed_target() == "Open Comments"


def test_extract_closed_target_in_actions_array_only_checks_first():
    from cecli.utils import extract_closed_target_description

    assert (
        extract_closed_target_description(
            '{"actions":[{"type":"move","target":"Save button","then":"click"}'
        )
        == "Save button"
    )
    assert (
        extract_closed_target_description(
            '{"actions":[{"type":"focus_window","window":"Chrome"},{"type":"move","target":"Comments"'
        )
        is None
    )


def test_direct_vlm_locator_prefetch_reuses_inflight_result():
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def complete_fn(messages, frame, description):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=2.0)
        return {
            "choices": [{"message": {"content": '{"x": 500, "y": 500}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }

    locator = DirectVlmLocator(complete_fn=complete_fn)
    frame = _make_frame(1000, 1000)
    locator.prefetch(frame, "Center button")
    assert started.wait(timeout=2.0)
    release.set()
    result = locator.locate(frame, "Center button")

    assert result.x == 500.0
    assert result.y == 500.0
    assert calls == 1


def test_goal_loop_resolve_drag_descriptions_with_direct_vlm():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend

    def complete_fn(messages, frame, description):
        coords = '{"x": 100, "y": 200}' if "start" in description else '{"x": 800, "y": 600}'
        return {
            "choices": [{"message": {"content": coords}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        }

    locator = DirectVlmLocator(complete_fn=complete_fn)
    loop = GoalLoop(
        backend=FakeScreenBackend(width=1000, height=1000), planner=None, locator=locator
    )
    start_pt, end_pt = loop._resolve_drag_descriptions(
        _make_frame(1000, 1000), "drag start", "drag end"
    )

    assert (start_pt.x, start_pt.y) == (100.0, 200.0)
    assert (end_pt.x, end_pt.y) == (800.0, 600.0)


def test_goal_loop_inline_norm1000_skips_locator():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
    from cecli.helpers.computer_use.types import GoalRequest

    calls = 0

    def complete_fn(messages, frame, description):
        nonlocal calls
        calls += 1
        return {"choices": [{"message": {"content": '{"x": 1, "y": 1}'}}]}

    locator = DirectVlmLocator(complete_fn=complete_fn)
    backend = FakeScreenBackend(width=1000, height=500)
    loop = GoalLoop(backend=backend, planner=None, locator=locator)
    request = GoalRequest(goal="click", success_criteria="", max_steps=1)
    step, stop = loop._execute_move(
        1,
        "move",
        {"type": "move", "x": 500, "y": 250, "then": "click"},
        _make_frame(1000, 500),
        request,
        stop_check=lambda: None,
    )
    assert stop is None
    assert step.status == "ok"
    assert calls == 0
    assert backend.actions[-1]["point"]["x"] == 500.0
    assert backend.actions[-1]["point"]["y"] == 125.0


def test_goal_loop_inline_norm1000_with_target_refines_in_quarter_crop():
    from cecli.helpers.computer_use.goal_loop import GoalLoop
    from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
    from cecli.helpers.computer_use.types import GoalRequest

    seen = []

    def complete_fn(messages, frame, description):
        seen.append((frame.width, frame.height, description))
        return {"choices": [{"message": {"content": '{"x": 500, "y": 500}'}}]}

    locator = DirectVlmLocator(complete_fn=complete_fn)
    backend = FakeScreenBackend(width=1000, height=500)
    loop = GoalLoop(backend=backend, planner=None, locator=locator)
    request = GoalRequest(goal="click", success_criteria="", max_steps=1)
    step, stop = loop._execute_move(
        1,
        "move",
        {"type": "move", "x": 250, "y": 500, "target": "small icon", "then": "click"},
        _make_frame(1000, 500),
        request,
        stop_check=lambda: None,
    )
    assert stop is None
    assert step.status == "ok"
    assert seen == [(500, 250, "small icon")]
    # Coarse (250, 250) -> crop left=0, top=125, size=500x250 -> center (250, 125) -> full (250, 250)
    assert backend.actions[-1]["point"]["x"] == 250.0
    assert backend.actions[-1]["point"]["y"] == 250.0

    # Placeholder "target" alongside inline x/y must skip quarter-crop DVLM.
    step2, stop2 = loop._execute_move(
        2,
        "move",
        {"type": "move", "x": 250, "y": 500, "target": "target", "then": "click"},
        _make_frame(1000, 500),
        request,
        stop_check=lambda: None,
    )
    assert stop2 is None
    assert step2.status == "ok"
    assert len(seen) == 1
