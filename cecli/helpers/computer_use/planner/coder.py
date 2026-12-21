"""Computer-use planner backed by a dedicated ``ComputerCoder`` instance.

The planner keeps its step conversation in the coder's ConversationManager via
HookHelpers, retaining recent screenshots until a forced step-count compaction
boundary or explicit reset. Streaming A/B generation lives in
:mod:`cecli.helpers.computer_use.planner.streaming`.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from typing import Any, Callable, Dict, Mapping, Optional

from cecli.helpers.computer_use.planner.content import (
    annotate_cursor_png,
    build_step_content,
    compact_history_prompt,
    encode_planner_frame,
    extract_finish_reason,
    fallback_summary,
    planner_system_prompt,
    retry_nudge_message,
    text_only_content,
    text_only_message,
)
from cecli.helpers.computer_use.planner.parsing import (
    compact_json,
    normalize_action_object,
    parse_planner_response,
)
from cecli.helpers.computer_use.planner.streaming import (  # noqa: F401
    StreamingPlannerMixin,
    _frame_change_score,
    _StreamSlot,
)
from cecli.helpers.computer_use.types import GoalState
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync
from cecli.helpers.streaming import extract_message_reasoning
from cecli.hooks.helpers import HookHelpers

DEFAULT_COMPACTION_STEP_LIMIT = 16
DEFAULT_NEXT_ACTION_TIMEOUT_S = 0.25
DEFAULT_SCREEN_CHANGE_THRESHOLD = 18.0
DEFAULT_MAX_THOUGHT_CHARS = 240
DEFAULT_MAX_CACHED_IMAGES = 0
DEFAULT_KEEP_CACHED_IMAGES = 3

_run_sync = run_awaitable_sync
_build_step_content = build_step_content
_compact_history_prompt = compact_history_prompt
_encode_planner_frame = encode_planner_frame
_extract_finish_reason = extract_finish_reason
_fallback_summary = fallback_summary
_planner_system_prompt = planner_system_prompt
_retry_nudge_message = retry_nudge_message
_text_only_content = text_only_content
_text_only_message = text_only_message
_compact_json = compact_json
_normalize_action_object = normalize_action_object
_annotate_cursor_png = annotate_cursor_png


class ComputerCoderPlanner(StreamingPlannerMixin):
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
                    str(content).strip() if str(content or "").strip() else _compact_json(parsed)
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

    def _trim_old_screenshots(self) -> int:
        """Chunk-trim older screenshots to ``keep_cached_images`` once ``max_cached_images`` is hit."""

        if self.max_cached_images <= 0:
            return 0

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")
        image_indices = [
            idx for idx, message in enumerate(cur_messages) if _message_has_image(message)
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
        prefix = (
            [_strip_message_images(message) for message in cur_messages[:cutoff]]
            if cutoff > 0
            else []
        )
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

        remaining_user_turns = sum(1 for message in tail if message.get("role") == "user")
        self._compaction_count += 1
        self._steps_since_compaction = remaining_user_turns + 1
        self._pending_summary = summary_text
        self.stream_stats["bg_compactions_applied"] += 1
        return True

    def _ensure_system_message(self) -> None:
        if self._system_ready:
            return

        if not HookHelpers.get_messages(self.coder, tag="system"):
            coder_prompts = getattr(self.coder, "gpt_prompts", None)
            prompt = (
                str(getattr(coder_prompts, "main_system", "") or "").strip()
                or _planner_system_prompt()
            )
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

    def _complete(self, messages: list[dict[str, Any]], *, attempt: int = 0) -> tuple[str, Any]:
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


def _message_has_image(message: Mapping[str, Any]) -> bool:
    content = message.get("content")

    if not isinstance(content, list):
        return False

    return any(isinstance(part, Mapping) and part.get("type") == "image_url" for part in content)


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
