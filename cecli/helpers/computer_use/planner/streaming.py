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
    accumulator: StreamResponseAccumulator = field(default_factory=StreamResponseAccumulator)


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

        frame_png = state.frame.png if state.frame is not None else None
        change_score = _frame_change_score(self._last_frame_png, frame_png)
        self._last_frame_png = frame_png
        large_change = (
            self.screen_change_threshold > 0 and change_score >= self.screen_change_threshold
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
        user_content = build_step_content(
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
        if self._slot_a is None:
            return await self._start_and_wait_slot_a(user_content, frame_png=frame_png)

        slot_a = self._slot_a

        if (
            self.screen_change_threshold > 0
            and _frame_change_score(slot_a.frame_png, frame_png) >= self.screen_change_threshold
        ):
            salvaged = await self._try_salvage_stale_slot_a(slot_a, frame_png)

            if salvaged is not None:
                return salvaged

            return await self._retire_slot_a_and_restart(
                slot_a,
                user_content,
                frame_png=frame_png,
                stat_key="a_stale_cancelled",
            )

        if not slot_a.queue.empty():
            kind, payload = slot_a.queue.get_nowait()

            if kind == "action":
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
            return self._record_slot_a_hit(slot_a, payload, count_prospective=False)

        return await self._retire_slot_a_and_restart(slot_a, user_content, frame_png=frame_png)

    async def _race_slot_a_and_b(
        self,
        slot_a: _StreamSlot,
        user_content: list[dict[str, Any]],
        *,
        frame_png: Optional[bytes] = None,
    ) -> Mapping[str, Any]:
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
                result = await result

            return bool(result)
        except Exception:
            return False

    async def _try_salvage_stale_slot_a(
        self, slot_a: _StreamSlot, frame_png: Optional[bytes]
    ) -> Optional[Mapping[str, Any]]:
        if self.stale_check_fn is None or not frame_png or slot_a.queue.empty():
            return None

        kind, payload = slot_a.queue.get_nowait()

        if kind == "action" and await self._check_stale_action_valid(frame_png, payload):
            return self._record_slot_a_hit(slot_a, payload, stale_frame_png=frame_png)

        return None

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

        if count_prospective and slot_a.prospective:
            self._consecutive_prospective_hits += 1

        self.last_response = slot_a.extractor.raw_text
        self.last_finish_reason = slot_a.finish_reason

        return payload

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

    import io

    from PIL import Image, ImageChops, ImageStat

    if not prev_png or not next_png or prev_png == next_png:
        return 0.0

    try:
        prev_img = Image.open(io.BytesIO(prev_png)).convert("RGB").resize((64, 64))
        next_img = Image.open(io.BytesIO(next_png)).convert("RGB").resize((64, 64))
        diff = ImageChops.difference(prev_img, next_img)
        stat = ImageStat.Stat(diff)
        return sum(stat.mean) / len(stat.mean)
    except Exception:
        return 0.0
