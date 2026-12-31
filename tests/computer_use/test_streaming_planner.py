"""Tests for streaming simple send, incremental JSON extraction, and A/B planner queues."""

from __future__ import annotations

import asyncio
import io
import uuid
from types import SimpleNamespace

from PIL import Image

from cecli.coders.computer_coder import ComputerCoder
from cecli.helpers.computer_use import (  # LalcLocator removed
    ComputerCoderPlanner,
    FakeScreenBackend,
    GoalLoop,
    GoalRequest,
    GoalState,
    Point,
    ScreenFrame,
)
from cecli.helpers.computer_use.planner import _normalize_action_object
from cecli.helpers.conversation.service import ConversationService
from cecli.helpers.conversation.tags import MessageTag
from cecli.hooks.helpers import HookHelpers
from cecli.models import Model
from cecli.prompts.utils.registry import PromptRegistry
from cecli.utils import IncrementalJsonExtractor
from tests.computer_use._fake_locator import FakeLocator as LalcLocator


class _FakeCoder:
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


def _frame(color=(10, 20, 30), frame_id="f1", width=16, height=16):
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return ScreenFrame(frame_id=frame_id, png=buf.getvalue(), width=width, height=height)


def _state(step, frame=None):
    return GoalState(
        goal="open notepad",
        success_criteria="notepad is open",
        app=None,
        inputs=None,
        step=step,
        max_steps=6,
        frame=frame or _frame(frame_id=f"f{step}"),
    )


def test_computer_coder_has_no_formal_tools_and_prompts_use_streaming_json():
    coder = object.__new__(ComputerCoder)
    assert coder.get_tool_list() == []

    computer_prompts = PromptRegistry.get_prompt("computer")
    computer_prompt = computer_prompts["main_system"]
    assert "computer_actions" not in computer_prompt
    assert "JSON" in computer_prompt
    assert "thoughts" in computer_prompt.lower()
    assert "retry_nudge" in computer_prompts
    assert "compact_history" in computer_prompts


def test_incremental_json_extractor_handles_chunks_thoughts_braces_and_batches():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    text = (
        "Looking at {ignored}. "
        '{"meta": "skip me"} '
        'Next I press enter {"type":"key","keys":"{ENTER}"} '
        'then {"actions":[{"type":"click","target":"OK"},{"type":"wait","duration_ms":50}]}'
    )
    emitted = []

    for ch in text:
        emitted.extend(extractor.feed(ch))

    assert emitted == [
        {"type": "key", "keys": "{ENTER}"},
        {
            "type": "batch",
            "actions": [
                {"type": "click", "target": "OK"},
                {"type": "wait", "duration_ms": 50},
            ],
        },
    ]
    assert extractor.raw_text == text


def test_simple_send_stream_with_retries_yields_deltas():
    model = object.__new__(Model)
    model.retries = "max_retries=1,retry_timeout=1,retry_backoff_factor=2"
    model.verbose = False
    model.name = "fake-stream"
    model.reasoning_tag = "think"
    recorded = {}

    async def fake_send_completion(**kwargs):
        recorded.update(kwargs)

        async def _gen():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content='{"type":"wait",'))]
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content='"duration_ms":1}'))]
            )

        return "hash", _gen()

    model.send_completion = fake_send_completion

    async def collect():
        return [
            item
            async for item in model.simple_send_stream_with_retries(
                messages=[{"role": "user", "content": "hi"}]
            )
        ]

    chunks = asyncio.run(collect())
    assert recorded["stream"] is True
    assert "".join(text for text, _raw in chunks) == '{"type":"wait","duration_ms":1}'


def test_ab_queue_dispatches_from_slot_a_without_starting_b_when_fast():
    coder = _FakeCoder()
    call_count = 0

    async def stream_fn(_messages):
        nonlocal call_count
        call_count += 1
        yield 'Thinking... {"type":"click","target":"File"}'
        await asyncio.sleep(0.01)
        yield ' next {"type":"key","keys":"^s"}'
        await asyncio.sleep(0.01)

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.25)

    try:
        a1 = planner.next_action(_state(1))
        a2 = planner.next_action(_state(2))
        assert a1 == {"type": "click", "target": "File"}
        assert a2 == {"type": "key", "keys": "^s"}
        assert call_count == 1
        assert planner.stream_stats["a_started"] == 1
        assert planner.stream_stats["b_started"] == 0
        assert planner.stream_stats["a_hits"] == 1
    finally:
        planner.reset()


def test_ab_queue_starts_b_after_timeout_and_cancels_b_when_a_emits_first():
    coder = _FakeCoder()
    b_cancelled = {"flag": False}
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"First"}'
            await asyncio.sleep(0.12)
            yield '{"type":"click","target":"FromA"}'
            await asyncio.sleep(0.5)
        else:
            try:
                await asyncio.sleep(0.5)
                yield '{"type":"click","target":"FromB"}'
            except asyncio.CancelledError:
                b_cancelled["flag"] = True
                raise

    planner = ComputerCoderPlanner(
        coder, stream_fn=stream_fn, next_action_timeout_s=0.05, enable_slot_b_race=True
    )

    try:
        a1 = planner.next_action(_state(1))
        a2 = planner.next_action(_state(2))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "click", "target": "FromA"}
        assert b_cancelled["flag"] is True
        assert planner.stream_stats["b_started"] == 1
        assert planner.stream_stats["b_cancelled"] == 1
        assert planner.stream_stats["a_hits"] == 1
    finally:
        planner.reset()


def test_ab_queue_promotes_b_to_a_when_b_emits_first():
    coder = _FakeCoder()
    a_cancelled = {"flag": False}
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            try:
                yield '{"type":"click","target":"Initial"}'
                await asyncio.sleep(1.0)
                yield '{"type":"click","target":"SlowA"}'
            except asyncio.CancelledError:
                a_cancelled["flag"] = True
                raise
        else:
            await asyncio.sleep(0.02)
            yield '{"type":"click","target":"FastB"}'
            await asyncio.sleep(0.02)
            yield '{"type":"done","summary":"finished via B"}'

    planner = ComputerCoderPlanner(
        coder, stream_fn=stream_fn, next_action_timeout_s=0.05, enable_slot_b_race=True
    )

    try:
        a1 = planner.next_action(_state(1))
        a2 = planner.next_action(_state(2))
        a3 = planner.next_action(_state(3))
        assert a1 == {"type": "click", "target": "Initial"}
        assert a2 == {"type": "click", "target": "FastB"}
        assert a3 == {"type": "done", "summary": "finished via B"}
        assert a_cancelled["flag"] is True
        assert planner.stream_stats["b_promoted"] == 1
        assert planner.stream_stats["a_hits"] == 1
    finally:
        planner.reset()


def test_ab_queue_promotes_b_when_a_ends_while_racing():
    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"OnlyA"}'
            await asyncio.sleep(0.08)
        else:
            await asyncio.sleep(0.14)
            yield '{"type":"done","summary":"after A ended"}'

    planner = ComputerCoderPlanner(
        coder, stream_fn=stream_fn, next_action_timeout_s=0.04, enable_slot_b_race=True
    )

    try:
        a1 = planner.next_action(_state(1))
        a2 = planner.next_action(_state(2))
        assert a1 == {"type": "click", "target": "OnlyA"}
        assert a2 == {"type": "done", "summary": "after A ended"}
        assert planner.stream_stats["b_promoted"] == 1
    finally:
        planner.reset()


