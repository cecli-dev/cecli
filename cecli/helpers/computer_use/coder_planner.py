"""Computer-use planner backed by a dedicated ``ComputerCoder`` instance.

The planner keeps its step conversation in the coder's ConversationManager via
HookHelpers, retaining recent screenshots until a forced step-count compaction
boundary or explicit reset.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional

from cecli.helpers.computer_use.planner import (
    _normalize_action_object,
    _annotate_cursor_png,
    _compact_history_prompt,
    _compact_json,
    _encode_planner_frame,
    _planner_system_prompt,
    _retry_nudge_message,
    _run_sync,
    _extract_finish_reason,
    parse_planner_response,
)
from cecli.helpers.computer_use.types import GoalState
from cecli.helpers.streaming import StreamResponseAccumulator, extract_message_reasoning
from cecli.hooks.helpers import HookHelpers
from cecli.utils import IncrementalJsonExtractor

DEFAULT_COMPACTION_STEP_LIMIT = 16
DEFAULT_NEXT_ACTION_TIMEOUT_S = 0.25
DEFAULT_SCREEN_CHANGE_THRESHOLD = 18.0
DEFAULT_MAX_THOUGHT_CHARS = 240
DEFAULT_MAX_CACHED_IMAGES = 0
DEFAULT_KEEP_CACHED_IMAGES = 3


@dataclass
class _StreamSlot:
    """State for one active streaming planner generation (slot A or B)."""

    name: str
    queue: asyncio.Queue
    extractor: IncrementalJsonExtractor = field(
        default_factory=lambda: IncrementalJsonExtractor(normalizer=_normalize_action_object)
    )
    task: Optional[asyncio.Task] = None
    user_content: Optional[list[dict[str, Any]]] = None
    user_committed: bool = False
    assistant_committed: bool = False
    done: bool = False
    cancelled: bool = False
    finish_reason: Optional[str] = None
    error: Optional[BaseException] = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    last_action_at: Optional[float] = None
    frame_png: Optional[bytes] = None
    prospective: bool = False
    accumulator: StreamResponseAccumulator = field(default_factory=StreamResponseAccumulator)


class ComputerCoderPlanner:
    """GoalLoop planner powered by a ComputerCoder and HookHelpers."""

    def __init__(
        self,
        coder: Any,
        *,
        max_tokens: Optional[int] = None,
        max_attempts: int = 3,
        compaction_step_limit: int = DEFAULT_COMPACTION_STEP_LIMIT,
        max_history_turns: Optional[int] = None,
        complete_fn: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
        stream_fn: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
        summarize_fn: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
        next_action_timeout_s: float = DEFAULT_NEXT_ACTION_TIMEOUT_S,
        screen_change_threshold: float = DEFAULT_SCREEN_CHANGE_THRESHOLD,
        max_thought_chars_before_b: int = DEFAULT_MAX_THOUGHT_CHARS,
        max_cached_images: int = DEFAULT_MAX_CACHED_IMAGES,
        keep_cached_images: int = DEFAULT_KEEP_CACHED_IMAGES,
        stale_check_fn: Optional[Callable[[bytes, Mapping[str, Any]], Any]] = None,
        prospective_reasoning_effort: Optional[str] = "none",
        use_streaming: bool = True,
    ) -> None:
        self.coder = coder
        self.max_tokens = max_tokens
        self.max_attempts = max(1, int(max_attempts))
        self.compaction_step_limit = max(1, int(compaction_step_limit))
        self.max_history_turns = (
            max(0, int(max_history_turns)) if max_history_turns is not None else 0
        )
        self.complete_fn = complete_fn
        self.stream_fn = stream_fn
        self.summarize_fn = summarize_fn
        self.next_action_timeout_s = max(0.0, float(next_action_timeout_s))
        self.screen_change_threshold = max(0.0, float(screen_change_threshold))
        self.max_thought_chars_before_b = max(0, int(max_thought_chars_before_b))
        self.max_cached_images = max(0, int(max_cached_images))
        self.keep_cached_images = max(0, int(keep_cached_images))
        self.stale_check_fn = stale_check_fn
        self.prospective_reasoning_effort = prospective_reasoning_effort
        self.use_streaming = bool(use_streaming)
        self.last_messages: list[dict[str, Any]] = []
        self.last_response: Optional[str] = None
        self.last_usage: Dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self.last_finish_reason: Optional[str] = None
        self._system_ready = False
        self._session_steps = 0
        self._steps_since_compaction = 0
        self._compaction_count = 0
        self._goal_key: Optional[tuple[str, str]] = None
        self._pending_summary: Optional[str] = None
        self._stream_loop: Optional[asyncio.AbstractEventLoop] = None
        self._stream_thread: Optional[threading.Thread] = None
        self._slot_a: Optional[_StreamSlot] = None
        self._slot_b: Optional[_StreamSlot] = None
        self._last_frame_png: Optional[bytes] = None
        self._summary_task: Optional[asyncio.Task] = None
        self._summary_cutoff = 0
        self._consecutive_prospective_hits = 0
        self.stream_stats: Dict[str, int] = {
            "a_started": 0,
            "b_started": 0,
            "a_hits": 0,
            "b_cancelled": 0,
            "b_promoted": 0,
            "a_stale_cancelled": 0,
            "a_salvaged": 0,
            "a_prefetched": 0,
            "a_thought_bursts": 0,
            "bg_compactions_started": 0,
            "bg_compactions_applied": 0,
            "image_trims": 0,
        }

    def reset(self) -> None:
        """Reset planner state and clear the coder's computer-use history."""

        self._system_ready = False
        self._session_steps = 0
        self._steps_since_compaction = 0
        self._compaction_count = 0
        self._goal_key = None
        self._pending_summary = None
        self._last_frame_png = None
        self._summary_cutoff = 0
        self._consecutive_prospective_hits = 0
        self.last_messages = []
        self.last_response = None
        self.last_usage = {"input_tokens": 0, "output_tokens": 0}
        self.last_finish_reason = None
        self.close_streams()
        reset_history = getattr(self.coder, "reset_history", None)

        if callable(reset_history):
            reset_history()

    def finish_stream(self) -> None:
        """Cancel any in-flight A/B streams and commit partial output from slot A."""

        if self._stream_loop is None or self._stream_loop.is_closed():
            self._slot_a = None
            self._slot_b = None
            self._summary_task = None
            self._summary_cutoff = 0
            return

        async def _cleanup() -> None:
            if self._slot_b is not None:
                await self._cancel_slot_async(self._slot_b)
                self._slot_b = None

            if self._slot_a is not None:
                slot_a = self._slot_a
                await self._cancel_slot_async(slot_a)
                self._commit_assistant_text(slot_a)
                self._slot_a = None

            if self._summary_task is not None and not self._summary_task.done():
                self._summary_task.cancel()

                try:
                    await self._summary_task
                except (asyncio.CancelledError, Exception):
                    pass

            self._summary_task = None
            self._summary_cutoff = 0

        try:
            self._run_on_stream_loop(_cleanup())
        except Exception:
            self._slot_a = None
            self._slot_b = None

    def close_streams(self) -> None:
        """Cancel active streams and stop the background event loop thread."""

        self.finish_stream()
        loop = self._stream_loop
        thread = self._stream_thread
        self._stream_loop = None
        self._stream_thread = None

        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass

        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

        if loop is not None and not loop.is_closed():
            try:
                loop.close()
            except Exception:
                pass

    def _should_use_streaming(self) -> bool:
        if self.stream_fn is not None:
            return True

        if self.complete_fn is not None:
            return False

        return self.use_streaming

    def next_action(self, state: GoalState) -> Mapping[str, Any]:
        """Ask the computer coder for the next structured action."""

        self.last_usage = {"input_tokens": 0, "output_tokens": 0}
        self.last_finish_reason = None

        if self._should_use_streaming():
            return self._next_action_streaming(state)
        self._ensure_system_message()
        goal_key = (state.goal, state.success_criteria)
        goal_changed = self._goal_key != goal_key
        self._goal_key = goal_key
        self._session_steps += 1
        self._steps_since_compaction += 1
        compacted = False

        if self._should_compact():
            if self._compact_history():
                self._steps_since_compaction = 1
                compacted = True

        prior_cur = HookHelpers.get_messages(self.coder, tag="cur")
        include_header = goal_changed or compacted or not prior_cur
        pending_summary = self._pending_summary
        self._pending_summary = None
        user_content = _build_step_content(
            state,
            include_header=include_header,
            prior_summary=pending_summary,
        )
        HookHelpers.append_message(
            self.coder,
            {"role": "user", "content": user_content},
            tag="cur",
            hash_key=("computer_step", str(self._session_steps), uuid.uuid4().hex),
        )
        messages = HookHelpers.get_messages(self.coder)
        self.last_messages = messages
        last_error: Optional[ValueError] = None

        for attempt in range(self.max_attempts):
            attempt_messages = messages

            if attempt:
                attempt_messages = messages + [_retry_nudge_message()]

            content, response = _run_sync(self._complete(attempt_messages, attempt=attempt))
            self.last_response = content

            try:
                parsed = parse_planner_response(content, response)
                assistant_text = (
                    str(content).strip()
                    if str(content or "").strip()
                    else _compact_json(parsed)
                )
                assistant_message: Dict[str, Any] = {
                    "role": "assistant",
                    "content": assistant_text,
                }
                reasoning_content = extract_message_reasoning(response)

                if reasoning_content:
                    assistant_message["reasoning_content"] = reasoning_content

                HookHelpers.append_message(
                    self.coder,
                    assistant_message,
                    tag="cur",
                    hash_key=("computer_assistant", str(self._session_steps), uuid.uuid4().hex),
                )
                return parsed
            except ValueError as exc:
                last_error = exc

        if last_error is not None:
            if self.last_finish_reason and "finish_reason=" not in str(last_error):
                raise ValueError(
                    f"{last_error} (finish_reason={self.last_finish_reason})"
                ) from last_error

            raise last_error

        suffix = f" (finish_reason={self.last_finish_reason})" if self.last_finish_reason else ""
        raise ValueError(f"Planner returned an empty response{suffix}")

    def _next_action_streaming(self, state: GoalState) -> Mapping[str, Any]:
        """Run streaming A/B dual-queue planning and dispatch complete JSON immediately."""

        self._ensure_system_message()
        goal_key = (state.goal, state.success_criteria)
        goal_changed = self._goal_key != goal_key
        self._goal_key = goal_key
        self._session_steps += 1
        self._steps_since_compaction += 1

        frame_png = state.frame.png if state.frame is not None else None
        change_score = _frame_change_score(self._last_frame_png, frame_png)
        self._last_frame_png = frame_png
        large_change = (
            self.screen_change_threshold > 0
            and change_score >= self.screen_change_threshold
        )

        if self._apply_completed_summary():
            goal_changed = True

        if large_change and self._should_compact() and self._summary_task is None:
            self._start_background_summary()

        self._trim_old_screenshots()

        prior_cur = HookHelpers.get_messages(self.coder, tag="cur")
        include_header = goal_changed or not prior_cur
        pending_summary = self._pending_summary
        self._pending_summary = None
        user_content = _build_step_content(
            state,
            include_header=include_header,
            prior_summary=pending_summary,
        )

        before_sent = getattr(self.coder, "total_tokens_sent", 0) or 0
        before_received = getattr(self.coder, "total_tokens_received", 0) or 0
        action = self._run_on_stream_loop(
            self._next_action_streaming_async(user_content, frame_png=frame_png)
        )
        after_sent = getattr(self.coder, "total_tokens_sent", 0) or 0
        after_received = getattr(self.coder, "total_tokens_received", 0) or 0
        self.last_usage["input_tokens"] = self.last_usage.get("input_tokens", 0) + max(
            0, int(after_sent - before_sent)
        )
        self.last_usage["output_tokens"] = self.last_usage.get("output_tokens", 0) + max(
            0, int(after_received - before_received)
        )
        return action

    async def _next_action_streaming_async(
        self,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
    ) -> Mapping[str, Any]:
        if self._slot_a is not None:
            slot_a = self._slot_a

            if (
                self.screen_change_threshold > 0
                and _frame_change_score(slot_a.frame_png, frame_png)
                >= self.screen_change_threshold
            ):
                if (
                    self.stale_check_fn is not None
                    and frame_png
                    and not slot_a.queue.empty()
                ):
                    kind, payload = slot_a.queue.get_nowait()

                    if kind == "action" and await self._check_stale_action_valid(
                        frame_png, payload
                    ):
                        slot_a.last_action_at = time.monotonic()
                        slot_a.frame_png = frame_png
                        self.stream_stats["a_hits"] += 1
                        self.stream_stats["a_salvaged"] += 1
                        if slot_a.prospective:
                            self._consecutive_prospective_hits += 1
                        self.last_response = slot_a.extractor.raw_text
                        self.last_finish_reason = slot_a.finish_reason
                        return payload

                self._commit_assistant_text(slot_a)
                await self._cancel_slot_async(slot_a)
                self._slot_a = None
                self.stream_stats["a_stale_cancelled"] += 1
                return await self._start_and_wait_slot_a(
                    user_content, frame_png=frame_png
                )

            if not slot_a.queue.empty():
                kind, payload = slot_a.queue.get_nowait()

                if kind == "action":
                    slot_a.last_action_at = time.monotonic()
                    self.stream_stats["a_hits"] += 1
                    if slot_a.prospective:
                        self._consecutive_prospective_hits += 1
                    self.last_response = slot_a.extractor.raw_text
                    self.last_finish_reason = slot_a.finish_reason
                    return payload

                self._commit_assistant_text(slot_a)
                await self._cancel_slot_async(slot_a)
                self._slot_a = None
                return await self._start_and_wait_slot_a(
                    user_content, frame_png=frame_png
                )

            trailing_chars = len(slot_a.extractor.raw_text) - slot_a.extractor.last_object_end

            if (
                self.max_thought_chars_before_b > 0
                and trailing_chars >= self.max_thought_chars_before_b
            ):
                self.stream_stats["a_thought_bursts"] += 1
                return await self._race_slot_a_and_b(
                    slot_a, user_content, frame_png=frame_png
                )

            if slot_a.last_action_at is not None:
                elapsed = time.monotonic() - slot_a.last_action_at
                remaining = max(0.0, self.next_action_timeout_s - elapsed)
            else:
                remaining = self.next_action_timeout_s

            if remaining <= 0.0:
                return await self._race_slot_a_and_b(
                    slot_a, user_content, frame_png=frame_png
                )

            try:
                kind, payload = await asyncio.wait_for(
                    slot_a.queue.get(),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                return await self._race_slot_a_and_b(
                    slot_a, user_content, frame_png=frame_png
                )

            if kind == "action":
                slot_a.last_action_at = time.monotonic()
                self.stream_stats["a_hits"] += 1
                self.last_response = slot_a.extractor.raw_text
                self.last_finish_reason = slot_a.finish_reason
                return payload

            self._commit_assistant_text(slot_a)
            await self._cancel_slot_async(slot_a)
            self._slot_a = None

        return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

    async def _race_slot_a_and_b(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
    ) -> Mapping[str, Any]:
        base_messages = HookHelpers.get_messages(self.coder)
        b_messages = list(base_messages)
        committed_text = slot_a.extractor.committed_text

        if committed_text:
            b_messages.append(
                slot_a.accumulator.build_message(content_override=committed_text)
            )

        b_messages.append({"role": "user", "content": user_content})
        slot_b = self._spawn_slot(
            "B",
            b_messages,
            user_content=user_content,
            user_committed=False,
            frame_png=frame_png,
        )
        self._slot_b = slot_b
        self.stream_stats["b_started"] += 1
        self.last_messages = b_messages

        wait_a = asyncio.create_task(slot_a.queue.get())
        wait_b = asyncio.create_task(slot_b.queue.get())

        try:
            while wait_a is not None or wait_b is not None:
                pending = [task for task in (wait_a, wait_b) if task is not None]
                done, _ = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )

                if wait_a is not None and wait_a in done:
                    kind_a, payload_a = wait_a.result()
                    wait_a = None

                    if kind_a == "action":
                        if wait_b is not None:
                            wait_b.cancel()
                            wait_b = None

                        await self._cancel_slot_async(slot_b)
                        self._slot_b = None
                        slot_a.last_action_at = time.monotonic()
                        self.stream_stats["b_cancelled"] += 1
                        self.stream_stats["a_hits"] += 1
                        self.last_response = slot_a.extractor.raw_text
                        self.last_finish_reason = slot_a.finish_reason
                        return payload_a

                    self._commit_assistant_text(slot_a)
                    await self._cancel_slot_async(slot_a)
                    self._slot_a = None

                    if slot_b is not None and not slot_b.cancelled:
                        self._promote_slot_b(slot_b)
                        slot_a = slot_b
                        slot_b = None

                if wait_b is not None and wait_b in done:
                    kind_b, payload_b = wait_b.result()
                    wait_b = None

                    if kind_b == "action":
                        if wait_a is not None:
                            wait_a.cancel()
                            wait_a = None

                        active_b = slot_b if slot_b is not None else self._slot_a

                        if self._slot_a is not None and self._slot_a is not active_b:
                            self._commit_assistant_text(self._slot_a)
                            await self._cancel_slot_async(self._slot_a)
                            self._slot_a = None

                        if active_b is not None and self._slot_a is not active_b:
                            self._promote_slot_b(active_b)

                        if active_b is not None:
                            active_b.last_action_at = time.monotonic()
                            self.last_response = active_b.extractor.raw_text
                            self.last_finish_reason = active_b.finish_reason

                        return payload_b

                    active_b = slot_b if slot_b is not None else self._slot_a

                    if active_b is not None:
                        await self._cancel_slot_async(active_b)

                    if active_b is self._slot_a:
                        self._slot_a = None

                    self._slot_b = None

                    if kind_b == "error" and self._slot_a is None:
                        raise payload_b

                    if self._slot_a is None:
                        break

        finally:
            for pending_task in (wait_a, wait_b):
                if pending_task is not None and not pending_task.done():
                    pending_task.cancel()

        return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

    async def _start_and_wait_slot_a(
        self,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
    ) -> Mapping[str, Any]:
        HookHelpers.append_message(
            self.coder,
            {"role": "user", "content": user_content},
            tag="cur",
            hash_key=("computer_step", str(self._session_steps), uuid.uuid4().hex),
        )
        base_messages = HookHelpers.get_messages(self.coder)
        last_error: Optional[BaseException] = None
        last_invalid_text = ""

        for attempt in range(self.max_attempts):
            attempt_messages = base_messages

            if attempt:
                attempt_messages = list(base_messages)

                if last_invalid_text:
                    attempt_messages.append(
                        {"role": "assistant", "content": last_invalid_text}
                    )

                attempt_messages.append(_retry_nudge_message())

            self.last_messages = attempt_messages
            slot_a = self._spawn_slot(
                "A",
                attempt_messages,
                user_content=user_content,
                user_committed=True,
                frame_png=frame_png,
            )
            self._slot_a = slot_a
            self._consecutive_prospective_hits = 0
            self.stream_stats["a_started"] += 1
            kind, payload = await slot_a.queue.get()

            if kind == "action":
                slot_a.last_action_at = time.monotonic()
                self.last_response = slot_a.extractor.raw_text
                self.last_finish_reason = slot_a.finish_reason
                return payload

            self.last_response = slot_a.extractor.raw_text
            self.last_finish_reason = slot_a.finish_reason
            await self._cancel_slot_async(slot_a)
            self._slot_a = None

            if kind == "error" and isinstance(payload, BaseException):
                last_error = payload
                continue

            last_invalid_text = slot_a.extractor.raw_text.strip()
            last_error = ValueError("Planner stream ended without a valid JSON action")

        if last_error is not None:
            if (
                isinstance(last_error, ValueError)
                and self.last_finish_reason
                and "finish_reason=" not in str(last_error)
            ):
                raise ValueError(
                    f"{last_error} (finish_reason={self.last_finish_reason})"
                ) from last_error

            raise last_error

        suffix = f" (finish_reason={self.last_finish_reason})" if self.last_finish_reason else ""
        raise ValueError(f"Planner returned an empty response{suffix}")

    def prefetch_next_action(
        self,
        state: GoalState,
        action: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Start a low/no-reasoning prospective Slot A while the current action executes."""

        if self._consecutive_prospective_hits >= 4:
            return False
        if not self._should_use_streaming():
            return False

        self._ensure_system_message()
        frame_png = state.frame.png if state.frame is not None else None

        async def _start() -> bool:
            if self._slot_a is not None:
                if not self._slot_a.done:
                    return False

                queued = list(self._slot_a.queue._queue)

                if any(kind == "action" for kind, _payload in queued):
                    return False

                self._commit_assistant_text(self._slot_a)
                await self._cancel_slot_async(self._slot_a)
                self._slot_a = None

            base_messages = HookHelpers.get_messages(self.coder)
            user_content = [
                {
                    "type": "text",
                    "text": (
                        f"Executing action now: {_compact_json(action or state.last_action or {})}\n"
                        "Predict the single most likely next inline JSON action or batch "
                        "to run immediately after this completes."
                    ),
                }
            ]
            prefetch_messages = list(base_messages) + [
                {"role": "user", "content": user_content}
            ]
            self._slot_a = self._spawn_slot(
                "A",
                prefetch_messages,
                user_content=user_content,
                user_committed=False,
                frame_png=frame_png,
                prospective=True,
            )
            self.stream_stats["a_started"] += 1
            self.stream_stats["a_prefetched"] += 1
            return True

        try:
            return bool(self._run_on_stream_loop(_start()))
        except Exception:
            return False

    def _spawn_slot(
        self,
        name: str,
        messages: list[dict[str, Any]],
        *,
        user_content: Optional[list[dict[str, Any]]] = None,
        user_committed: bool = False,
        frame_png: Optional[bytes] = None,
        prospective: bool = False,
    ) -> _StreamSlot:
        slot = _StreamSlot(
            name=name,
            queue=asyncio.Queue(),
            user_content=user_content,
            user_committed=user_committed,
            messages=messages,
            frame_png=frame_png,
            prospective=prospective,
        )
        slot.task = asyncio.create_task(self._produce_slot_stream(slot))
        return slot

    async def _produce_slot_stream(self, slot: _StreamSlot) -> None:
        try:
            stream = self._open_stream(slot.messages, prospective=slot.prospective)

            if inspect.isawaitable(stream):
                stream = await stream

            if hasattr(stream, "__aiter__"):
                async for item in stream:
                    await self._handle_stream_item(slot, item)
            elif stream is not None:
                for item in stream:
                    await self._handle_stream_item(slot, item)
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            slot.cancelled = True
            raise
        except Exception as exc:
            slot.error = exc
            await slot.queue.put(("error", exc))
        finally:
            if not slot.cancelled:
                for action in slot.extractor.flush():
                    await slot.queue.put(("action", action))

            slot.done = True
            await slot.queue.put(("end", None))

    async def _handle_stream_item(self, slot: _StreamSlot, item: Any) -> None:
        delta_text = ""
        raw_chunk = None

        if isinstance(item, tuple) and len(item) >= 2:
            delta_text = str(item[0] or "")
            raw_chunk = item[1]
        elif isinstance(item, str):
            delta_text = item
        elif item is not None:
            raw_chunk = item

        if raw_chunk is not None:
            content_delta, _reasoning_delta = slot.accumulator.feed(raw_chunk)

            if not delta_text:
                delta_text = content_delta

            if slot.accumulator.finish_reason:
                slot.finish_reason = slot.accumulator.finish_reason

        if not delta_text:
            return

        for action in slot.extractor.feed(delta_text):
            await slot.queue.put(("action", action))

    def _open_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        prospective: bool = False,
    ) -> Any:
        if self.stream_fn is not None:
            return self.stream_fn(messages)

        if getattr(self.coder, "main_model", None) is None:
            raise ValueError("LLM planner requires a vision-capable model")

        stream_kwargs: Dict[str, Any] = {}

        if prospective and self.prospective_reasoning_effort:
            stream_kwargs["reasoning_effort"] = self.prospective_reasoning_effort

        return HookHelpers.call_stream(
            self.coder,
            messages=messages,
            max_tokens=self.max_tokens,
            **stream_kwargs,
        )

    def _promote_slot_b(self, slot_b: _StreamSlot) -> None:
        if not slot_b.user_committed and slot_b.user_content is not None:
            HookHelpers.append_message(
                self.coder,
                {"role": "user", "content": slot_b.user_content},
                tag="cur",
                hash_key=("computer_step", str(self._session_steps), uuid.uuid4().hex),
            )
            slot_b.user_committed = True

        slot_b.name = "A"
        self._slot_a = slot_b
        self._slot_b = None
        self.stream_stats["b_promoted"] += 1

    def _commit_assistant_text(self, slot: _StreamSlot) -> None:
        if slot.assistant_committed:
            return

        text = slot.extractor.committed_text

        if text or slot.accumulator.reasoning_content or slot.accumulator.provider_specific_fields:
            HookHelpers.append_message(
                self.coder,
                slot.accumulator.build_message(content_override=text),
                tag="cur",
                hash_key=("computer_assistant", str(self._session_steps), uuid.uuid4().hex),
            )

        slot.assistant_committed = True

    async def _cancel_slot_async(self, slot: _StreamSlot) -> None:
        task = slot.task
        slot.cancelled = True

        if task is not None and not task.done():
            task.cancel()

            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def _trim_old_screenshots(self) -> int:
        """Chunk-trim older screenshots to ``keep_cached_images`` once ``max_cached_images`` is hit."""

        if self.max_cached_images <= 0:
            return 0

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")
        image_indices = [
            idx
            for idx, message in enumerate(cur_messages)
            if _message_has_image(message)
        ]

        if len(image_indices) < self.max_cached_images:
            return 0

        if self.keep_cached_images > 0:
            drop_indices = set(image_indices[: -self.keep_cached_images])
        else:
            drop_indices = set(image_indices)

        if not drop_indices:
            return 0

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        updated = [
            _strip_message_images(message) if idx in drop_indices else message
            for idx, message in enumerate(cur_messages)
        ]
        manager = ConversationService.get_manager(self.coder)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_cache()

        for message in updated:
            HookHelpers.append_message(
                self.coder,
                message,
                tag="cur",
                hash_key=("computer_trimmed", str(self._session_steps), uuid.uuid4().hex),
            )

        self.stream_stats["image_trims"] += 1
        return len(drop_indices)

    def _summary_prompt_with_goal(self) -> str:
        prompt = _compact_history_prompt()

        if self._goal_key is None:
            return prompt

        goal, success_criteria = self._goal_key
        header = (
            f"Original goal: {goal}\n"
            f"Success criteria: {success_criteria or '(infer from goal)'}\n\n"
        )
        return header + prompt

    def _start_background_summary(self) -> None:
        """Kick off history summarization on the idle background loop without blocking Slot A."""

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")

        if not cur_messages:
            return

        text_messages = [_text_only_message(message) for message in cur_messages]
        prompt = self._summary_prompt_with_goal()
        self._summary_cutoff = len(cur_messages)
        self.stream_stats["bg_compactions_started"] += 1

        def _run_summary() -> str:
            try:
                summary_text = self._summarize_history(text_messages, prompt)
            except Exception:
                summary_text = ""

            return summary_text or _fallback_summary(text_messages)

        async def _spawn() -> asyncio.Task:
            return asyncio.create_task(asyncio.to_thread(_run_summary))

        self._summary_task = self._run_on_stream_loop(_spawn())

    def _apply_completed_summary(self) -> bool:
        """Swap summarized prefix out of ``cur`` once the background summary completes."""

        task = self._summary_task

        if task is None or not task.done():
            return False

        self._summary_task = None
        cutoff = self._summary_cutoff
        self._summary_cutoff = 0

        try:
            summary_text = str(task.result() or "").strip()
        except Exception:
            return False

        if not summary_text:
            return False

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")
        prefix = [_strip_message_images(message) for message in cur_messages[:cutoff]] if cutoff > 0 else []
        tail = list(cur_messages[cutoff:]) if cutoff > 0 else []
        manager = ConversationService.get_manager(self.coder)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_cache()

        for message in prefix + tail:
            HookHelpers.append_message(
                self.coder,
                message,
                tag="cur",
                hash_key=("computer_compacted", str(self._session_steps), uuid.uuid4().hex),
            )

        remaining_user_turns = sum(
            1 for message in tail if message.get("role") == "user"
        )
        self._compaction_count += 1
        self._steps_since_compaction = remaining_user_turns + 1
        self._pending_summary = summary_text
        self.stream_stats["bg_compactions_applied"] += 1
        return True

    def _ensure_stream_loop(self) -> asyncio.AbstractEventLoop:
        if self._stream_loop is not None and not self._stream_loop.is_closed():
            return self._stream_loop

        ready = threading.Event()
        holder: dict[str, asyncio.AbstractEventLoop] = {}

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            holder["loop"] = loop
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()
        ready.wait()
        self._stream_thread = thread
        self._stream_loop = holder["loop"]
        return self._stream_loop

    def _run_on_stream_loop(self, coro: Any) -> Any:
        loop = self._ensure_stream_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result()

    def _ensure_system_message(self) -> None:
        if self._system_ready:
            return

        if not HookHelpers.get_messages(self.coder, tag="system"):
            coder_prompts = getattr(self.coder, "gpt_prompts", None)
            prompt = str(getattr(coder_prompts, "main_system", "") or "").strip() or _planner_system_prompt()
            prefix = getattr(getattr(self.coder, "main_model", None), "system_prompt_prefix", None)

            if prefix:
                prompt = f"{prefix}\n{prompt}"

            HookHelpers.append_message(
                self.coder,
                {"role": "system", "content": prompt},
                tag="system",
                hash_key=("computer", "system_prompt"),
                force=True,
            )

        self._system_ready = True

    def _should_compact(self) -> bool:
        if self._steps_since_compaction >= self.compaction_step_limit:
            return True

        if self.max_history_turns > 0:
            messages = HookHelpers.get_messages(self.coder, tag="cur")
            user_turns = sum(1 for message in messages if message.get("role") == "user")

            if user_turns >= self.max_history_turns:
                return True

        return False

    def _compact_history(self) -> bool:
        messages = HookHelpers.get_messages(self.coder, tag="cur")

        if not messages:
            return False

        text_messages = [_text_only_message(message) for message in messages]
        prompt = self._summary_prompt_with_goal()
        summary_text = ""
        try:
            summary_text = self._summarize_history(text_messages, prompt)
        except Exception:
            summary_text = ""

        if not summary_text:
            summary_text = _fallback_summary(text_messages)

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        stripped_messages = [_strip_message_images(message) for message in messages]
        manager = ConversationService.get_manager(self.coder)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_cache()

        for message in stripped_messages:
            HookHelpers.append_message(
                self.coder,
                message,
                tag="cur",
                hash_key=("computer_compacted", str(self._session_steps), uuid.uuid4().hex),
            )
        self._compaction_count += 1
        self._pending_summary = summary_text

        return True

    def _summarize_history(self, text_messages: list[dict[str, Any]], prompt: str) -> str:
        if self.summarize_fn is not None:
            raw = self.summarize_fn(
                [{"role": "system", "content": _planner_system_prompt()}]
                + text_messages
                + [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
            )

            if inspect.isawaitable(raw):
                raw = _run_sync(raw)

            if isinstance(raw, tuple):
                raw = raw[0]

            return str(raw or "").strip()

        if self.complete_fn is not None:
            raw = self.complete_fn(
                [{"role": "system", "content": _planner_system_prompt()}]
                + text_messages
                + [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
            )

            if inspect.isawaitable(raw):
                raw = _run_sync(raw)

            if isinstance(raw, tuple):
                raw = raw[0]

            return str(raw or "").strip()

        summarizer = getattr(self.coder, "summarizer", None)

        if summarizer is not None and hasattr(summarizer, "summarize_all_as_text"):
            text = _run_sync(
                summarizer.summarize_all_as_text(
                    list(text_messages),
                    prompt,
                    max_tokens=2000,
                    coder=self.coder,
                )
            )

            return str(text or "").strip()

        summary_messages = [
            {"role": "system", "content": _planner_system_prompt()},
            *text_messages,
            {"role": "user", "content": [{"type": "text", "text": prompt}]},
        ]
        raw = _run_sync(
            HookHelpers.call(
                self.coder,
                messages=summary_messages,
                max_tokens=2000,
            )
        )

        return str(raw or "").strip()

    def _complete(
        self, messages: list[dict[str, Any]], *, attempt: int = 0
    ) -> tuple[str, Any]:
        if self.complete_fn is not None:
            result = self.complete_fn(messages)

            if inspect.isawaitable(result):
                result = _run_sync(result)

            if isinstance(result, tuple) and len(result) >= 2:
                return str(result[0] or ""), result[1]

            if isinstance(result, tuple):
                return str(result[0] or ""), None

            return str(result or ""), None

        if getattr(self.coder, "main_model", None) is None:
            raise ValueError("LLM planner requires a vision-capable model")

        before_sent = getattr(self.coder, "total_tokens_sent", 0) or 0
        before_received = getattr(self.coder, "total_tokens_received", 0) or 0
        content, response = _run_sync(
            HookHelpers.call(
                self.coder,
                messages=messages,
                max_tokens=self.max_tokens,
                return_response=True,
            )
        )
        after_sent = getattr(self.coder, "total_tokens_sent", 0) or 0
        after_received = getattr(self.coder, "total_tokens_received", 0) or 0
        self.last_usage["input_tokens"] = self.last_usage.get("input_tokens", 0) + max(
            0, int(after_sent - before_sent)
        )
        self.last_usage["output_tokens"] = self.last_usage.get("output_tokens", 0) + max(
            0, int(after_received - before_received)
        )
        finish_reason = _extract_finish_reason(response)

        if finish_reason:
            self.last_finish_reason = finish_reason

        return str(content or ""), response


    async def _check_stale_action_valid(
        self, frame_png: bytes, action: Mapping[str, Any]
    ) -> bool:
        if self.stale_check_fn is None:
            return False

        try:
            result = self.stale_check_fn(frame_png, action)

            if inspect.isawaitable(result):
                result = await result

            return bool(result)
        except Exception:
            return False


def _build_step_content(
    state: GoalState,
    *,
    include_header: bool = True,
    prior_summary: Optional[str] = None,
) -> list[dict[str, Any]]:
    sections: list[str] = []

    if include_header:
        sections.extend(
            [
                f"Goal: {state.goal}",
                f"Success criteria: {state.success_criteria or '(infer from goal)'}",
                f"Step: {state.step}/{state.max_steps}",
            ]
        )

        if state.app:
            sections.append(f"App: {state.app}")

        if state.inputs is not None:
            sections.append(f"Inputs: {_compact_json(state.inputs)}")

        if prior_summary:
            sections.append(f"Prior progress summary:\n{prior_summary}")
        elif state.scratchpad:
            sections.append("Running action log:\n" + "\n".join(state.scratchpad))
    else:
        sections.append(f"Step: {state.step}/{state.max_steps}")
        sections.append(f"Goal reminder: {state.goal}")

        if state.success_criteria:
            sections.append(f"Success criteria: {state.success_criteria}")

        if prior_summary:
            sections.append(f"Prior progress summary:\n{prior_summary}")

    if state.last_action:
        sections.append(f"Last action: {_compact_json(state.last_action)}")

    if state.cursor_xy is not None:
        sections.append(
            f"Current cursor: ({int(round(state.cursor_xy[0]))}, "
            f"{int(round(state.cursor_xy[1]))}) (marked with a crosshair on the screenshot)"
        )

    if state.active_window:
        sections.append(f"Active window: {state.active_window}")

    if state.windows:
        sections.append(f"Visible windows: {', '.join(state.windows)}")

    if state.frame is not None:
        sections.append(
            f"Current screenshot: {state.frame.width}x{state.frame.height} "
            f"frame_id={state.frame.frame_id}"
        )

    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(sections)}]

    if state.frame is not None and state.frame.png:
        data_url = _encode_planner_frame(state.frame.png, state.cursor_xy)
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": data_url, "detail": "high"},
            }
        )

    if state.inspect_frame is not None and state.inspect_frame.png:
        inspect_label = state.inspect_label or (
            f"Zoomed inspection crop ({state.inspect_frame.width}x{state.inspect_frame.height})"
        )
        inspect_png = state.inspect_frame.png

        if state.cursor_xy is not None:
            rel_x = state.cursor_xy[0] - state.inspect_frame.origin_x
            rel_y = state.cursor_xy[1] - state.inspect_frame.origin_y

            if 0 <= rel_x < state.inspect_frame.width and 0 <= rel_y < state.inspect_frame.height:
                inspect_png = _annotate_cursor_png(inspect_png, (rel_x, rel_y))

        inspect_url = "data:image/png;base64," + base64.b64encode(inspect_png).decode("ascii")
        content.append({"type": "text", "text": inspect_label})
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": inspect_url, "detail": "high"},
            }
        )

    return content


def _text_only_content(content: Any) -> str:
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []

        for item in content:
            if isinstance(item, Mapping):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image_url":
                    parts.append("[screenshot omitted]")
                else:
                    parts.append(_compact_json(item))
            else:
                parts.append(str(item))

        return "\n".join(part for part in parts if part)

    return str(content or "")


def _text_only_message(message: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": message.get("role", "user"),
        "content": _text_only_content(message.get("content", "")),
    }


def _fallback_summary(text_messages: list[dict[str, Any]]) -> str:
    lines = []

    for message in text_messages[-8:]:
        content = str(message.get("content", "")).strip()

        if len(content) > 180:
            content = content[:177] + "..."

        if content:
            lines.append(f"- {message.get('role', 'user')}: {content}")

    return "\n".join(lines) if lines else "- Previous steps completed."




def _frame_change_score(prev_png: Optional[bytes], next_png: Optional[bytes]) -> float:
    """Return mean absolute RGB diff (0-255) on 64x64 thumbnails of two PNG frames."""

    if not prev_png or not next_png or prev_png == next_png:
        return 0.0

    import io

    from PIL import Image, ImageChops, ImageStat

    try:
        prev_img = Image.open(io.BytesIO(prev_png)).convert("RGB").resize((64, 64))
        next_img = Image.open(io.BytesIO(next_png)).convert("RGB").resize((64, 64))
        diff = ImageChops.difference(prev_img, next_img)
        stat = ImageStat.Stat(diff)
        return sum(stat.mean) / len(stat.mean)
    except Exception:
        return 0.0


def _message_has_image(message: Mapping[str, Any]) -> bool:
    content = message.get("content")

    if not isinstance(content, list):
        return False

    return any(
        isinstance(part, Mapping) and part.get("type") == "image_url"
        for part in content
    )


def _strip_message_images(message: Mapping[str, Any]) -> dict[str, Any]:
    content = message.get("content")

    if not isinstance(content, list):
        return dict(message)

    new_parts = []

    for part in content:
        if isinstance(part, Mapping) and part.get("type") == "image_url":
            new_parts.append({"type": "text", "text": "[screenshot omitted]"})
        else:
            new_parts.append(part)

    return {"role": message.get("role", "user"), "content": new_parts}
