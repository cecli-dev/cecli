"""Streaming A/B planner engine extracted from ``planner.coder``."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from cecli.helpers.computer_use.planner.content import (
    build_step_content,
    retry_nudge_message,
)
from cecli.helpers.computer_use.planner.parsing import (
    compact_json,
    normalize_action_object,
)
from cecli.helpers.computer_use.types import GoalState
from cecli.helpers.streaming import StreamResponseAccumulator
from cecli.hooks.helpers import HookHelpers
from cecli.utils import IncrementalJsonExtractor

ACTIONS_TOOL_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "actions",
        "description": (
            "Dispatch one or more desktop GUI actions (single action or batch of up to 5 "
            "deterministic actions)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "description": "Ordered list of 1-5 action objects to execute.",
                    "items": {"type": "object"},
                }
            },
            "required": ["actions"],
        },
    },
}


@dataclass
class _StreamSlot:
    """State for one active streaming planner generation (slot A or B)."""

    name: str
    queue: asyncio.Queue
    extractor: IncrementalJsonExtractor = field(
        default_factory=lambda: IncrementalJsonExtractor(normalizer=normalize_action_object)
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
    prospective_action: Optional[str] = None
    accumulator: StreamResponseAccumulator = field(default_factory=StreamResponseAccumulator)
    input_tokens: int = 0
    output_tokens: int = 0
    usage_recorded: bool = False
    started_at: Optional[float] = None
    first_token_at: Optional[float] = None
    first_action_at: Optional[float] = None
    ended_at: Optional[float] = None


class StreamingPlannerMixin:
    """A/B dual-queue streaming generation engine for ``ComputerCoderPlanner``."""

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

            if self._critic_task is not None and not self._critic_task.done():
                self._critic_task.cancel()

            self._critic_task = None
            self._critic_task_meta = None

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

    def _next_action_streaming(self, state: GoalState) -> Mapping[str, Any]:
        """Run streaming A/B dual-queue planning and dispatch complete JSON immediately."""

        self._ensure_system_message()
        goal_key = (state.goal, state.success_criteria)
        goal_changed = self._goal_key != goal_key
        self._goal_key = goal_key
        self._session_steps += 1
        self._steps_since_compaction += 1
        self.last_reasoning = ""

        frame_png = state.frame.png if state.frame is not None else None

        harvest_summary = getattr(self, "_harvest_background_summary", None)

        if callable(harvest_summary):
            harvest_summary()

        self._record_window_state(state)
        self._trim_old_screenshots()

        prior_cur = HookHelpers.get_messages(self.coder, tag="cur")
        pending_summary = self._pending_summary
        self._pending_summary = None
        include_header = goal_changed or pending_summary is not None or not prior_cur
        user_content = build_step_content(
            state,
            include_header=include_header,
            prior_summary=pending_summary,
            clear_reminder=self._clear_history_reminder(),
            critic_note=self._consume_critic_note(),
        )

        self._start_background_critic(state)
        action = self._run_on_stream_loop(
            self._next_action_streaming_async(
                user_content,
                frame_png=frame_png,
                last_action=state.last_action,
            )
        )
        self._drain_stream_usage()
        maybe_summarize = getattr(self, "_maybe_start_background_summary", None)

        if callable(maybe_summarize):
            maybe_summarize()

        return action

    def _apply_completed_critic(self) -> bool:
        """Harvest a finished background critic task into ``_pending_critic``."""

        task = self._critic_task

        if (
            getattr(self, "_deferred_clear", False)
            or getattr(self, "_ready_summary", None) is not None
            or (getattr(self, "_summary_task", None) is not None and self._summary_task.done())
        ) and getattr(self, "_last_emitted_type", None) != "done":
            harvest_fn = getattr(self, "_harvest_background_summary", None)

            if callable(harvest_fn):
                harvest_fn()

            swap_fn = getattr(self, "_swap_ready_summary", None)

            if callable(swap_fn) and swap_fn(count_stat=False):
                self._deferred_clear = False
                self._persist_window_state()
                self.finish_stream()
                self._steps_since_compaction = 0
                self.stream_stats["bg_compactions_applied"] += 1

        if task is None or not task.done():
            return False

        self._critic_task = None
        meta = getattr(self, "_critic_task_meta", None)
        self._critic_task_meta = None

        try:
            raw = task.result()
        except (asyncio.CancelledError, Exception):
            return False

        from dataclasses import replace as _replace

        from cecli.helpers.computer_use.planner.critic import parse_critic_response

        feedback = parse_critic_response(raw)

        if meta is not None:
            feedback = _replace(
                feedback,
                observed_step=meta[0],
                observed_window=meta[1],
                observed_ts=meta[2],
            )
        self.last_critic = feedback

        if not feedback.has_signal():
            return False

        self.stream_stats["critic_warnings"] += 1
        self._pending_critic = feedback

        if (
            feedback.clear
            and not feedback.done
            and getattr(self, "_last_emitted_type", None) != "done"
            and self.can_clear_history()
        ):
            harvest_fn = getattr(self, "_harvest_background_summary", None)

            if callable(harvest_fn):
                harvest_fn()

            swap_fn = getattr(self, "_swap_ready_summary", None)

            if callable(swap_fn) and swap_fn(count_stat=False):
                self._deferred_clear = False
                self._persist_window_state()
                self.finish_stream()
                self._steps_since_compaction = 0
                self.stream_stats["bg_compactions_applied"] += 1
            else:
                self._deferred_clear = True

                if getattr(self, "_summary_task", None) is None:
                    start_fn = getattr(self, "_start_background_summary", None)

                    if callable(start_fn):
                        start_fn()

        return True

    def _start_background_critic(self, state: GoalState) -> None:
        """Spawn a background critic task on the stream loop when warranted."""

        if (
            not getattr(self, "enable_background_critic", True)
            or self.critic_fn is None
            or self._critic_task is not None
        ):
            return

        from cecli.helpers.computer_use.planner.critic import should_run_critic

        should_run = should_run_critic(
            state,
            last_active_window=self._last_critic_window,
            steps_since_clear=self._steps_since_compaction,
            clear_threshold=self.compaction_step_limit,
        )

        if state.active_window is not None:
            self._last_critic_window = state.active_window

        if not should_run:
            return

        loop = self._ensure_stream_loop()
        critic_fn = self.critic_fn
        last_action = state.last_action or {}
        urgent = (
            last_action.get("action") == "note"
            or bool(last_action.get("screen_unchanged"))
            or last_action.get("status")
            in (
                "error",
                "timeout",
                "failed",
            )
        )
        min_interval = int(getattr(self, "critic_min_interval_steps", 0) or 0)
        last_step = getattr(self, "_last_critic_step", None)

        if not urgent and min_interval > 0 and last_step is not None:
            if (state.step - last_step) < min_interval:
                return

        self._last_critic_step = state.step
        self.stream_stats["critic_runs"] += 1

        async def _run() -> Any:
            result = await asyncio.to_thread(critic_fn, state)

            if asyncio.iscoroutine(result):
                return await result

            return result

        from datetime import datetime as _datetime

        self._critic_task_meta = (
            state.step,
            state.active_window,
            _datetime.now().strftime("%H:%M:%S"),
        )
        self._critic_task = asyncio.run_coroutine_threadsafe(_run(), loop)

    async def _next_action_streaming_async(
        self,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
        last_action: Optional[Mapping[str, Any]] = None,
    ) -> Mapping[str, Any]:
        if self._slot_a is None:
            return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

        slot_a = self._slot_a

        if _is_scroll_last_action(self, last_action):
            return await self._retire_slot_a_and_restart(slot_a, user_content, frame_png=frame_png)

        if (
            self.screen_change_threshold > 0
            and _frame_change_score(slot_a.frame_png, frame_png) >= self.screen_change_threshold
        ):
            salvaged = await self._try_salvage_stale_slot_a(slot_a, frame_png)

            if salvaged is not None:
                return salvaged

            if self.stale_check_fn is not None and frame_png and slot_a.queue.empty():
                return await self._race_stale_slot_a_and_b(
                    slot_a,
                    user_content,
                    frame_png=frame_png,
                )

            self.stream_stats["a_stale_screen_change"] = (
                self.stream_stats.get("a_stale_screen_change", 0) + 1
            )
            return await self._retire_slot_a_and_restart(
                slot_a,
                user_content,
                frame_png=frame_png,
                stat_key="a_stale_cancelled",
            )

        if not slot_a.queue.empty():
            kind, payload = slot_a.queue.get_nowait()

            if kind == "action":
                if self._is_stuck_repeat(last_action, payload):
                    self.stream_stats["a_stale_stuck_repeat"] = (
                        self.stream_stats.get("a_stale_stuck_repeat", 0) + 1
                    )
                    return await self._retire_slot_a_and_restart(
                        slot_a,
                        user_content,
                        frame_png=frame_png,
                        stat_key="a_stale_cancelled",
                    )

                return self._record_slot_a_hit(slot_a, payload)

            return await self._retire_slot_a_and_restart(slot_a, user_content, frame_png=frame_png)

        trailing_chars = len(slot_a.extractor.raw_text) - slot_a.extractor.last_object_end

        if (
            self.max_thought_chars_before_b > 0
            and trailing_chars >= self.max_thought_chars_before_b
        ):
            self.stream_stats["a_thought_bursts"] += 1

            return await self._race_slot_a_and_b(slot_a, user_content, frame_png=frame_png)

        remaining = self._slot_a_remaining_timeout(slot_a)

        if remaining <= 0.0:
            return await self._race_slot_a_and_b(slot_a, user_content, frame_png=frame_png)

        try:
            kind, payload = await asyncio.wait_for(
                slot_a.queue.get(),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            return await self._race_slot_a_and_b(slot_a, user_content, frame_png=frame_png)

        if kind == "action":
            if self._is_stuck_repeat(last_action, payload):
                self.stream_stats["a_stale_stuck_repeat"] = (
                    self.stream_stats.get("a_stale_stuck_repeat", 0) + 1
                )
                return await self._retire_slot_a_and_restart(
                    slot_a,
                    user_content,
                    frame_png=frame_png,
                    stat_key="a_stale_cancelled",
                )

            return self._record_slot_a_hit(slot_a, payload, count_prospective=False)

        return await self._retire_slot_a_and_restart(slot_a, user_content, frame_png=frame_png)

    async def _race_slot_a_and_b(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
    ) -> Mapping[str, Any]:
        if not getattr(self, "enable_slot_b_race", False):
            kind, payload = await slot_a.queue.get()

            if kind == "action":
                return self._record_slot_a_hit(slot_a, payload, count_prospective=False)

            return await self._retire_slot_a_and_restart(slot_a, user_content, frame_png=frame_png)

        slot_b = self._spawn_race_slot_b(slot_a, user_content, frame_png)

        wait_a = asyncio.create_task(slot_a.queue.get())
        wait_b = asyncio.create_task(slot_b.queue.get())

        try:
            while wait_a is not None or wait_b is not None:
                pending = [task for task in (wait_a, wait_b) if task is not None]
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)

                if wait_a is not None and wait_a in done:
                    kind_a, payload_a = wait_a.result()
                    wait_a = None
                    (
                        is_action,
                        payload_a,
                        slot_a,
                        slot_b,
                        wait_b,
                    ) = await self._handle_race_slot_a_result(
                        slot_a, kind_a, payload_a, slot_b, wait_b
                    )

                    if is_action:
                        return payload_a

                if wait_b is not None and wait_b in done:
                    kind_b, payload_b = wait_b.result()
                    wait_b = None
                    (
                        is_action,
                        payload_b,
                        slot_a,
                        slot_b,
                        wait_a,
                        should_break,
                    ) = await self._handle_race_slot_b_result(
                        kind_b, payload_b, slot_a, slot_b, wait_a
                    )

                    if is_action:
                        return payload_b

                    if should_break:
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
                    attempt_messages.append({"role": "assistant", "content": last_invalid_text})

                attempt_messages.append(retry_nudge_message())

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
                self.last_reasoning = slot_a.accumulator.reasoning_content
                self._last_emitted_sig = compact_json(payload)
                self._last_emitted_type = str(payload.get("type") or "").lower()
                self._last_emitted_is_scroll = _is_scroll_action_payload(payload)

                if self._last_emitted_is_scroll:
                    self._commit_assistant_text(slot_a)
                    await self._cancel_slot_async(slot_a)
                    self._slot_a = None
                return payload

            self.last_response = slot_a.extractor.raw_text
            self.last_finish_reason = slot_a.finish_reason
            self.last_reasoning = slot_a.accumulator.reasoning_content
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
                        f"Executing action now: {compact_json(action or state.last_action or {})}\n"
                        "Predict the single most likely next inline JSON action or batch "
                        "to run immediately after this completes."
                    ),
                }
            ]
            prefetch_messages = list(base_messages) + [{"role": "user", "content": user_content}]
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
        prospective_action: Optional[str] = None,
    ) -> _StreamSlot:
        slot = _StreamSlot(
            name=name,
            queue=asyncio.Queue(),
            user_content=user_content,
            user_committed=user_committed,
            messages=messages,
            frame_png=frame_png,
            prospective=prospective,
            prospective_action=prospective_action,
        )
        slot.task = asyncio.create_task(self._produce_slot_stream(slot))
        return slot

    async def _produce_slot_stream(self, slot: _StreamSlot) -> None:
        try:
            slot.started_at = time.monotonic()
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
                    for item in _expand_streamed_action(action):
                        await slot.queue.put(("action", item))

            slot.ended_at = time.monotonic()
            slot.done = True
            self._record_slot_timing(slot)
            self._record_slot_usage(slot)
            await slot.queue.put(("end", None))

    def _record_slot_timing(self, slot: _StreamSlot) -> None:
        if slot.started_at is None:
            return

        ended = slot.ended_at if slot.ended_at is not None else time.monotonic()
        ttft_ms: Optional[float] = None
        decode_ms: Optional[float] = None
        first_action_ms: Optional[float] = None

        if slot.first_token_at is not None:
            ttft_ms = round(max(0.0, (slot.first_token_at - slot.started_at) * 1000.0), 2)
            decode_ms = round(max(0.0, (ended - slot.first_token_at) * 1000.0), 2)

        if slot.first_action_at is not None:
            first_action_ms = round(max(0.0, (slot.first_action_at - slot.started_at) * 1000.0), 2)

        self.last_stream_timing = {
            "ttft_ms": ttft_ms,
            "first_action_ms": first_action_ms,
            "decode_ms": decode_ms,
        }

    def _record_slot_usage(self, slot: _StreamSlot) -> None:
        if slot.usage_recorded:
            return

        inp, out = _extract_usage_tokens(slot.accumulator.last_usage_chunk)

        if inp or out:
            slot.input_tokens = inp
            slot.output_tokens = out
            slot.usage_recorded = True
            pending = getattr(self, "_unreported_stream_usage", None)

            if not isinstance(pending, dict):
                pending = {"input_tokens": 0, "output_tokens": 0}
                self._unreported_stream_usage = pending

            pending["input_tokens"] = pending.get("input_tokens", 0) + inp
            pending["output_tokens"] = pending.get("output_tokens", 0) + out
        elif slot.done:
            slot.usage_recorded = True

    def _drain_stream_usage(self) -> None:
        slot_a = getattr(self, "_slot_a", None)

        if slot_a is not None and not slot_a.usage_recorded:
            self._record_slot_usage(slot_a)

        pending = getattr(self, "_unreported_stream_usage", None)

        if not isinstance(pending, dict):
            return

        inp = int(pending.get("input_tokens", 0) or 0)
        out = int(pending.get("output_tokens", 0) or 0)

        if inp or out:
            self.last_usage["input_tokens"] = self.last_usage.get("input_tokens", 0) + inp
            self.last_usage["output_tokens"] = self.last_usage.get("output_tokens", 0) + out
            pending["input_tokens"] = 0
            pending["output_tokens"] = 0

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
            tool_args_delta = _extract_tool_call_arguments(raw_chunk)

            if tool_args_delta:
                delta_text = f"{delta_text}{tool_args_delta}" if delta_text else tool_args_delta

            if slot.accumulator.finish_reason:
                slot.finish_reason = slot.accumulator.finish_reason

        if slot.first_token_at is None and (
            delta_text or (raw_chunk is not None and _reasoning_delta)
        ):
            slot.first_token_at = time.monotonic()

        if not delta_text:
            return

        callback = getattr(self, "on_target_streamed", None)
        can_prefetch = callable(callback) and bool(getattr(slot, "frame_png", None))
        prefetched_candidates: list[str] = []
        emitted_count = int(getattr(slot, "_emitted_action_count", 0) or 0)

        for action in slot.extractor.feed(delta_text):
            for item in _expand_streamed_action(action):
                if emitted_count == 0 and can_prefetch and isinstance(item, Mapping):
                    item_type = str(item.get("type") or "").strip().lower()
                    item_target = item.get("target") or item.get("description")

                    if item_type in ("move", "hover", "click", "drag", "scroll") and isinstance(
                        item_target, str
                    ):
                        cleaned_target = item_target.strip()

                        if cleaned_target:
                            prefetched_candidates.append(cleaned_target)

                if slot.first_action_at is None:
                    slot.first_action_at = time.monotonic()

                emitted_count += 1
                await slot.queue.put(("action", item))

        slot._emitted_action_count = emitted_count

        if can_prefetch:
            if emitted_count == 0:
                partial_target = slot.extractor.peek_closed_target()

                if partial_target:
                    prefetched_candidates.append(partial_target)

            if prefetched_candidates:
                seen = getattr(slot, "_prefetched_targets", None)

                if seen is None:
                    seen = set()
                    slot._prefetched_targets = seen

                for target in prefetched_candidates:
                    if target in seen:
                        continue

                    seen.add(target)

                    try:
                        callback(target, slot.frame_png)
                    except Exception:
                        pass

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

        if getattr(self, "use_actions_tool", False):
            stream_kwargs["tools"] = [ACTIONS_TOOL_SCHEMA]
            stream_kwargs["tool_choice"] = "auto"

        effort = (
            self.prospective_reasoning_effort
            if prospective and self.prospective_reasoning_effort
            else getattr(self, "reasoning_effort", None)
        )
        if effort:
            builder = getattr(self.coder.main_model, "build_reasoning_kwargs", None)
            if callable(builder):
                stream_kwargs.update(builder(effort))
            else:
                stream_kwargs["reasoning_effort"] = effort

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
                await asyncio.wait_for(task, timeout=2.0)
            except (asyncio.CancelledError, Exception):
                pass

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

    async def _check_stale_action_valid(self, frame_png: bytes, action: Mapping[str, Any]) -> bool:
        if self.stale_check_fn is None:
            return False

        try:
            result = self.stale_check_fn(frame_png, action)

            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=5.0)

            return bool(result)
        except Exception:
            return False

    async def _try_salvage_stale_slot_a(
        self, slot_a: _StreamSlot, frame_png: Optional[bytes]
    ) -> Optional[Mapping[str, Any]]:
        if slot_a.queue.empty():
            return None

        if self.stale_check_fn is None:
            try:
                peek_kind, peek_payload = slot_a.queue._queue[0]
            except Exception:
                return None

            if (
                peek_kind == "action"
                and isinstance(peek_payload, Mapping)
                and str(peek_payload.get("type") or "").lower()
                in ("key", "type_text", "wait", "note", "msg", "message")
            ):
                _, payload = slot_a.queue.get_nowait()
                return self._record_slot_a_hit(slot_a, payload, stale_frame_png=frame_png)

            return None

        if not frame_png:
            return None

        kind, payload = slot_a.queue.get_nowait()

        if kind == "action" and await self._check_stale_action_valid(frame_png, payload):
            return self._record_slot_a_hit(slot_a, payload, stale_frame_png=frame_png)

        return None

    async def _race_stale_slot_a_and_b(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        *,
        frame_png: bytes,
    ) -> Mapping[str, Any]:
        slot_b = self._spawn_race_slot_b(slot_a, user_content, frame_png)
        wait_a: Optional[asyncio.Task] = asyncio.create_task(slot_a.queue.get())
        wait_b: Optional[asyncio.Task] = asyncio.create_task(slot_b.queue.get())
        a_is_stale = True

        try:
            while wait_a is not None or wait_b is not None:
                pending = [task for task in (wait_a, wait_b) if task is not None]
                done, _ = await asyncio.wait(
                    pending,
                    timeout=max(5.0, self.next_action_timeout_s),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not done:
                    await self._cancel_slot_async(slot_a)
                    self._slot_a = None

                    if slot_b is not None:
                        await self._cancel_slot_async(slot_b)
                        self._slot_b = None

                    break

                if wait_a is not None and wait_a in done:
                    kind_a, payload_a = wait_a.result()
                    wait_a = None

                    if kind_a == "action" and not a_is_stale:
                        return self._record_slot_a_hit(slot_a, payload_a, count_prospective=False)

                    if kind_a == "action" and await self._check_stale_action_valid(
                        frame_png, payload_a
                    ):
                        if wait_b is not None:
                            wait_b.cancel()
                            wait_b = None

                        await self._cancel_slot_async(slot_b)
                        self._slot_b = None
                        self.stream_stats["b_cancelled"] += 1
                        return self._record_slot_a_hit(slot_a, payload_a, stale_frame_png=frame_png)

                    self._commit_assistant_text(slot_a)
                    await self._cancel_slot_async(slot_a)
                    self._slot_a = None
                    self.stream_stats["a_stale_cancelled"] += 1
                    self.stream_stats["a_stale_race_lost"] = (
                        self.stream_stats.get("a_stale_race_lost", 0) + 1
                    )

                    if slot_b is not None and not slot_b.cancelled:
                        self._promote_slot_b(slot_b)
                        slot_a = slot_b
                        slot_b = None
                        wait_a = wait_b
                        wait_b = None
                        a_is_stale = False
                        continue

                if wait_b is not None and wait_b in done:
                    kind_b, payload_b = wait_b.result()
                    wait_b = None

                    if kind_b == "action":
                        if wait_a is not None:
                            wait_a.cancel()
                            wait_a = None

                        self._commit_assistant_text(slot_a)
                        await self._cancel_slot_async(slot_a)
                        self._slot_a = None
                        self.stream_stats["a_stale_cancelled"] += 1
                        self.stream_stats["a_stale_race_lost"] = (
                            self.stream_stats.get("a_stale_race_lost", 0) + 1
                        )
                        self._promote_slot_b(slot_b)
                        slot_b.last_action_at = time.monotonic()
                        self.last_response = slot_b.extractor.raw_text
                        self.last_finish_reason = slot_b.finish_reason
                        self.last_reasoning = slot_b.accumulator.reasoning_content
                        return payload_b

                    await self._cancel_slot_async(slot_b)
                    self._slot_b = None
                    slot_b = None
                    self.stream_stats["b_cancelled"] += 1
        finally:
            for task in (wait_a, wait_b):
                if task is not None and not task.done():
                    task.cancel()

        return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

    def peek_queued_actions(self) -> list[Mapping[str, Any]]:
        """Return remaining queued action payloads in Slot A without consuming them."""

        slot_a = self._slot_a

        if slot_a is None or slot_a.queue.empty():
            return []

        try:
            items = list(slot_a.queue._queue)
        except Exception:
            return []

        return [
            payload for kind, payload in items if kind == "action" and isinstance(payload, Mapping)
        ]

    def start_lookahead(
        self,
        state: GoalState,
        *,
        executing_action: Mapping[str, Any],
        queued_actions: Optional[list[Mapping[str, Any]]] = None,
    ) -> bool:
        """Spawn a prospective Slot A conditioned on the current action chain."""

        if not getattr(self, "lookahead_after_first_action", False):
            return False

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
            lines = [f"Executing action now: {compact_json(executing_action)}"]

            if queued_actions:
                lines.append("Queued actions about to execute in order:")

                for item in queued_actions:
                    lines.append(f"- {compact_json(item)}")

            lines.append(
                "Look ahead and predict the next inline JSON action or batch "
                "to run immediately after this sequence completes."
            )
            user_content = [{"type": "text", "text": "\n".join(lines)}]
            prefetch_messages = list(base_messages) + [{"role": "user", "content": user_content}]
            self._slot_a = self._spawn_slot(
                "A",
                prefetch_messages,
                user_content=user_content,
                user_committed=False,
                frame_png=frame_png,
                prospective=True,
                prospective_action=str(executing_action.get("type") or "") or None,
            )
            self.stream_stats["a_started"] += 1
            self.stream_stats["a_prefetched"] += 1
            return True

        try:
            return bool(self._run_on_stream_loop(_start()))
        except Exception:
            return False

    def check_lookahead_frame(
        self,
        next_png: Optional[bytes],
        *,
        cursor_xy: Optional[tuple[float, float]] = None,
        frame_size: Optional[tuple[int, int]] = None,
    ) -> bool:
        """Cancel an active lookahead Slot A when frame/ROI diff exceeds threshold."""

        slot_a = self._slot_a

        if slot_a is None or not slot_a.prospective or not slot_a.frame_png or not next_png:
            return False

        diff_threshold = float(getattr(self, "lookahead_diff_threshold", 0.0))
        roi_threshold = float(getattr(self, "lookahead_roi_threshold", 0.0))
        roi_radius = int(getattr(self, "lookahead_roi_radius_px", 120))
        global_diff = _frame_change_score(slot_a.frame_png, next_png)
        exceeded = diff_threshold > 0 and global_diff >= diff_threshold
        roi_diff: Optional[float] = None
        trigger = "global_diff" if exceeded else None

        if not exceeded and roi_threshold > 0 and cursor_xy is not None:
            roi_diff = _roi_frame_change_score(
                slot_a.frame_png,
                next_png,
                cursor_xy,
                frame_size=frame_size,
                radius_px=roi_radius,
            )
            exceeded = roi_diff >= roi_threshold

            if exceeded:
                trigger = "roi_diff"

        if not exceeded:
            return False

        async def _cancel() -> None:
            if self._slot_a is slot_a:
                await self._cancel_slot_async(slot_a)
                self._slot_a = None

        try:
            self._run_on_stream_loop(_cancel())
        except Exception:
            return False

        self.last_lookahead_cancel = {
            "trigger": trigger,
            "action_type": slot_a.prospective_action,
            "global_diff": round(global_diff, 2),
            "diff_threshold": diff_threshold,
            "roi_diff": round(roi_diff, 2) if roi_diff is not None else None,
            "roi_threshold": roi_threshold,
            "roi_radius_px": roi_radius,
        }
        self.stream_stats["a_stale_cancelled"] += 1
        self.stream_stats["a_stale_diff"] = self.stream_stats.get("a_stale_diff", 0) + 1
        self.stream_stats["lookahead_cancelled_diff"] = (
            self.stream_stats.get("lookahead_cancelled_diff", 0) + 1
        )
        return True

    def has_queued_deterministic_action(self) -> bool:
        """Return True when Slot A already has a queued key/type_text/wait action."""

        slot_a = self._slot_a

        if slot_a is None or slot_a.queue.empty():
            return False

        try:
            kind, payload = slot_a.queue._queue[0]
        except Exception:
            return False

        return (
            kind == "action"
            and isinstance(payload, Mapping)
            and str(payload.get("type") or "").lower() in ("key", "type_text", "wait")
        )

    def discard_queued_actions(self, *, reason: str = "step_failed") -> bool:
        """Cancel Slot A when queued actions remain after an error or failed copy."""

        slot_a = self._slot_a

        if slot_a is None or slot_a.queue.empty():
            return False

        async def _cancel() -> None:
            if self._slot_a is slot_a:
                await self._cancel_slot_async(slot_a)
                self._slot_a = None

        try:
            self._run_on_stream_loop(_cancel())
        except Exception:
            return False

        self.stream_stats["a_stale_cancelled"] += 1
        self.stream_stats["a_stale_discarded"] = self.stream_stats.get("a_stale_discarded", 0) + 1
        self.last_lookahead_cancel = {
            "trigger": reason,
            "action_type": slot_a.prospective_action,
        }
        return True

    def _record_slot_a_hit(
        self,
        slot_a: _StreamSlot,
        payload: Mapping[str, Any],
        *,
        stale_frame_png: Optional[bytes] = None,
        count_prospective: bool = True,
    ) -> Mapping[str, Any]:
        slot_a.last_action_at = time.monotonic()

        if stale_frame_png is not None:
            slot_a.frame_png = stale_frame_png
            self.stream_stats["a_hits"] += 1
            self.stream_stats["a_salvaged"] += 1
        else:
            self.stream_stats["a_hits"] += 1

        if slot_a.prospective:
            if getattr(self, "lookahead_after_first_action", False):
                self.stream_stats["lookahead_hits"] = self.stream_stats.get("lookahead_hits", 0) + 1

            self._consecutive_prospective_hits += 1

        self._last_emitted_sig = compact_json(payload)
        self._last_emitted_type = str(payload.get("type") or "").lower()
        self.last_response = slot_a.extractor.raw_text
        self.last_finish_reason = slot_a.finish_reason
        self.last_reasoning = slot_a.accumulator.reasoning_content

        return payload

    def _is_stuck_repeat(
        self,
        last_action: Optional[Mapping[str, Any]],
        payload: Mapping[str, Any],
    ) -> bool:
        """Return True when Stream A repeats the exact last action after a no-op/skipped wait."""

        last_sig = getattr(self, "_last_emitted_sig", None)

        if not last_sig or compact_json(payload) != last_sig:
            return False

        last_action = last_action or {}
        message = str(last_action.get("message") or "").lower()

        return bool(
            last_action.get("screen_unchanged")
            or last_action.get("skipped")
            or "skipped redundant wait" in message
        )

    async def _retire_slot_a_and_restart(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
        stat_key: Optional[str] = None,
    ) -> Mapping[str, Any]:
        self._commit_assistant_text(slot_a)
        await self._cancel_slot_async(slot_a)
        self._slot_a = None

        if stat_key is not None:
            self.stream_stats[stat_key] += 1

        return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

    def _slot_a_remaining_timeout(self, slot_a: _StreamSlot) -> float:
        if slot_a.last_action_at is not None:
            elapsed = time.monotonic() - slot_a.last_action_at

            return max(0.0, self.next_action_timeout_s - elapsed)

        return self.next_action_timeout_s

    def _spawn_race_slot_b(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        frame_png: Optional[bytes],
    ) -> _StreamSlot:
        base_messages = HookHelpers.get_messages(self.coder)
        b_messages = list(base_messages)
        committed_text = slot_a.extractor.committed_text

        if committed_text:
            b_messages.append(slot_a.accumulator.build_message(content_override=committed_text))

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

        return slot_b

    async def _handle_race_slot_a_result(
        self,
        slot_a: _StreamSlot,
        kind_a: Any,
        payload_a: Any,
        slot_b: Optional[_StreamSlot],
        wait_b: Optional[asyncio.Task],
    ) -> tuple[bool, Any, _StreamSlot, Optional[_StreamSlot], Optional[asyncio.Task]]:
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
            self.last_reasoning = slot_a.accumulator.reasoning_content

            return True, payload_a, slot_a, slot_b, wait_b

        self._commit_assistant_text(slot_a)
        await self._cancel_slot_async(slot_a)
        self._slot_a = None

        if slot_b is not None and not slot_b.cancelled:
            self._promote_slot_b(slot_b)
            slot_a = slot_b
            slot_b = None

        return False, payload_a, slot_a, slot_b, wait_b

    async def _handle_race_slot_b_result(
        self,
        kind_b: Any,
        payload_b: Any,
        slot_a: _StreamSlot,
        slot_b: Optional[_StreamSlot],
        wait_a: Optional[asyncio.Task],
    ) -> tuple[
        bool,
        Any,
        _StreamSlot,
        Optional[_StreamSlot],
        Optional[asyncio.Task],
        bool,
    ]:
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
                self.last_reasoning = active_b.accumulator.reasoning_content

            return True, payload_b, slot_a, slot_b, wait_a, False

        active_b = slot_b if slot_b is not None else self._slot_a

        if active_b is not None:
            await self._cancel_slot_async(active_b)

        if active_b is self._slot_a:
            self._slot_a = None

        self._slot_b = None

        if kind_b == "error" and self._slot_a is None:
            raise payload_b

        if self._slot_a is None:
            return False, payload_b, slot_a, slot_b, wait_a, True

        return False, payload_b, slot_a, slot_b, wait_a, False


def _frame_change_score(prev_png: Optional[bytes], next_png: Optional[bytes]) -> float:
    """Return mean absolute RGB diff (0-255) on 64x64 thumbnails of two PNG frames."""

    from cecli.helpers.computer_use.utils.frame_bundle import frame_rgb_change_score

    return frame_rgb_change_score(prev_png, next_png)


def _roi_frame_change_score(
    prev_png: Optional[bytes],
    next_png: Optional[bytes],
    cursor_xy: tuple[float, float],
    *,
    frame_size: Optional[tuple[int, int]] = None,
    radius_px: int = 120,
) -> float:
    """Return mean absolute RGB diff (0-255) in a square ROI around ``cursor_xy``."""

    from cecli.helpers.computer_use.utils.frame_bundle import frame_roi_change_score

    return frame_roi_change_score(
        prev_png,
        next_png,
        cursor_xy,
        frame_size=frame_size,
        radius_px=radius_px,
    )


def _extract_tool_call_arguments(chunk: Any) -> str:
    """Extract streamed ``tool_calls[*].function.arguments`` text from a chunk."""

    choices = (
        chunk.get("choices") if isinstance(chunk, Mapping) else getattr(chunk, "choices", None)
    )

    if not choices:
        return ""

    first = choices[0]
    delta = first.get("delta") if isinstance(first, Mapping) else getattr(first, "delta", None)

    if delta is None:
        return ""

    tool_calls = (
        delta.get("tool_calls")
        if isinstance(delta, Mapping)
        else getattr(delta, "tool_calls", None)
    )

    if not tool_calls:
        return ""

    parts: list[str] = []

    for call in tool_calls:
        fn = call.get("function") if isinstance(call, Mapping) else getattr(call, "function", None)

        if fn is None:
            continue

        args = fn.get("arguments") if isinstance(fn, Mapping) else getattr(fn, "arguments", None)

        if args:
            parts.append(str(args))

    return "".join(parts)


def _expand_streamed_action(action: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Unpack batch payloads into individual streamed actions unless they use expect assertions."""

    if action.get("type") == "batch":
        items = action.get("actions")

        if (
            isinstance(items, list)
            and items
            and not any(isinstance(item, Mapping) and item.get("expect") for item in items)
        ):
            return [item for item in items if isinstance(item, Mapping)]

    return [action]