def test_streaming_planner_runs_through_goal_loop():
    backend = FakeScreenBackend(width=30, height=30)
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield 'I will click Save. {"type":"click","target":"Save"} '
        yield 'Done! {"type":"done","summary":"saved"}'

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.25)
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda frame, description: Point(5, 6)),
    )
    result = loop.run(GoalRequest(goal="save", success_criteria="saved", max_steps=4))
    assert result.status == "completed"
    assert len(result.steps) == 2
    assert result.steps[0].resolved_point == Point(5, 6)
    planner.close_streams()


def test_incremental_json_extractor_tracks_committed_text_boundary():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    extractor.feed('Thought 1. {"type":"click","target":"OK"} trailing incomplete prose...')
    assert extractor.committed_text == 'Thought 1. {"type":"click","target":"OK"}'


def test_dispatch_timer_starts_b_immediately_after_elapsed_timeout():
    import time

    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"One"}'
            await asyncio.sleep(1.0)
        else:
            yield '{"type":"done","summary":"fast B"}'

    planner = ComputerCoderPlanner(
        coder, stream_fn=stream_fn, next_action_timeout_s=0.04, enable_slot_b_race=True
    )

    try:
        a1 = planner.next_action(_state(1))
        assert a1 == {"type": "click", "target": "One"}
        time.sleep(0.06)
        started = time.monotonic()
        a2 = planner.next_action(_state(2))
        elapsed = time.monotonic() - started
        assert a2 == {"type": "done", "summary": "fast B"}
        assert elapsed < 0.04
        assert planner.stream_stats["b_started"] == 1
        assert planner.stream_stats["b_promoted"] == 1
    finally:
        planner.reset()


def test_major_screen_change_cancels_stale_a_without_starting_b():
    coder = _FakeCoder()
    a_cancelled = {"flag": False}
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            try:
                yield '{"type":"click","target":"OpenDialog"}'
                await asyncio.sleep(1.0)
                yield '{"type":"click","target":"StaleAction"}'
            except asyncio.CancelledError:
                a_cancelled["flag"] = True
                raise
        else:
            yield '{"type":"done","summary":"fresh frame handled"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        next_action_timeout_s=0.25,
        screen_change_threshold=18.0,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "OpenDialog"}
        assert a2 == {"type": "done", "summary": "fresh frame handled"}
        assert a_cancelled["flag"] is True
        assert planner.stream_stats["a_stale_cancelled"] == 1
        assert planner.stream_stats["b_started"] == 0
    finally:
        planner.reset()


def test_thought_burst_triggers_b_with_frozen_committed_prefix():
    import time

    coder = _FakeCoder()
    b_messages_seen = []
    call_index = 0

    async def stream_fn(messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield 'Start. {"type":"click","target":"First"}'
            yield " " + ("rambling " * 20)
            await asyncio.sleep(1.0)
        else:
            b_messages_seen.append(list(messages))
            yield '{"type":"done","summary":"via B after burst"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        next_action_timeout_s=5.0,
        max_thought_chars_before_b=40,
        enable_slot_b_race=True,
    )

    try:
        a1 = planner.next_action(_state(1))
        assert a1 == {"type": "click", "target": "First"}
        time.sleep(0.03)
        a2 = planner.next_action(_state(2))
        assert a2 == {"type": "done", "summary": "via B after burst"}
        assert planner.stream_stats["a_thought_bursts"] == 1
        assert planner.stream_stats["b_started"] == 1
        assistant_msg = [m for m in b_messages_seen[0] if m.get("role") == "assistant"][-1]
        assert assistant_msg["content"] == 'Start. {"type":"click","target":"First"}'
    finally:
        planner.reset()


def test_streaming_clear_is_explicit_and_enforces_minimum_turns():
    coder = _FakeCoder()
    summary_calls = []

    def summarize(messages):
        summary_calls.append(messages)
        return "BG-SUMMARY-1"

    async def stream_fn(_messages):
        yield '{"type":"click","target":"Next"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        summarize_fn=summarize,
        compaction_step_limit=2,
        screen_change_threshold=18.0,
        next_action_timeout_s=0.05,
    )

    def image_count():
        return sum(
            1
            for m in HookHelpers.get_messages(coder, tag="cur")
            if isinstance(m.get("content"), list)
            for part in m["content"]
            if part.get("type") == "image_url"
        )

    try:
        planner.next_action(_state(1, frame=_frame((10, 10, 10), "f1")))
        outcome = planner.clear_history()

        assert outcome["status"] == "too_early"
        assert outcome["remaining_turns"] == 1
        assert summary_calls == []
        assert image_count() == 1

        planner.next_action(_state(2, frame=_frame((10, 10, 10), "f2")))
        planner.next_action(_state(3, frame=_frame((250, 250, 250), "f3")))

        assert summary_calls == []
        assert planner.stream_stats["bg_compactions_started"] == 0
        assert planner._compaction_count == 0
        assert image_count() == 3

        outcome = planner.clear_history()

        assert outcome["cleared"] is True
        assert outcome["status"] == "cleared"
        assert len(summary_calls) == 1
        assert planner._compaction_count == 1
        assert image_count() == 0

        planner.next_action(_state(4, frame=_frame((250, 250, 250), "f4")))
        cur_messages = HookHelpers.get_messages(coder, tag="cur")
        texts = [
            str(part.get("text", ""))
            for m in cur_messages
            if isinstance(m.get("content"), list)
            for part in m["content"]
            if part.get("type") == "text"
        ]
        assert any("Prior progress summary:\nBG-SUMMARY-1" in text for text in texts)
        assert image_count() == 1
    finally:
        planner.reset()


def test_streaming_retry_injects_inline_json_nudge_with_previous_reply():
    coder = _FakeCoder()
    seen_messages = []
    call_index = 0

    async def stream_fn(messages):
        nonlocal call_index
        call_index += 1
        seen_messages.append(list(messages))

        if call_index == 1:
            yield "I think we should click save now, but forgot JSON."
        else:
            yield '{"type":"done","summary":"retried cleanly"}'

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, max_attempts=2)

    try:
        result = planner.next_action(_state(1))
        assert result == {"type": "done", "summary": "retried cleanly"}
        assert call_index == 2
        retry_msgs = seen_messages[1]
        assert retry_msgs[-2]["role"] == "assistant"
        assert "forgot JSON" in retry_msgs[-2]["content"]
        nudge_text = retry_msgs[-1]["content"][0]["text"]
        assert "format JSON inline" in nudge_text
        assert '{"move":"Save button","xy":[500,500],"then":"click"}' in nudge_text
    finally:
        planner.reset()


def test_chunked_screenshot_trimming_keeps_prefix_until_threshold():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"type":"click","target":"Next"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        compaction_step_limit=999,
        max_cached_images=4,
        keep_cached_images=2,
        next_action_timeout_s=0.05,
    )

    def _image_count():
        return sum(
            1
            for m in HookHelpers.get_messages(coder, tag="cur")
            if isinstance(m.get("content"), list)
            for part in m["content"]
            if part.get("type") == "image_url"
            and (part.get("image_url") or {}).get("detail") != "low"
        )

    try:
        # Steps 1..4 accumulate images without mutating history (cache stays warm).
        for i in range(1, 5):
            planner.next_action(_state(i, frame=_frame((10, 10, 10), f"f{i}")))
            assert planner.stream_stats["image_trims"] == 0

        assert _image_count() == 4

        # Step 5 triggers one chunked trim: drops oldest 2, keeps last 2, then appends step 5 -> 3 images total.
        planner.next_action(_state(5, frame=_frame((10, 10, 10), "f5")))
        assert planner.stream_stats["image_trims"] == 1
        assert _image_count() == 3

        # Step 6 appends without trimming (3 < 4).
        planner.next_action(_state(6, frame=_frame((10, 10, 10), "f6")))
        assert planner.stream_stats["image_trims"] == 1
        assert _image_count() == 4
    finally:
        planner.reset()


