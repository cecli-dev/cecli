"""Computer-use planner backed by a dedicated ``ComputerCoder`` instance.

The planner keeps its step conversation in the coder's ConversationManager via
HookHelpers, retaining screenshots across steps until the inner agent explicitly
clears history (after the configured minimum-turn gate) or the planner is reset.
Streaming A/B generation lives in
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
    single_vlm_system_extra,
    text_only_content,
    text_only_message,
)
from cecli.helpers.computer_use.planner.critic import (
    CriticFeedback,
    parse_critic_response,
    should_run_critic,
)
from cecli.helpers.computer_use.planner.parsing import (
    compact_json,
    normalize_action_object,
    parse_planner_response,
)
from cecli.helpers.computer_use.planner.streaming import (  # noqa: F401
    StreamingPlannerMixin,
    _extract_usage_tokens,
    _frame_change_score,
    _StreamSlot,
)
from cecli.helpers.computer_use.types import GoalState
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync
from cecli.helpers.streaming import extract_message_reasoning
from cecli.hooks.helpers import HookHelpers

DEFAULT_COMPACTION_STEP_LIMIT = 16
DEFAULT_COMPACTION_TOKEN_LIMIT = 96_000
DEFAULT_NEXT_ACTION_TIMEOUT_S = 1.5
DEFAULT_SCREEN_CHANGE_THRESHOLD = 18.0
DEFAULT_MAX_THOUGHT_CHARS = 240
DEFAULT_MAX_CACHED_IMAGES = 8
DEFAULT_THUMBNAIL_MAX_SIZE = (320, 200)
DEFAULT_THUMBNAIL_JPEG_QUALITY = 65
DEFAULT_CRITIC_MIN_INTERVAL_STEPS = 3
DEFAULT_KEEP_CACHED_IMAGES = 3
DEFAULT_KEEP_BACKGROUND_WINDOWS = 2

_run_sync = run_awaitable_sync
_build_step_content = build_step_content
_compact_history_prompt = compact_history_prompt
_encode_planner_frame = encode_planner_frame
_extract_finish_reason = extract_finish_reason
_fallback_summary = fallback_summary
_planner_system_prompt = planner_system_prompt
_single_vlm_system_extra = single_vlm_system_extra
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
        max_tokens: Optional[int] = 1024,
        max_attempts: int = 3,
        compaction_step_limit: int = DEFAULT_COMPACTION_STEP_LIMIT,
        compaction_token_limit: int = DEFAULT_COMPACTION_TOKEN_LIMIT,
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
        reasoning_effort: Optional[str] = None,
        critic_fn: Optional[Callable[[GoalState], Any]] = None,
        critic_min_interval_steps: int = DEFAULT_CRITIC_MIN_INTERVAL_STEPS,
        use_streaming: bool = True,
        enable_slot_b_race: bool = False,
        use_actions_tool: bool = False,
        lookahead_after_first_action: bool = False,
        lookahead_diff_threshold: float = 18.0,
        lookahead_roi_radius_px: int = 120,
        lookahead_roi_threshold: float = 18.0,
        single_vlm: bool = False,
        enable_background_critic: bool = True,
    ) -> None:
        self.coder = coder
        self.max_tokens = max_tokens
        self.max_attempts = max(1, int(max_attempts))
        self.compaction_step_limit = max(1, int(compaction_step_limit))
        self.compaction_token_limit = max(0, int(compaction_token_limit))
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
        self.reasoning_effort = reasoning_effort
        self.single_vlm = bool(single_vlm)
        self.enable_background_critic = bool(enable_background_critic)
        self.critic_fn = critic_fn
        self.critic_min_interval_steps = max(0, int(critic_min_interval_steps))
        self._last_critic_step: Optional[int] = None
        self.use_streaming = bool(use_streaming)
        self.enable_slot_b_race = bool(enable_slot_b_race)
        self.use_actions_tool = bool(use_actions_tool)
        self.lookahead_after_first_action = bool(lookahead_after_first_action)
        self.lookahead_diff_threshold = max(0.0, float(lookahead_diff_threshold))
        self.lookahead_roi_radius_px = max(1, int(lookahead_roi_radius_px))
        self.lookahead_roi_threshold = max(0.0, float(lookahead_roi_threshold))
        self.last_messages: list[dict[str, Any]] = []
        self.last_response: Optional[str] = None
        self.last_reasoning: str = ""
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
        self._last_emitted_sig: Optional[str] = None
        self._last_emitted_type: Optional[str] = None
        self._summary_task: Optional[asyncio.Task] = None
        self._critic_task: Optional[asyncio.Task] = None
        self._critic_task_meta: Optional[tuple[Optional[int], Optional[str], str]] = None
        self._pending_grader_note: Optional[str] = None
        self._pending_critic: Optional[CriticFeedback] = None
        self.last_critic: Optional[CriticFeedback] = None
        self._last_critic_window: Optional[str] = None
        from cecli.helpers.computer_use.planner.critic import WindowStateTracker

        self._window_state = WindowStateTracker()
        self._saved_window_state: Optional[dict[str, Any]] = None
        self._recent_actions: list[dict[str, Any]] = []
        self._challenges: list[str] = []
        self._summary_cutoff = 0
        self._ready_summary: Optional[tuple[str, int]] = None
        self._deferred_clear = False
        self._consecutive_prospective_hits = 0
        self.stream_stats: Dict[str, int] = {
            "a_started": 0,
            "b_started": 0,
            "a_hits": 0,
            "b_cancelled": 0,
            "b_promoted": 0,
            "a_stale_cancelled": 0,
            "a_stale_screen_change": 0,
            "a_stale_stuck_repeat": 0,
            "a_stale_race_lost": 0,
            "a_stale_diff": 0,
            "a_stale_discarded": 0,
            "a_salvaged": 0,
            "a_prefetched": 0,
            "a_thought_bursts": 0,
            "bg_compactions_started": 0,
            "bg_compactions_applied": 0,
            "bg_compactions_failed": 0,
            "image_trims": 0,
            "critic_runs": 0,
            "critic_warnings": 0,
            "lookahead_hits": 0,
            "lookahead_cancelled_diff": 0,
        }

    def reset(self) -> None:
        """Reset planner state and clear the coder's computer-use history."""

        self._system_ready = False
        self._session_steps = 0
        self._steps_since_compaction = 0
        self._compaction_count = 0
        self._goal_key = None
        self._pending_summary = None
        self._pending_critic = None
        self.last_critic = None
        self._last_critic_window = None
        self._critic_task_meta = None
        self._pending_grader_note = None
        self._window_state.reset()
        self._saved_window_state = None
        self._recent_actions = []
        self._challenges = []
        self._last_frame_png = None
        self._last_emitted_sig = None
        self._last_emitted_type = None
        self._summary_cutoff = 0
        self._ready_summary = None
        self._deferred_clear = False
        self._consecutive_prospective_hits = 0
        self.last_messages = []
        self.last_response = None
        self.last_reasoning = ""
        self.last_usage = {"input_tokens": 0, "output_tokens": 0}
        self.last_finish_reason = None
        for key in self.stream_stats:
            self.stream_stats[key] = 0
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
        self.last_reasoning = ""

        if self._should_use_streaming():
            return self._next_action_streaming(state)
        self._ensure_system_message()
        goal_key = (state.goal, state.success_criteria)
        goal_changed = self._goal_key != goal_key
        self._goal_key = goal_key
        self._session_steps += 1
        self._steps_since_compaction += 1
        self._run_critic_sync(state)
        prior_cur = HookHelpers.get_messages(self.coder, tag="cur")
        pending_summary = self._pending_summary
        self._pending_summary = None
        include_header = goal_changed or pending_summary is not None or not prior_cur
        user_content = _build_step_content(
            state,
            include_header=include_header,
            prior_summary=pending_summary,
            clear_reminder=self._clear_history_reminder(),
            critic_note=self._consume_critic_note(),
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
            reasoning_content = extract_message_reasoning(response)
            self.last_reasoning = reasoning_content

            try:
                parsed = parse_planner_response(content, response)
                assistant_text = (
                    str(content).strip() if str(content or "").strip() else _compact_json(parsed)
                )
                assistant_message: Dict[str, Any] = {
                    "role": "assistant",
                    "content": assistant_text,
                }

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
            idx
            for idx, message in enumerate(cur_messages)
            if _message_has_image(message) and not _is_compact_anchor_message(message)
        ]

        if len(image_indices) < self.max_cached_images:
            return 0

        if self.keep_cached_images > 0:
            keep_indices = set(image_indices[-self.keep_cached_images :])
        else:
            keep_indices = set()

        prev_idx: Optional[int] = None
        prev_win_key: Optional[str] = None

        for idx, message in enumerate(cur_messages):
            win_key = _extract_message_window_key(message)

            if not win_key or idx not in image_indices:
                continue

            if prev_idx is not None and prev_win_key is not None and win_key != prev_win_key:
                keep_indices.add(prev_idx)

            prev_idx = idx
            prev_win_key = win_key

        drop_indices = set(image_indices) - keep_indices

        if not drop_indices:
            return 0

        min_chunk = max(1, self.max_cached_images - self.keep_cached_images)

        if self.stream_stats["image_trims"] > 0 and len(drop_indices) < min_chunk:
            return 0

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        updated = [
            _thumbnail_message_images(message) if idx in drop_indices else message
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
        challenges = getattr(self, "_challenges", None) or []

        if challenges:
            header += (
                "Logged challenges to preserve:\n"
                + "\n".join(f"- {item}" for item in challenges)
                + "\n\n"
            )

        return header + prompt

    def _start_background_summary(self) -> None:
        """Kick off history summarization on the idle background loop without blocking Slot A."""

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")

        if not cur_messages:
            return

        text_messages = [_text_only_message(message) for message in cur_messages]
        prompt = self._summary_prompt_with_goal()
        open_apps = {
            key
            for key in (
                _normalize_app_key(w)
                for w in getattr(getattr(self, "_window_state", None), "windows", ()) or ()
            )
            if key
        }
        anchor_indices = _select_preserved_app_indices(cur_messages, open_apps)

        if anchor_indices:
            anchors = ", ".join(
                f"#{_extract_message_step(cur_messages[i]) or i} "
                f"({_extract_message_window_key(cur_messages[i]) or 'app'})"
                for i in anchor_indices
            )
            prompt = (
                f"{prompt}\n\n"
                f"Split the summary into {len(anchor_indices) + 1} short chronological sections "
                f"around these preserved app screenshots: {anchors}. "
                f"Separate consecutive sections with the exact line `{_COMPACT_SEGMENT_SEP}` "
                "(before the first screenshot, between screenshots, and after the last screenshot)."
            )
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

    def _maybe_start_background_summary(self) -> None:
        """Start a shadow summary once approaching the compaction interval."""

        if self.compaction_step_limit <= 4 or self.critic_fn is None:
            return

        if getattr(self, "_summary_task", None) is not None:
            return

        if getattr(self, "_ready_summary", None) is not None:
            return

        over_token_limit = self._over_compaction_token_limit()

        if over_token_limit:
            self._deferred_clear = True
        elif self._steps_since_compaction < self.compaction_step_limit:
            return

        slot_a = getattr(self, "_slot_a", None)
        slot_b = getattr(self, "_slot_b", None)

        if (slot_a is not None and not slot_a.done) or (slot_b is not None and not slot_b.done):
            return

        self._start_background_summary()

    def _harvest_background_summary(self) -> bool:
        """Move a completed background summary into ``_ready_summary`` without swapping."""

        task = getattr(self, "_summary_task", None)

        if task is None or not task.done():
            return False

        self._summary_task = None
        cutoff = self._summary_cutoff
        self._summary_cutoff = 0

        try:
            summary_text = str(task.result() or "").strip()
        except Exception:
            self.stream_stats["bg_compactions_failed"] += 1
            return False

        if not summary_text:
            self.stream_stats["bg_compactions_failed"] += 1
            return False

        self._ready_summary = (summary_text, cutoff)
        return True

    def _swap_ready_summary(self, *, count_stat: bool = True) -> bool:
        """Hot-swap a ready background summary into ``cur`` without blocking."""

        ready = getattr(self, "_ready_summary", None)

        if ready is None:
            return False

        self._ready_summary = None
        summary_text, cutoff = ready

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")
        open_apps = {
            key
            for key in (
                _normalize_app_key(w)
                for w in getattr(getattr(self, "_window_state", None), "windows", ()) or ()
            )
            if key
        }
        prefix = (
            _compact_prefix_preserving_app_images(
                cur_messages[:cutoff],
                open_apps,
                summary_text=summary_text,
            )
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
        self._challenges = []
        self._steps_since_compaction = remaining_user_turns + 1
        self._pending_summary = summary_text
        if count_stat:
            self.stream_stats["bg_compactions_applied"] += 1
        return True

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
            self.stream_stats["bg_compactions_failed"] += 1
            return False

        if not summary_text:
            self.stream_stats["bg_compactions_failed"] += 1
            return False

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        cur_messages = HookHelpers.get_messages(self.coder, tag="cur")
        open_apps = {
            key
            for key in (
                _normalize_app_key(w)
                for w in getattr(getattr(self, "_window_state", None), "windows", ()) or ()
            )
            if key
        }
        prefix = (
            _compact_prefix_preserving_app_images(
                cur_messages[:cutoff],
                open_apps,
                summary_text=summary_text,
            )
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

            if self.single_vlm:
                extra = _single_vlm_system_extra()

                if extra:
                    prompt = f"{prompt}\n\n{extra}"

            HookHelpers.append_message(
                self.coder,
                {"role": "system", "content": prompt},
                tag="system",
                hash_key=("computer", "system_prompt"),
                force=True,
            )

        self._system_ready = True

    def can_clear_history(self) -> bool:
        """Return True once the minimum turns since the last clear have elapsed."""

        if self._over_compaction_token_limit():
            return True

        return self._steps_since_compaction >= self.compaction_step_limit

    def _over_compaction_token_limit(self) -> bool:
        """Return True when the latest planner prompt hit the forced compaction token cap."""

        token_limit = int(getattr(self, "compaction_token_limit", 0) or 0)
        last_in_tokens = int((getattr(self, "last_usage", None) or {}).get("input_tokens", 0) or 0)
        return token_limit > 0 and last_in_tokens >= token_limit

    def _consume_critic_note(self) -> Optional[str]:
        """Collect any completed background critic feedback and format it for prompting."""

        apply_fn = getattr(self, "_apply_completed_critic", None)

        if callable(apply_fn):
            apply_fn()

        feedback = self._pending_critic
        self._pending_critic = None

        if feedback is None:
            return None

        current_window = getattr(getattr(self, "_window_state", None), "active_window", None)

        current_step = int(getattr(self, "_session_steps", 0) or 0)

        if (
            feedback.status in ("caution", "off_track")
            and feedback.observed_step is not None
            and current_step > 0
            and (current_step - int(feedback.observed_step)) > 2
        ):
            return None

        if (
            feedback.status in ("caution", "off_track")
            and feedback.observed_window
            and current_window
            and feedback.observed_window != current_window
        ):
            return None

        from cecli.helpers.computer_use.planner.critic import format_window_state

        window_note = None

        if feedback.status == "off_track":
            snapshot = self._saved_window_state or self._window_state.snapshot()
            window_note = format_window_state(snapshot)

        return feedback.format_for_prompt(window_note=window_note)

    def _record_window_state(self, state: GoalState) -> None:
        """Record the latest observed window state for off-track recovery."""

        self._window_state.record(state)

        if state.last_action:
            from cecli.helpers.computer_use.planner.critic import MAX_RECENT_ACTIONS

            action_step = max(0, int(state.step or 0) - 1) if state.step else None
            entry = {"step": action_step, "action": dict(state.last_action)}

            recent = getattr(self, "_recent_actions", None)

            if recent is None:
                recent = []
                self._recent_actions = recent

            if not recent or recent[-1].get("step") != action_step:
                recent.append(entry)

                if state.last_action.get("action") == "note":
                    note_text = str(state.last_action.get("message") or "").strip()

                    if note_text:
                        challenges = getattr(self, "_challenges", None)

                        if challenges is None:
                            challenges = []
                            self._challenges = challenges

                        challenges.append(
                            f"step {action_step}: {note_text}"
                            if action_step is not None
                            else note_text
                        )

                        if len(challenges) > 5:
                            self._challenges = challenges[-5:]

                if len(recent) > MAX_RECENT_ACTIONS:
                    self._recent_actions = recent[-MAX_RECENT_ACTIONS:]

    def _persist_window_state(self) -> None:
        """Snapshot the current window state when clearing history."""

        self._saved_window_state = self._window_state.snapshot()

    def critic_context(self, state: GoalState) -> dict[str, Any]:
        """Return countdown and persisted window context for the background critic."""

        from cecli.helpers.computer_use.planner.critic import clear_countdown_remaining

        return {
            "clear_countdown": clear_countdown_remaining(
                self._steps_since_compaction,
                self.compaction_step_limit,
            ),
            "window_state": self._saved_window_state or self._window_state.snapshot(),
            "input_tokens": int(self.last_usage.get("input_tokens", 0) or 0),
            "steps_since_clear": self._steps_since_compaction,
            "challenges": list(getattr(self, "_challenges", None) or []),
            "clear_threshold": self.compaction_step_limit,
            "grader_note": getattr(self, "_pending_grader_note", None),
            "recent_actions": list(getattr(self, "_recent_actions", ())),
        }

    def review_done(
        self,
        state: GoalState,
        *,
        grader_verified: Optional[bool] = None,
        proposed_summary: str,
    ) -> Optional[CriticFeedback]:
        """Ask the critic to make the final done decision given the grader's recommendation."""

        from dataclasses import replace as _replace
        from datetime import datetime as _datetime

        if self.critic_fn is None:
            return None

        if grader_verified is None:
            self._pending_grader_note = (
                "Completion review requested.\n"
                f"Planner proposed done with summary: {proposed_summary}\n"
                "Verify against the Goal, Success criteria, and screenshot. "
                'Return "done": true to accept (with a short "done_summary"), '
                'or "done": false to reject with clear, concrete step-by-step instructions '
                'in "caution" for what to do next.'
            )

        else:
            verdict = (
                "DONE (visual grader says criteria appear met)"
                if grader_verified
                else "NOT DONE yet (visual grader did not confirm full completion on screen)"
            )
            self._pending_grader_note = (
                f"Completion review requested.\n"
                f"Grader recommendation: {verdict}.\n"
                f"Planner proposed summary: {proposed_summary}\n"
                'Decide whether the goal is actually complete and return "done": true/false.'
            )

        try:
            self.stream_stats["critic_runs"] += 1
            observed_ts = _datetime.now().strftime("%H:%M:%S")
            feedback = _replace(
                parse_critic_response(self.critic_fn(state)),
                observed_step=state.step,
                observed_window=state.active_window,
                observed_ts=observed_ts,
            )
            self.last_critic = feedback
            return feedback
        except Exception:
            return None
        finally:
            self._pending_grader_note = None

    def _run_critic_sync(self, state: GoalState) -> None:
        """Execute ``critic_fn`` synchronously when streaming is disabled."""

        self._record_window_state(state)

        if self.critic_fn is None or not getattr(self, "enable_background_critic", True):
            return

        if not should_run_critic(
            state,
            last_active_window=self._last_critic_window,
            steps_since_clear=self._steps_since_compaction,
            clear_threshold=self.compaction_step_limit,
        ):
            if state.active_window is not None:
                self._last_critic_window = state.active_window

            return

        if state.active_window is not None:
            self._last_critic_window = state.active_window

        self.stream_stats["critic_runs"] += 1

        try:
            from dataclasses import replace as _replace
            from datetime import datetime as _datetime

            observed_ts = _datetime.now().strftime("%H:%M:%S")
            feedback = _replace(
                parse_critic_response(self.critic_fn(state)),
                observed_step=state.step,
                observed_window=state.active_window,
                observed_ts=observed_ts,
            )
        except Exception:
            return

        self.last_critic = feedback

        if feedback.has_signal():
            self.stream_stats["critic_warnings"] += 1
            self._pending_critic = feedback

        if (
            feedback.clear
            and not feedback.done
            and getattr(self, "_last_emitted_type", None) != "done"
            and self.can_clear_history()
        ):
            self._persist_window_state()

            if self._compact_history():
                self._steps_since_compaction = 0
                self.stream_stats["bg_compactions_applied"] += 1

    def _clear_history_reminder(self) -> Optional[str]:
        """Return a periodic reminder to clear old screenshots once past the turn gate."""

        if self.compaction_step_limit <= 0:
            return None

        steps = self._steps_since_compaction

        if steps < self.compaction_step_limit:
            return None

        if (steps - self.compaction_step_limit) % self.compaction_step_limit != 0:
            return None

        return (
            f"History note: {steps} turns since the last clear. "
            'Consider emitting {"type":"clear"} to drop old screenshots and summarize '
            "history if you no longer need earlier visuals; ignore this if you still need them."
        )

    def clear_history(self) -> dict[str, Any]:
        """Explicitly compact history on the agent's request if the turn gate allows it."""

        if not self.can_clear_history():
            remaining = self.compaction_step_limit - self._steps_since_compaction

            return {
                "cleared": False,
                "compacted": False,
                "status": "too_early",
                "steps_since_compaction": self._steps_since_compaction,
                "minimum_turns": self.compaction_step_limit,
                "remaining_turns": remaining,
                "message": (
                    f"Cannot clear history yet: wait {remaining} more turn(s) "
                    f"(minimum {self.compaction_step_limit} turns between clears)."
                ),
            }

        self.finish_stream()
        compacted = self._compact_history()

        if not compacted:
            return {
                "cleared": False,
                "compacted": False,
                "status": "empty",
                "steps_since_compaction": self._steps_since_compaction,
                "minimum_turns": self.compaction_step_limit,
                "remaining_turns": 0,
                "message": "No history to clear.",
            }

        self._steps_since_compaction = 0

        return {
            "cleared": True,
            "compacted": True,
            "status": "cleared",
            "summary": self._pending_summary,
            "steps_since_compaction": 0,
            "minimum_turns": self.compaction_step_limit,
            "remaining_turns": self.compaction_step_limit,
            "message": "Cleared prior screenshots and summarized action history.",
        }

    compact_history = clear_history

    def _compact_history(self) -> bool:
        harvest_fn = getattr(self, "_harvest_background_summary", None)

        if callable(harvest_fn):
            harvest_fn()

        swap_fn = getattr(self, "_swap_ready_summary", None)

        if callable(swap_fn) and swap_fn(count_stat=False):
            return True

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

        content, response = _run_sync(
            HookHelpers.call(
                self.coder,
                messages=messages,
                max_tokens=self.max_tokens,
                return_response=True,
            )
        )
        in_tokens, out_tokens = _extract_usage_tokens(response)
        self.last_usage["input_tokens"] = self.last_usage.get("input_tokens", 0) + in_tokens
        self.last_usage["output_tokens"] = self.last_usage.get("output_tokens", 0) + out_tokens
        finish_reason = _extract_finish_reason(response)

        if finish_reason:
            self.last_finish_reason = finish_reason

        return str(content or ""), response


def _message_has_image(message: Mapping[str, Any]) -> bool:
    content = message.get("content")

    if not isinstance(content, list):
        return False

    return any(
        isinstance(part, Mapping)
        and part.get("type") == "image_url"
        and not (
            isinstance(part.get("image_url"), Mapping) and part["image_url"].get("detail") == "low"
        )
        for part in content
    )


def _thumbnail_message_images(
    message: Mapping[str, Any],
    *,
    max_size: tuple[int, int] = DEFAULT_THUMBNAIL_MAX_SIZE,
    quality: int = DEFAULT_THUMBNAIL_JPEG_QUALITY,
) -> dict[str, Any]:
    """Downscale embedded image data URLs to low-detail thumbnails, falling back to omission."""

    import base64
    import io

    content = message.get("content")

    if not isinstance(content, list):
        return dict(message)

    from PIL import Image

    new_parts = []

    for part in content:
        if not (isinstance(part, Mapping) and part.get("type") == "image_url"):
            new_parts.append(part)
            continue

        image_url = part.get("image_url")
        url = image_url.get("url") if isinstance(image_url, Mapping) else None

        if isinstance(image_url, Mapping) and image_url.get("detail") == "low":
            new_parts.append(part)
            continue

        if not (isinstance(url, str) and url.startswith("data:image/") and ";base64," in url):
            new_parts.append({"type": "text", "text": "[screenshot omitted]"})
            continue

        try:
            raw_b64 = url.split(";base64,", 1)[1]
            raw_bytes = base64.b64decode(raw_b64)
            img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            img.thumbnail(max_size)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            thumb_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            new_parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{thumb_b64}",
                        "detail": "low",
                    },
                }
            )
        except Exception:
            new_parts.append({"type": "text", "text": "[screenshot omitted]"})

    return {"role": message.get("role", "user"), "content": new_parts}

    from PIL import Image

    max_w, max_h = max_size

    for part in content:
        if not (isinstance(part, Mapping) and part.get("type") == "image_url"):
            continue

        image_url = part.get("image_url")

        if not (isinstance(image_url, Mapping) and image_url.get("detail") == "low"):
            continue

        url = image_url.get("url")

        if not (isinstance(url, str) and url.startswith("data:image/") and ";base64," in url):
            continue

        try:
            raw_b64 = url.split(";base64,", 1)[1]
            img = Image.open(io.BytesIO(base64.b64decode(raw_b64)))
            w, h = img.size

            if w > max_w or h > max_h:
                return True
        except Exception:
            continue

    return False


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