def _is_scroll_action_payload(payload: Mapping[str, Any]) -> bool:
    action_type = str(payload.get("type") or "").strip().lower()

    if action_type == "scroll":
        return True

    if action_type == "move":
        then_val = (
            str(payload.get("then") or "").strip().lower().replace("-", "_").replace(" ", "_")
        )
        return then_val == "scroll"

    return False


def _is_scroll_last_action(planner: Any, last_action: Optional[Mapping[str, Any]]) -> bool:
    if getattr(planner, "_last_emitted_is_scroll", False):
        return True

    if getattr(planner, "_last_emitted_type", None) == "scroll":
        return True

    if not isinstance(last_action, Mapping):
        return False

    name = str(last_action.get("action") or "").strip().lower()

    if name == "scroll":
        return True

    if name == "move":
        action_input = last_action.get("action_input")

        if isinstance(action_input, Mapping):
            then_val = (
                str(action_input.get("then") or "")
                .strip()
                .lower()
                .replace("-", "_")
                .replace(" ", "_")
            )
            return then_val == "scroll"

    return False


def _extract_usage_tokens(obj: Any) -> tuple[int, int]:
    """Extract ``(input_tokens, output_tokens)`` from a completion response or chunk."""

    if obj is None:
        return 0, 0

    usage = obj.get("usage") if isinstance(obj, Mapping) else getattr(obj, "usage", None)

    if usage is None:
        return 0, 0

    if isinstance(usage, Mapping):
        raw_in = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
        raw_out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
    else:
        raw_in = getattr(usage, "input_tokens", None) or getattr(usage, "prompt_tokens", None) or 0
        raw_out = (
            getattr(usage, "output_tokens", None) or getattr(usage, "completion_tokens", None) or 0
        )

    try:
        inp = max(0, int(raw_in or 0))
    except (TypeError, ValueError):
        inp = 0

    try:
        out = max(0, int(raw_out or 0))
    except (TypeError, ValueError):
        out = 0

    return inp, out