def test_trim_old_screenshots_preserves_last_fullres_per_background_window():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"type":"click","target":"Next"}'

    planner = ComputerCoderPlanner(
        coder=coder,
        stream_fn=stream_fn,
        compaction_step_limit=999,
        max_cached_images=4,
        keep_cached_images=2,
        next_action_timeout_s=0.05,
    )

    def _fullres_windows():
        kept = []

        for m in HookHelpers.get_messages(coder, tag="cur"):
            content = m.get("content")

            if not isinstance(content, list):
                continue

            has_full = any(
                part.get("type") == "image_url"
                and (part.get("image_url") or {}).get("detail") != "low"
                for part in content
            )

            if not has_full:
                continue

            win = ""

            for part in content:
                if part.get("type") == "text":
                    for line in str(part.get("text") or "").splitlines():
                        if line.startswith("Active window:"):
                            win = line.split(":", 1)[1].strip()

            kept.append(win)

        return kept

    try:
        steps = [
            (1, "Untitled - Notepad"),
            (2, "Untitled - Notepad"),
            (3, "Reddit - Google Chrome"),
            (4, "Reddit - Google Chrome"),
            (5, "Reddit - Google Chrome"),
        ]

        from dataclasses import replace

        for idx, win in steps:
            state = replace(_state(idx, frame=_frame((10, 10, 10), f"f{idx}")), active_window=win)
            planner.next_action(state)

        assert planner.stream_stats["image_trims"] == 1
        assert _fullres_windows() == [
            "Untitled - Notepad",
            "Reddit - Google Chrome",
            "Reddit - Google Chrome",
            "Reddit - Google Chrome",
        ]
    finally:
        planner.reset()


def test_trim_old_screenshots_waits_for_full_chunk_after_window_anchors():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"type":"click","target":"Next"}'

    planner = ComputerCoderPlanner(
        coder=coder,
        stream_fn=stream_fn,
        compaction_step_limit=999,
        max_cached_images=4,
        keep_cached_images=2,
        next_action_timeout_s=0.05,
    )

    try:
        from dataclasses import replace

        steps = [
            (1, "WinA"),
            (2, "WinB"),
            (3, "WinC"),
            (4, "WinD"),
            (5, "WinD"),
            (6, "WinD"),
            (7, "WinD"),
        ]

        for idx, win in steps:
            state = replace(_state(idx, frame=_frame((10, 10, 10), f"f{idx}")), active_window=win)
            planner.next_action(state)

        # Should not re-trim on every step once WinA/WinB/WinC anchors remain pinned.
        assert planner.stream_stats["image_trims"] == 1
    finally:
        planner.reset()


def test_compact_prefix_interleaves_segments_with_open_app_images():
    from cecli.helpers.computer_use.planner.coder import (
        _COMPACT_SEGMENT_SEP,
        _compact_prefix_preserving_app_images,
    )

    def _img_msg(step: int, window: str) -> dict:
        return {
            "role": "user",
            "content": [
                {"type": "text", "text": f"Step: {step}/30\nActive window: {window}"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,img{step}"}},
            ],
        }

    messages = [
        _img_msg(1, "New Tab - Google Chrome"),
        _img_msg(2, "Reddit - Google Chrome"),
        _img_msg(3, "Untitled - Notepad"),
    ]
    summary = f"opened chrome{_COMPACT_SEGMENT_SEP}switched to notepad{_COMPACT_SEGMENT_SEP}ready to paste"
    out = _compact_prefix_preserving_app_images(
        messages,
        {"google chrome", "notepad"},
        summary_text=summary,
    )

    assert len(out) == 5
    assert "opened chrome" in out[0]["content"][0]["text"]
    assert out[1]["content"][0]["text"] == "[Preserved window snapshot]"
    assert "img2" in out[1]["content"][2]["image_url"]["url"]
    assert "switched to notepad" in out[2]["content"][0]["text"]
    assert out[3]["content"][0]["text"] == "[Preserved window snapshot]"
    assert "img3" in out[3]["content"][2]["image_url"]["url"]
    assert "ready to paste" in out[4]["content"][0]["text"]


def test_streaming_preserves_reasoning_content_without_dispatching_it():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield (
            "",
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            reasoning_content='Let me think: {"type":"click","target":"WRONG"} ',
                            content=None,
                        )
                    )
                ]
            ),
        )
        yield (
            "",
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            reasoning="then click OK.",
                            content=None,
                        )
                    )
                ]
            ),
        )
        yield (
            '{"type":"click","target":"OK"}',
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content='{"type":"click","target":"OK"}',
                        )
                    )
                ]
            ),
        )

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.05)

    try:
        action = planner.next_action(_state(1))
        assert action == {"type": "click", "target": "OK"}
        assert (
            planner.last_reasoning
            == 'Let me think: {"type":"click","target":"WRONG"} then click OK.'
        )
        planner.finish_stream()
        assistant_messages = [
            m for m in HookHelpers.get_messages(coder, tag="cur") if m.get("role") == "assistant"
        ]
        assert len(assistant_messages) == 1
        assert assistant_messages[0]["content"] == '{"type":"click","target":"OK"}'
        assert (
            assistant_messages[0]["reasoning_content"]
            == 'Let me think: {"type":"click","target":"WRONG"} then click OK.'
        )
    finally:
        planner.reset()


def test_stream_response_accumulator_merges_reasoning_and_provider_fields():
    from cecli.helpers.streaming import StreamResponseAccumulator

    acc = StreamResponseAccumulator()
    acc.feed(
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning_content="step 1 ",
                        content=None,
                        provider_specific_fields={
                            "reasoning_items": [{"id": "r1"}],
                            "signatures": {"c1": "sig1"},
                        },
                    ),
                    finish_reason=None,
                )
            ]
        )
    )
    acc.feed(
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        reasoning="step 2",
                        content='{"type":"done","summary":"ok"}',
                        provider_specific_fields={
                            "reasoning_items": [{"id": "r2"}],
                            "signatures": {"c2": "sig2"},
                        },
                    ),
                    finish_reason="stop",
                )
            ]
        )
    )

    msg = acc.build_message()
    assert acc.finish_reason == "stop"
    assert msg == {
        "role": "assistant",
        "content": '{"type":"done","summary":"ok"}',
        "reasoning_content": "step 1 step 2",
        "provider_specific_fields": {
            "reasoning_items": [{"id": "r1"}, {"id": "r2"}],
            "signatures": {"c1": "sig1", "c2": "sig2"},
        },
    }


def test_simple_send_stream_with_retries_invokes_on_chunk_callback():
    model = object.__new__(Model)
    model.retries = "max_retries=1,retry_timeout=1,retry_backoff_factor=2"
    model.verbose = False
    model.name = "fake-stream"
    model.reasoning_tag = "think"
    seen = []

    async def fake_send_completion(**_kwargs):
        async def _gen():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(reasoning_content="thinking...", content=None)
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content='{"type":"wait"}'))]
            )

        return "hash", _gen()

    model.send_completion = fake_send_completion

    async def collect():
        return [
            item
            async for item in model.simple_send_stream_with_retries(
                messages=[{"role": "user", "content": "hi"}],
                on_chunk=lambda content, reasoning, _chunk: seen.append((content, reasoning)),
            )
        ]

    asyncio.run(collect())
    assert seen == [("", "thinking..."), ('{"type":"wait"}', "")]