def _extract_message_window_key(message: Mapping[str, Any]) -> Optional[str]:
    """Return a normalized active-window key parsed from a step message, if present."""

    content = message.get("content")
    texts: list[str] = []

    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                text = part.get("text")

                if isinstance(text, str):
                    texts.append(text)

    for text in texts:
        for line in text.splitlines():
            if line.startswith("Active window:"):
                raw = line.split(":", 1)[1].strip().lower()

                if raw:
                    return _normalize_app_key(raw)

    return None


def _normalize_app_key(title: str) -> Optional[str]:
    """Normalize a window title to its app suffix (e.g. ``Google Chrome``, ``Notepad``)."""

    cleaned = " ".join(str(title or "").strip().lower().split())

    if not cleaned:
        return None

    for sep in (" — ", " - "):
        if sep in cleaned:
            suffix = cleaned.rsplit(sep, 1)[-1].strip()

            if suffix:
                return suffix

    return cleaned


_COMPACT_SEGMENT_SEP = "===SEGMENT==="


def _extract_message_step(message: Mapping[str, Any]) -> Optional[int]:
    """Extract the integer step number from a step message's ``Step: N/...`` line."""

    content = message.get("content")
    texts: list[str] = []

    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                text = part.get("text")

                if isinstance(text, str):
                    texts.append(text)

    for text in texts:
        for line in text.splitlines():
            if line.startswith("Step:"):
                raw = line.split(":", 1)[1].strip().split("/", 1)[0].strip()

                if raw.isdigit():
                    return int(raw)

    return None