def test_stale_check_fn_salvages_valid_queued_action_on_screen_change():
    coder = _FakeCoder()
    checks = []
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        yield '{"type":"click","target":"First"}'
        yield '{"type":"click","target":"Salvaged"}'
        await asyncio.sleep(0.05)

    def stale_check(_frame_png, action):
        checks.append(action)
        return action.get("target") == "Salvaged"

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        screen_change_threshold=18.0,
        stale_check_fn=stale_check,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "click", "target": "Salvaged"}
        assert call_index == 1
        assert checks == [{"type": "click", "target": "Salvaged"}]
        assert planner.stream_stats["a_salvaged"] == 1
        assert planner.stream_stats["a_stale_cancelled"] == 0
    finally:
        planner.reset()


def test_stale_check_fn_cancels_slot_a_when_action_is_stale():
    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1

        if call_index == 1:
            yield '{"type":"click","target":"First"}'
            yield '{"type":"click","target":"OldAction"}'
            await asyncio.sleep(0.5)
        else:
            yield '{"type":"done","summary":"fresh"}'

    async def stale_check(_frame_png, _action):
        return False

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        screen_change_threshold=18.0,
        stale_check_fn=stale_check,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "done", "summary": "fresh"}
        assert call_index == 2
        assert planner.stream_stats["a_salvaged"] == 0
        assert planner.stream_stats["a_stale_cancelled"] == 1
    finally:
        planner.reset()


def test_stale_frame_races_inflight_a_and_b_salvages_a_when_accepted():
    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"First"}'
            await asyncio.sleep(0.03)
            yield '{"type":"click","target":"FromInflightA"}'
            await asyncio.sleep(0.5)
        else:
            await asyncio.sleep(0.5)
            yield '{"type":"done","summary":"from B"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        screen_change_threshold=0.1,
        stale_check_fn=lambda _png, _action: True,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "click", "target": "FromInflightA"}
        assert planner.stream_stats["b_started"] == 1
        assert planner.stream_stats["b_cancelled"] == 1
        assert planner.stream_stats["a_salvaged"] == 1
        assert planner.stream_stats["a_stale_cancelled"] == 0
    finally:
        planner.reset()


def test_stale_frame_races_inflight_a_and_b_promotes_b_when_a_rejected():
    coder = _FakeCoder()
    call_index = 0
    check_calls = []

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"First"}'
            await asyncio.sleep(0.02)
            yield '{"type":"click","target":"StaleA"}'
            await asyncio.sleep(0.5)
        else:
            await asyncio.sleep(0.08)
            yield '{"type":"done","summary":"fresh B"}'

    def stale_check(_png, action):
        check_calls.append(action)
        return False

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        screen_change_threshold=0.1,
        stale_check_fn=stale_check,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "done", "summary": "fresh B"}
        assert check_calls == [{"type": "click", "target": "StaleA"}]
        assert planner.stream_stats["b_started"] == 1
        assert planner.stream_stats["b_promoted"] == 1
        assert planner.stream_stats["a_stale_cancelled"] == 1
        assert planner.stream_stats["a_salvaged"] == 0
    finally:
        planner.reset()


def test_stale_frame_races_inflight_a_and_b_promotes_b_when_b_emits_first():
    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1
        mine = call_index

        if mine == 1:
            yield '{"type":"click","target":"First"}'
            await asyncio.sleep(0.5)
            yield '{"type":"click","target":"SlowA"}'
        else:
            await asyncio.sleep(0.02)
            yield '{"type":"done","summary":"fast B"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        screen_change_threshold=0.1,
        stale_check_fn=lambda _png, _action: True,
    )

    try:
        a1 = planner.next_action(_state(1, frame=_frame((0, 0, 0), "f1")))
        a2 = planner.next_action(_state(2, frame=_frame((255, 255, 255), "f2")))
        assert a1 == {"type": "click", "target": "First"}
        assert a2 == {"type": "done", "summary": "fast B"}
        assert planner.stream_stats["b_started"] == 1
        assert planner.stream_stats["b_promoted"] == 1
        assert planner.stream_stats["a_stale_cancelled"] == 1
    finally:
        planner.reset()


def test_open_stream_includes_actions_tool_schema(monkeypatch):
    from cecli.helpers.computer_use.planner.streaming import ACTIONS_TOOL_SCHEMA
    from cecli.hooks.helpers import HookHelpers

    captured = []

    def fake_call_stream(_coder, **kwargs):
        captured.append(kwargs)
        return iter(())

    monkeypatch.setattr(HookHelpers, "call_stream", fake_call_stream)
    coder = _FakeCoder()
    coder.main_model = object()

    planner_on = ComputerCoderPlanner(coder, use_actions_tool=True)
    planner_on._open_stream([{"role": "user", "content": "hi"}])
    assert captured[-1]["tools"] == [ACTIONS_TOOL_SCHEMA]
    assert captured[-1]["tool_choice"] == "auto"

    planner_off = ComputerCoderPlanner(coder, use_actions_tool=False)
    planner_off._open_stream([{"role": "user", "content": "hi"}])
    assert "tools" not in captured[-1]
    assert "tool_choice" not in captured[-1]


def test_stream_dispatches_actions_from_tool_call_argument_deltas():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield (
            "",
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "actions",
                                        "arguments": '{"actions":[{"type":"click"',
                                    }
                                }
                            ]
                        }
                    }
                ]
            },
        )
        yield (
            "",
            {
                "choices": [
                    {"delta": {"tool_calls": [{"function": {"arguments": ',"target":"Save"}]}'}}]}}
                ]
            },
        )

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn)

    try:
        action = planner.next_action(_state(1))
        assert action == {"type": "click", "target": "Save"}
    finally:
        planner.reset()


def test_prefetch_next_action_starts_prospective_slot_and_hits_without_replanning():
    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1

        if call_index == 1:
            yield '{"type":"click","target":"First"}'
        else:
            yield '{"type":"click","target":"Prefetched"}'
            await asyncio.sleep(0.05)

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, screen_change_threshold=0.0)

    try:
        s1 = _state(1, frame=_frame((10, 10, 10), "f1"))
        a1 = planner.next_action(s1)
        assert a1 == {"type": "click", "target": "First"}
        # Wait for the single-action Slot A stream to finish so it is idle.
        import time

        time.sleep(0.03)
        started = planner.prefetch_next_action(s1, action=a1)
        assert started is True
        assert planner.stream_stats["a_prefetched"] == 1
        time.sleep(0.02)
        a2 = planner.next_action(_state(2, frame=_frame((10, 10, 10), "f2")))
        assert a2 == {"type": "click", "target": "Prefetched"}
        assert call_index == 2
        assert planner.stream_stats["a_hits"] >= 1
    finally:
        planner.reset()


def test_open_stream_sets_reasoning_effort_only_for_prospective_calls(monkeypatch):
    coder = _FakeCoder()
    seen_kwargs = []

    def fake_call_stream(_coder, **kwargs):
        seen_kwargs.append(dict(kwargs))
        return iter([])

    monkeypatch.setattr(
        "cecli.helpers.computer_use.coder_planner.HookHelpers.call_stream",
        fake_call_stream,
    )
    planner = ComputerCoderPlanner(coder, prospective_reasoning_effort="none")
    planner._open_stream([{"role": "user", "content": "hi"}], prospective=False)
    planner._open_stream([{"role": "user", "content": "hi"}], prospective=True)
    assert "reasoning_effort" not in seen_kwargs[0]
    assert seen_kwargs[1]["reasoning_effort"] == "none"


def test_open_stream_delegates_reasoning_kwargs_to_model(monkeypatch):
    coder = _FakeCoder()
    coder.main_model.build_reasoning_kwargs = lambda effort: {
        "extra_body": {"reasoning": {"effort": effort}}
    }
    seen_kwargs = []

    def fake_call_stream(_coder, **kwargs):
        seen_kwargs.append(dict(kwargs))
        return iter([])

    monkeypatch.setattr(
        "cecli.helpers.computer_use.coder_planner.HookHelpers.call_stream",
        fake_call_stream,
    )
    planner = ComputerCoderPlanner(coder, reasoning_effort="none")
    planner._open_stream([{"role": "user", "content": "hi"}], prospective=False)
    assert seen_kwargs[0]["extra_body"] == {"reasoning": {"effort": "none"}}
    assert "reasoning_effort" not in seen_kwargs[0]


def test_prefetch_next_action_caps_consecutive_prospective_hits():
    import time

    coder = _FakeCoder()
    call_index = 0

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1

        if call_index == 1:
            yield '{"type":"click","target":"First"}'
        elif call_index == 2:
            yield '{"type":"click","target":"Prefetched1"}'
        else:
            yield '{"type":"click","target":"Fresh"}'

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, screen_change_threshold=0.0)

    try:
        s1 = _state(1, frame=_frame((10, 10, 10), "f1"))
        planner.next_action(s1)
        time.sleep(0.03)
        assert planner.prefetch_next_action(s1) is True
        time.sleep(0.03)
        a2 = planner.next_action(_state(2, frame=_frame((10, 10, 10), "f2")))
        assert a2 == {"type": "click", "target": "Prefetched1"}
        # Up to 4 consecutive prefetches are allowed; the 5th is blocked so the model sees a fresh frame.
        for step_num in range(2, 5):
            assert (
                planner.prefetch_next_action(
                    _state(step_num, frame=_frame((10, 10, 10), f"f{step_num}"))
                )
                is True
            )
            time.sleep(0.02)
            planner.next_action(
                _state(step_num + 1, frame=_frame((10, 10, 10), f"f{step_num + 1}"))
            )

        assert planner.prefetch_next_action(_state(5, frame=_frame((10, 10, 10), "f5"))) is False
        a_fresh = planner.next_action(_state(6, frame=_frame((10, 10, 10), "f6")))
        assert a_fresh == {"type": "click", "target": "Fresh"}
        # After a normal fresh call, prefetch is allowed again.
        time.sleep(0.03)
        assert planner.prefetch_next_action(_state(6, frame=_frame((10, 10, 10), "f6"))) is True
    finally:
        planner.reset()


def test_screen_windows_and_activate_delegate_to_client():
    from cecli.helpers.app_harness.models import ActionResult, Window
    from cecli.helpers.app_harness.screen import Screen

    activated = []
    recorded = []
    fake_windows = [
        Window(
            handle="h1", title="Untitled - Notepad", process_name="notepad.exe", foreground=False
        ),
        Window(handle="h2", title="Google Chrome", process_name="chrome.exe", foreground=True),
    ]

    class _FakeClient:
        def windows(self):
            return list(fake_windows)

        def activate(self, window):
            activated.append(window)
            return ActionResult(action="activate", delivered=True, verified=True)

    screen = Screen(_FakeClient(), record=recorded.append)
    assert screen.windows() == fake_windows
    result = screen.activate("h1")
    assert result.delivered is True
    assert activated == ["h1"]
    assert recorded == [result]


def test_build_step_content_includes_visible_and_active_windows():
    from cecli.helpers.computer_use.coder_planner import _build_step_content

    state = GoalState(
        goal="paste comment",
        success_criteria="comment pasted",
        app=None,
        inputs=None,
        step=2,
        max_steps=10,
        frame=_frame(),
        windows=["Google Chrome", "Untitled - Notepad"],
        active_window="Google Chrome",
    )
    content = _build_step_content(state, include_header=False)
    text = content[0]["text"]
    assert "Active window: Google Chrome" in text
    assert "Visible windows: Google Chrome, Untitled - Notepad" in text


def test_goal_loop_focus_window_resolves_title_and_activates():
    from cecli.helpers.app_harness.models import ActionResult, Window

    class _WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=20, height=20)
            self.activated = []

        def windows(self):
            return [
                Window(handle="h-chrome", title="Reddit - Google Chrome", foreground=True),
                Window(handle="h-pad", title="Untitled - Notepad", foreground=False),
            ]

        def activate(self, window):
            self.activated.append(window)
            return ActionResult(action="activate", delivered=True, verified=True)

    backend = _WindowBackend()
    seen_states = []

    def planner(state):
        seen_states.append(state)

        if len(seen_states) == 1:
            return {"type": "focus_window", "window": "notepad"}

        return {"type": "done", "summary": "focused"}

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )
    result = loop.run(
        GoalRequest(goal="switch to notepad", success_criteria="notepad focused", max_steps=4)
    )
    assert result.status == "completed"
    assert seen_states[0].active_window == "Reddit - Google Chrome"
    assert seen_states[0].windows == ["Reddit - Google Chrome", "Untitled - Notepad"]
    assert backend.activated == ["h-pad"]
    assert result.steps[0].action == "focus_window"
    assert result.steps[0].status == "ok"
    assert result.steps[0].message == "focused window Untitled - Notepad"


def test_goal_loop_injects_window_focus_into_streaming_planner_messages():
    from cecli.helpers.app_harness.models import ActionResult, Window

    class _WindowBackend(FakeScreenBackend):
        def __init__(self):
            super().__init__(width=20, height=20)
            self.active_handle = "h-chrome"
            self.activated = []

        def windows(self):
            return [
                Window(
                    handle="h-chrome",
                    title="Reddit - Google Chrome",
                    foreground=self.active_handle == "h-chrome",
                ),
                Window(
                    handle="h-pad",
                    title="Untitled - Notepad",
                    foreground=self.active_handle == "h-pad",
                ),
            ]

        def activate(self, window):
            self.activated.append(window)
            self.active_handle = window
            return ActionResult(action="activate", delivered=True, verified=True)

    coder = _FakeCoder()
    seen_prompt_texts = []
    call_index = 0

    async def stream_fn(messages):
        nonlocal call_index
        call_index += 1
        user_texts = [
            part["text"]
            for msg in messages
            if msg.get("role") == "user" and isinstance(msg.get("content"), list)
            for part in msg["content"]
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        seen_prompt_texts.append(user_texts[-1])

        if call_index == 1:
            yield '{"type":"focus_window","window":"notepad"}'
        else:
            yield '{"type":"done","summary":"switched"}'

    backend = _WindowBackend()
    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.05)
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )

    try:
        result = loop.run(
            GoalRequest(goal="switch to notepad", success_criteria="notepad active", max_steps=4)
        )
        assert result.status == "completed"
        assert backend.activated == ["h-pad"]
        assert len(seen_prompt_texts) == 2
        assert "Active window: Reddit - Google Chrome" in seen_prompt_texts[0]
        assert "Visible windows: Reddit - Google Chrome, Untitled - Notepad" in seen_prompt_texts[0]
        assert "Active window: Untitled - Notepad" in seen_prompt_texts[1]
        assert "Visible windows: Reddit - Google Chrome, Untitled - Notepad" in seen_prompt_texts[1]
    finally:
        planner.reset()


def test_goal_loop_tolerates_failing_backend_windows():
    class _FailingWindowBackend(FakeScreenBackend):
        def windows(self):
            raise RuntimeError("bridge unavailable")

    backend = _FailingWindowBackend(width=20, height=20)
    seen_states = []

    def planner(state):
        seen_states.append(state)
        return {"type": "done", "summary": "ok"}

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )
    result = loop.run(GoalRequest(goal="finish", success_criteria="done", max_steps=2))
    assert result.status == "completed"
    assert seen_states[0].active_window is None
    assert seen_states[0].windows is None