def _select_preserved_app_indices(
    messages: list[Mapping[str, Any]],
    open_apps: set[str],
    *,
    max_preserved: int = 3,
) -> list[int]:
    """Return chronological indices of the latest full-res image per still-open app."""

    keep_indices: list[int] = []
    seen_apps: set[str] = set()

    for idx in range(len(messages) - 1, -1, -1):
        if len(keep_indices) >= max_preserved:
            break

        message = messages[idx]

        if not _message_has_image(message):
            continue

        app_key = _extract_message_window_key(message)

        if not app_key or app_key in seen_apps:
            continue

        if open_apps and app_key not in open_apps:
            continue

        seen_apps.add(app_key)
        keep_indices.append(idx)

    keep_indices.sort()
    return keep_indices


def _compact_prefix_interleaved(
    messages: list[Mapping[str, Any]],
    open_apps: set[str],
    summary_text: str,
    *,
    max_preserved: int = 3,
) -> Optional[list[dict[str, Any]]]:
    """Build ``[summary_0, app_1_img, summary_1, app_2_img, ..., summary_tail]`` when segmented."""

    anchor_indices = _select_preserved_app_indices(messages, open_apps, max_preserved=max_preserved)

    if not anchor_indices or _COMPACT_SEGMENT_SEP not in summary_text:
        return None

    segments = [seg.strip() for seg in summary_text.split(_COMPACT_SEGMENT_SEP)]
    expected = len(anchor_indices) + 1

    if len(segments) != expected:
        return None

    interleaved: list[dict[str, Any]] = []

    for pos, anchor_idx in enumerate(anchor_indices):
        if segments[pos]:
            interleaved.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Summary of earlier steps:\n{segments[pos]}"}
                    ],
                }
            )

        interleaved.append(dict(messages[anchor_idx]))

    if segments[-1]:
        interleaved.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Summary of remaining steps:\n{segments[-1]}"}
                ],
            }
        )

    return interleaved