def test_create_goal_loop_forwards_windows_and_focus_window():
    from cecli.helpers.app_harness.computer import create_goal_loop
    from cecli.helpers.app_harness.models import ActionResult, Window

    png = _frame(width=20, height=20).png

    class _FakeAppClient:
        def __init__(self):
            self.active_handle = "h-chrome"
            self.activated = []

        def control_lease(self, op, **_kwargs):
            if op == "acquire":
                return {"active": True, "lease_id": "lease-1"}

            return {"active": False, "lease_id": "lease-1"}

        def capture_screen(self):
            return png, {"origin_x": 0, "origin_y": 0, "scale": 1.0}

        def windows(self):
            return [
                Window(
                    handle="h-chrome",
                    title="Reddit - Google Chrome",
                    foreground=self.active_handle == "h-chrome",
                ),
                Window(
                    handle="h-pad",
                    title="Untitled - Notepad",
                    foreground=self.active_handle == "h-pad",
                ),
            ]

        def activate(self, window):
            self.activated.append(window)
            self.active_handle = window
            return ActionResult(action="activate", delivered=True, verified=True)

    coder = _FakeCoder()
    seen_prompt_texts = []
    planning_events = []
    action_events = []
    call_index = 0

    async def stream_fn(messages):
        nonlocal call_index
        call_index += 1
        user_texts = [
            part["text"]
            for msg in messages
            if msg.get("role") == "user" and isinstance(msg.get("content"), list)
            for part in msg["content"]
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        seen_prompt_texts.append(user_texts[-1])

        if call_index == 1:
            yield '{"type":"focus_window","window":"notepad"}'
        else:
            yield '{"type":"done","summary":"done via create_goal_loop"}'

    def observer(event, fields):
        if event == "planning":
            planning_events.append(fields)
        elif event == "action_selected":
            action_events.append(fields)

    app_client = _FakeAppClient()
    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.05)
    loop = create_goal_loop(
        client=app_client,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
        observer=observer,
    )

    try:
        result = loop.run(
            GoalRequest(goal="switch to notepad", success_criteria="notepad active", max_steps=4)
        )
        assert result.status == "completed"
        assert app_client.activated == ["h-pad"]
        assert "Active window: Reddit - Google Chrome" in seen_prompt_texts[0]
        assert "Visible windows: Reddit - Google Chrome, Untitled - Notepad" in seen_prompt_texts[0]
        assert "Active window: Untitled - Notepad" in seen_prompt_texts[1]
        assert planning_events[0]["active_window"] == "Reddit - Google Chrome"
        assert planning_events[1]["active_window"] == "Untitled - Notepad"
        assert action_events[0]["frame_id"] == planning_events[0]["frame_id"]
        assert action_events[0]["active_window"] == "Reddit - Google Chrome"
        assert action_events[0]["windows"] == [
            "Reddit - Google Chrome",
            "Untitled - Notepad",
        ]
    finally:
        planner.reset()


def test_scroll_until_evaluates_three_predicates_without_clearly():
    seen_questions = []
    responses = [
        {
            "visible": SimpleNamespace(probability=0.2),
            "partially_visible": SimpleNamespace(probability=0.8),
            "more_scroll_needed": SimpleNamespace(probability=0.85),
        },
        {
            "visible": SimpleNamespace(probability=0.2),
            "partially_visible": SimpleNamespace(probability=0.8),
            "more_scroll_needed": SimpleNamespace(probability=0.3),
        },
    ]

    class _FakeDecisionsClient:
        async def evaluate(self, _state, questions):
            seen_questions.append(questions)
            answers = responses.pop(0)
            return SimpleNamespace(answers=answers, usage={"input_tokens": 100, "output_tokens": 0})

    class _FakeLalc:
        def __init__(self):
            self.client = _FakeDecisionsClient()

    class _FakeLocator:
        def __init__(self):
            self._lalc = _FakeLalc()

    backend = FakeScreenBackend(width=20, height=20)
    calls = {"scroll": 0}
    orig_scroll = backend.scroll

    def counting_scroll(direction, amount, point=None):
        calls["scroll"] += 1
        return orig_scroll(direction, amount, point=point)

    backend.scroll = counting_scroll
    backend.observe = lambda: _frame(
        color=(calls["scroll"] * 40 % 255, 20, 30),
        frame_id=f"f{calls['scroll']}",
        width=20,
        height=20,
    )

    class _FakeEvalResponse(dict):
        def __init__(self, answers, usage):
            super().__init__(answers)
            self.usage = usage

    async def fake_eval(_state, questions):
        seen_questions.append(questions)
        answers = responses.pop(0)
        return _FakeEvalResponse(answers, {"input_tokens": 100, "output_tokens": 0})

    locator = _FakeLocator()
    locator._lalc.client.evaluate = fake_eval

    loop = GoalLoop(backend=backend, planner=lambda _s: {"type": "done"}, locator=locator)
    frame = backend.observe()
    step_result, _terminal = loop._scroll_until_visible(
        1,
        frame,
        "down",
        5,
        "comments section",
        max_scrolls=4,
        point=None,
        target=None,
        location=None,
        stop_check=lambda: None,
    )
    assert calls["scroll"] == 2
    assert step_result.action_input["found"] is True
    assert step_result.action_input["partially_visible"] is True
    assert "partially visible after 2 scroll(s)" in step_result.message
    q_keys = set(seen_questions[0].keys())
    assert q_keys == {"visible", "partially_visible", "more_scroll_needed"}
    for q in seen_questions[0].values():
        assert "clearly" not in str(q).lower()


def test_goal_loop_flushes_stream_on_step_error():
    coder = _FakeCoder()
    call_index = 0
    seen_steps = []

    async def stream_fn(_messages):
        nonlocal call_index
        call_index += 1

        if call_index == 1:
            # First action fails; queued second action MUST NOT run.
            yield '{"type":"focus_window","window":"MissingApp"}'
            yield '{"type":"type_text","text":"SHOULD_NOT_TYPE"}'
        else:
            yield '{"type":"done","summary":"recovered cleanly"}'

    class _ErrWindowBackend(FakeScreenBackend):
        def windows(self):
            return []

        def activate(self, window):
            raise RuntimeError(f"no visible window matches {window!r}")

    backend = _ErrWindowBackend(width=20, height=20)
    orig_type_text = backend.type_text
    typed = []

    def tracking_type_text(text):
        typed.append(text)
        return orig_type_text(text)

    backend.type_text = tracking_type_text
    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn, next_action_timeout_s=0.05)
    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )

    try:
        result = loop.run(GoalRequest(goal="focus and type", success_criteria="done", max_steps=4))
        assert result.status == "completed"
        assert result.steps[0].status == "error"
        assert typed == []
        assert call_index == 2
        seen_steps.extend(step.action for step in result.steps)
        assert seen_steps == ["focus_window", "done"]
    finally:
        planner.reset()


def test_resolve_window_target_matches_unique_app_suffix():
    from cecli.helpers.app_harness.models import Window
    from cecli.helpers.computer_use.goal_loop import _resolve_window_target

    class _Backend:
        def windows(self):
            return [
                Window(
                    handle="h-chrome",
                    title="The new Euro notes : r/Damnthatsinteresting - Google Chrome (fedoraremix)",
                ),
                Window(handle="h-pad", title="*Notes - Notepad"),
            ]

    selector, label = _resolve_window_target(_Backend(), "Reddit - Google Chrome")
    assert selector == "h-chrome"
    assert "Google Chrome" in label

    # Ambiguous suffix must NOT guess a window.
    class _AmbiguousBackend:
        def windows(self):
            return [
                Window(handle="h1", title="Tab 1 - Google Chrome"),
                Window(handle="h2", title="Tab 2 - Google Chrome"),
            ]

    selector, label = _resolve_window_target(_AmbiguousBackend(), "Reddit - Google Chrome")
    assert (selector, label) == ("Reddit - Google Chrome", "Reddit - Google Chrome")


def test_incremental_json_extractor_batches_top_level_action_arrays():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    text = (
        '<｜DSML｜ invoke name="actions" string="false">'
        '[{"type":"focus_window","window":"Google Chrome"},'
        '{"type":"key","keys":"^l"}]</｜DSML｜ invoke>'
    )
    emitted = []

    for ch in text:
        emitted.extend(extractor.feed(ch))

    assert emitted == [
        {
            "type": "batch",
            "actions": [
                {"type": "focus_window", "window": "Google Chrome"},
                {"type": "key", "keys": "^l"},
            ],
        }
    ]


def test_incremental_json_extractor_ignores_prose_brackets():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    text = 'Looking at [Save] button [1] now: {"type":"click","target":"Save"}'
    emitted = extractor.feed(text)
    assert emitted == [{"type": "click", "target": "Save"}]


def test_incremental_json_extractor_recovers_single_objects_from_invalid_array():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    # Second item is missing a type, so _normalize_action_object rejects the batch.
    text = '[{"type":"click","target":"OK"}, {"meta":"bad"}, {"type":"key","keys":"{ENTER}"}]'
    emitted = extractor.feed(text)
    assert emitted == [
        {"type": "click", "target": "OK"},
        {"type": "key", "keys": "{ENTER}"},
    ]


def test_incremental_json_extractor_flushes_truncated_array_to_recover_complete_objects():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    text = '[{"type":"click","target":"OK"}, {"type":"key","keys":"'
    assert extractor.feed(text) == []
    assert extractor.flush() == [{"type": "click", "target": "OK"}]


def test_incremental_json_extractor_unwraps_single_element_action_array():
    extractor = IncrementalJsonExtractor(normalizer=_normalize_action_object)
    text = '[{"type":"scroll","direction":"down","amount":6}]'
    assert extractor.feed(text) == [
        {"type": "move", "then": "scroll", "direction": "down", "amount": 6}
    ]


def test_goal_loop_prefetches_mid_batch_before_trailing_wait():
    prefetch_calls = []

    class _PrefetchPlanner:
        def __init__(self):
            self.calls = 0

        def next_action(self, _state):
            self.calls += 1

            if self.calls == 1:
                return {
                    "type": "batch",
                    "actions": [
                        {"type": "key", "keys": "~r"},
                        {"type": "wait", "duration_ms": 200},
                    ],
                }

            return {"type": "done", "summary": "done"}

        def prefetch_next_action(self, state, action):
            prefetch_calls.append((state.frame.frame_id, action.get("type")))
            return True

    backend = FakeScreenBackend(width=20, height=20)
    obs_count = {"n": 0}

    def counting_observe():
        obs_count["n"] += 1
        return _frame(
            color=(obs_count["n"] * 30 % 255, 20, 30),
            frame_id=f"f{obs_count['n']}",
            width=20,
            height=20,
        )

    backend.observe = counting_observe
    loop = GoalLoop(
        backend=backend,
        planner=_PrefetchPlanner(),
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )
    result = loop.run(GoalRequest(goal="launch app", success_criteria="done", max_steps=4))
    assert result.status == "completed"
    assert prefetch_calls == []


def test_goal_loop_reuses_settled_wait_frame_without_extra_observe():
    observed_ids = []
    planner_frame_ids = []

    class _WaitThenDonePlanner:
        def __init__(self):
            self.calls = 0

        def next_action(self, state):
            self.calls += 1
            planner_frame_ids.append(state.frame.frame_id)

            if self.calls == 1:
                return {"type": "wait", "duration_ms": 600, "until_changed": True}

            return {"type": "done", "summary": "done"}

    backend = FakeScreenBackend(width=20, height=20)
    count = {"n": 0}

    def counting_observe():
        count["n"] += 1
        frame_id = f"f{count['n']}"
        observed_ids.append(frame_id)
        color = (20, 20, 20) if count["n"] == 1 else (200, 200, 200)
        return _frame(color=color, frame_id=frame_id, width=20, height=20)

    backend.observe = counting_observe
    now = {"t": 0.0}
    loop = GoalLoop(
        backend=backend,
        planner=_WaitThenDonePlanner(),
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )
    loop._clock = lambda: now["t"]
    loop._sleep = lambda s: now.__setitem__("t", now["t"] + s)
    result = loop.run(GoalRequest(goal="wait then done", success_criteria="done", max_steps=4))
    assert result.status == "completed"
    # Step 1 observes f1, wait observes f2 (changed), step 2 reuses f2 without observing f3.
    assert observed_ids == ["f1", "f2"]
    assert planner_frame_ids == ["f1", "f2"]


def test_observe_with_windows_runs_concurrently_and_reuses_existing_frame():
    import threading

    barrier = threading.Barrier(2, timeout=2.0)

    class _ParallelBackend(FakeScreenBackend):
        def observe(self):
            barrier.wait()
            return _frame(frame_id="parallel-f1", width=20, height=20)

        def windows(self):
            barrier.wait()
            return [SimpleNamespace(title="Chrome", process_name="chrome.exe", foreground=True)]

    backend = _ParallelBackend(width=20, height=20)
    loop = GoalLoop(
        backend=backend,
        planner=lambda _state: {"type": "done", "summary": "done"},
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(1, 1)),
    )
    frame, windows, active = loop._observe_with_windows()
    assert frame.frame_id == "parallel-f1"
    assert windows == ["Chrome"]
    assert active == "Chrome"

    existing = _frame(frame_id="reused-f2", width=20, height=20)
    backend.observe = lambda: (_ for _ in ()).throw(AssertionError("should not observe"))
    backend.windows = lambda: [
        SimpleNamespace(title="Notepad", process_name="notepad.exe", foreground=True)
    ]
    frame2, windows2, active2 = loop._observe_with_windows(existing_frame=existing)
    assert frame2.frame_id == "reused-f2"
    assert windows2 == ["Notepad"]
    assert active2 == "Notepad"


def test_normalize_action_object_unwraps_nested_action_dict():
    nested = {
        "action": {
            "type": "click",
            "target": "Google Chrome icon on the taskbar",
        }
    }
    assert _normalize_action_object(nested) == {
        "type": "click",
        "target": "Google Chrome icon on the taskbar",
    }


def test_goal_loop_replans_on_unknown_action_type():
    backend = FakeScreenBackend(width=40, height=40)
    calls = []

    def planner(state):
        calls.append(state.last_action)

        if len(calls) == 1:
            return {"type": "bogus_action"}

        assert state.last_action is not None
        assert state.last_action["status"] == "error"
        assert "unknown action type" in state.last_action["message"]
        return {"type": "done", "summary": "recovered"}

    loop = GoalLoop(
        backend=backend,
        planner=planner,
        locator=LalcLocator(locate_fn=lambda _frame, _desc: Point(5, 5)),
    )
    result = loop.run(GoalRequest(goal="test", success_criteria="done", max_steps=4))

    assert result.status == "completed"
    assert result.summary == "recovered"
    assert len(result.steps) == 2
    assert result.steps[0].status == "error"
    assert result.steps[1].status == "done"