def _compact_prefix_preserving_app_images(
    messages: list[Mapping[str, Any]],
    open_apps: set[str],
    *,
    max_preserved: int = 3,
    summary_text: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Strip images from compacted history while preserving the latest frame per open app.

    When *summary_text* contains ``_COMPACT_SEGMENT_SEP`` markers matching the preserved
    app frames, emit an interleaved time-series:
    ``[summary seg 0] -> [app 1 frame] -> [summary seg 1] -> [app 2 frame] -> [tail]``.
    """

    anchor_indices = _select_preserved_app_indices(messages, open_apps, max_preserved=max_preserved)

    if anchor_indices and summary_text and _COMPACT_SEGMENT_SEP in summary_text:
        segments = [seg.strip() for seg in summary_text.split(_COMPACT_SEGMENT_SEP)]
        interleaved: list[dict[str, Any]] = []

        for seg_idx, anchor_idx in enumerate(anchor_indices):
            if seg_idx < len(segments) and segments[seg_idx]:
                interleaved.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"Prior events:\n{segments[seg_idx]}"}
                        ],
                    }
                )

            interleaved.append(_mark_compact_anchor_message(messages[anchor_idx]))

        tail_idx = len(anchor_indices)

        if tail_idx < len(segments):
            tail_text = "\n".join(seg for seg in segments[tail_idx:] if seg).strip()

            if tail_text:
                interleaved.append(
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": f"Prior events:\n{tail_text}"}],
                    }
                )

        if interleaved:
            return interleaved

    keep_indices = set(anchor_indices)
    return [
        (
            _mark_compact_anchor_message(message)
            if idx in keep_indices
            else _strip_message_images(message)
        )
        for idx, message in enumerate(messages)
    ]


_COMPACT_ANCHOR_PREFIX = "[Preserved window snapshot]"


def _mark_compact_anchor_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """Tag a preserved compaction anchor message so later trims leave its image intact."""

    if _is_compact_anchor_message(message):
        return dict(message)

    content = message.get("content")

    if isinstance(content, list):
        new_parts = [{"type": "text", "text": _COMPACT_ANCHOR_PREFIX}, *content]
        return {"role": message.get("role", "user"), "content": new_parts}

    return dict(message)


def _is_compact_anchor_message(message: Mapping[str, Any]) -> bool:
    """Return True when *message* is a preserved compaction window snapshot."""

    content = message.get("content")

    if not isinstance(content, list):
        return False

    for part in content:
        if isinstance(part, Mapping) and part.get("type") == "text":
            return str(part.get("text") or "").startswith(_COMPACT_ANCHOR_PREFIX)

    return False