def test_goal_loop_skips_prefetch_for_batch_containing_scroll_until():
    prefetch_calls = []

    class _RecordingPlanner:
        def __init__(self):
            self.calls = 0

        def next_action(self, _state):
            self.calls += 1

            if self.calls == 1:
                return {
                    "type": "batch",
                    "actions": [
                        {"type": "wait", "duration_ms": 100},
                        {
                            "type": "scroll",
                            "direction": "down",
                            "amount": 4,
                            "until": "top comments",
                        },
                    ],
                }

            return {"type": "done", "summary": "done"}

        def prefetch_next_action(self, _state, action):
            prefetch_calls.append(action)

    backend = FakeScreenBackend(width=1280, height=800)
    loop = GoalLoop(backend=backend, planner=_RecordingPlanner())
    result = loop.run(GoalRequest(goal="scroll", success_criteria="done", max_steps=4))

    assert result.status == "completed"
    assert prefetch_calls == []


def test_stream_unpacks_batch_without_expect_into_individual_actions():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"actions":[{"type":"click","target":"OK"},{"type":"key","keys":"{ENTER}"}]}'

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn)

    try:
        first = planner.next_action(_state(1))
        second = planner.next_action(_state(2))
        assert first == {"type": "click", "target": "OK"}
        assert second == {"type": "key", "keys": "{ENTER}"}
    finally:
        planner.reset()


def test_stream_stuck_guard_retires_repeated_action_after_no_progress():
    coder = _FakeCoder()
    stream_calls = 0

    async def stream_fn(_messages):
        nonlocal stream_calls
        stream_calls += 1

        if stream_calls == 1:
            yield '{"type":"wait","duration_ms":500}{"type":"wait","duration_ms":500}'
        else:
            yield '{"type":"key","keys":"{ENTER}"}'

    planner = ComputerCoderPlanner(coder, stream_fn=stream_fn)

    try:
        first = planner.next_action(_state(1))
        assert first == {"type": "wait", "duration_ms": 500}

        from dataclasses import replace as _replace

        stuck_state = _replace(
            _state(2),
            last_action={
                "action": "wait",
                "status": "ok",
                "skipped": True,
                "message": "skipped redundant wait",
            },
        )
        second = planner.next_action(stuck_state)
        assert second == {"type": "key", "keys": "{ENTER}"}
        assert stream_calls == 2
        assert planner.stream_stats["a_stale_cancelled"] == 1
    finally:
        planner.reset()


def test_start_lookahead_includes_queued_chain_and_cancels_on_diff():
    coder = _FakeCoder()
    seen_prompts = []

    async def stream_fn(messages):
        seen_prompts.append(str(messages[-1]["content"]))
        yield '{"type":"key","keys":"^s"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        lookahead_after_first_action=True,
        lookahead_diff_threshold=10.0,
    )

    try:
        frame_a = _frame((20, 20, 20), "fa")
        frame_same = _frame((22, 22, 22), "fs")
        frame_big = _frame((220, 220, 220), "fb")

        started = planner.start_lookahead(
            _state(1, frame=frame_a),
            executing_action={"type": "key", "keys": "^a"},
            queued_actions=[{"type": "type_text", "text": "hello"}],
        )
        assert started is True
        assert planner.stream_stats["a_prefetched"] == 1
        assert planner.check_lookahead_frame(frame_same.png) is False

        action = planner.next_action(_state(2, frame=frame_same))
        assert action == {"type": "key", "keys": "^s"}
        assert planner.stream_stats["lookahead_hits"] == 1
        assert "Queued actions about to execute" in seen_prompts[0]
        assert '"text": "hello"' in seen_prompts[0]

        started_2 = planner.start_lookahead(
            _state(3, frame=frame_a),
            executing_action={"type": "click", "target": "Link"},
            queued_actions=[],
        )
        assert started_2 is True
        assert planner.check_lookahead_frame(frame_big.png) is True
        assert planner.stream_stats["lookahead_cancelled_diff"] == 1
        assert planner.stream_stats["a_stale_cancelled"] == 1
        assert planner.last_lookahead_cancel["trigger"] == "global_diff"
        assert planner.last_lookahead_cancel["action_type"] == "click"
    finally:
        planner.reset()


def test_check_lookahead_frame_cancels_on_cursor_roi_change():
    import io

    from PIL import Image, ImageDraw

    def make_png(rect=None):
        img = Image.new("RGB", (200, 200), (10, 10, 10))
        if rect is not None:
            ImageDraw.Draw(img).rectangle(rect, fill=(250, 250, 250))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    base_png = make_png(None)
    changed_png = make_png((10, 10, 40, 40))

    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"type":"wait","duration_ms":200}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        lookahead_after_first_action=True,
        lookahead_diff_threshold=50.0,
        lookahead_roi_radius_px=30,
        lookahead_roi_threshold=15.0,
    )

    try:
        frame = ScreenFrame(frame_id="f1", width=200, height=200, png=base_png)
        assert (
            planner.start_lookahead(
                _state(1, frame=frame),
                executing_action={"type": "key", "keys": "a"},
            )
            is True
        )
        assert (
            planner.check_lookahead_frame(
                changed_png,
                cursor_xy=(180.0, 180.0),
                frame_size=(200, 200),
            )
            is False
        )
        assert (
            planner.check_lookahead_frame(
                changed_png,
                cursor_xy=(25.0, 25.0),
                frame_size=(200, 200),
            )
            is True
        )
        assert planner.stream_stats["lookahead_cancelled_diff"] == 1
        assert planner.last_lookahead_cancel["trigger"] == "roi_diff"
        assert planner.last_lookahead_cancel["action_type"] == "key"
    finally:
        planner.reset()


def test_start_lookahead_caps_consecutive_hits_and_goal_loop_filters_actions():
    coder = _FakeCoder()

    async def stream_fn(_messages):
        yield '{"type":"key","keys":"^s"}'

    planner = ComputerCoderPlanner(
        coder,
        stream_fn=stream_fn,
        lookahead_after_first_action=True,
    )

    try:
        planner._consecutive_prospective_hits = 4
        assert (
            planner.start_lookahead(
                _state(1),
                executing_action={"type": "key", "keys": "a"},
            )
            is False
        )
    finally:
        planner.reset()

    calls = []

    class _LookaheadStub:
        lookahead_after_first_action = True

        def peek_queued_actions(self):
            return []

        def start_lookahead(self, state, *, executing_action, queued_actions=None):
            calls.append(executing_action.get("type"))
            return True

    loop = object.__new__(GoalLoop)
    loop.planner = _LookaheadStub()
    from dataclasses import replace as _replace

    base = _replace(_state(1), last_action={"action": "key", "status": "ok"})

    for skipped_type in (
        "done",
        "ask",
        "wait",
        "launch_app",
        "focus_window",
        "scroll",
        "drag",
    ):
        loop._maybe_prefetch(base, skipped_type, {"type": skipped_type})

    unchanged = _replace(
        _state(2), last_action={"action": "key", "status": "ok", "screen_unchanged": True}
    )
    loop._maybe_prefetch(unchanged, "key", {"type": "key", "keys": "a"})

    loop.planner.peek_queued_actions = lambda: [{"type": "focus_window", "window": "Notepad"}]
    loop._maybe_prefetch(base, "key", {"type": "key", "keys": "^c"})
    loop.planner.peek_queued_actions = lambda: [{"type": "launch_app", "app": "Notepad"}]
    loop._maybe_prefetch(base, "key", {"type": "key", "keys": "^c"})
    loop.planner.peek_queued_actions = lambda: []
    assert calls == []

    loop._maybe_prefetch(base, "key", {"type": "key", "keys": "a"})
    assert calls == ["key"]
