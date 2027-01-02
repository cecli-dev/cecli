"""Synchronous ephemeral goal loop for computer-use tasks."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from cecli.helpers.computer_use.grounding.direct_vlm import (  # noqa: F401
    DirectVlmLocator,
    LocatedPoint,
)
from cecli.helpers.computer_use.lease import ControlBusy, InMemoryControlLease
from cecli.helpers.computer_use.router import ActivePlan, PlanRouter
from cecli.helpers.computer_use.types import (  # noqa: F401
    BackendResult,
    GoalRequest,
    GoalResult,
    GoalState,
    GoalStepResult,
    Point,
    ScreenFrame,
    frame_point,
    point_from,
    point_to_frame_xy,
)
from cecli.helpers.computer_use.utils.action_results import (  # noqa: F401
    _COPY_SHORTCUTS,
    _SCRATCH_TEXT_LIMIT,
    _action_input_for_scratch,
    _action_input_summary,
    _action_ok,
    _action_signature,
    _action_type,
    _aggregate_usage,
    _append_clipboard_feedback,
    _append_step_message,
    _batch_change_exempt,
    _bounded_int,
    _compact_action,
    _compact_json_text,
    _detect_action_cycle,
    _extract_planner_usage,
    _is_cancelled,
    _is_clipboard_shortcut,
    _is_launch_or_nav_key,
    _is_non_json_planner_error,
    _key_preview,
    _location_metadata,
    _merge_location_metadata,
    _needs_fresh_subframe,
    _sanitize_action,
    _scratch_entry,
    _should_skip_prefetch,
    _step_error,
    _step_from_result,
    _step_stopped,
    _text_preview,
)
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync
from cecli.helpers.computer_use.utils.click_refine import (  # noqa: F401
    DEFAULT_CLICK_REFINE_WINDOW,
    refine_click_point,
)
from cecli.helpers.computer_use.utils.decisions import (
    answer_probability,
    decision_state_for_frame,
    decision_state_from_png,
    extract_usage,
    locator_decision_client,
)
from cecli.helpers.computer_use.utils.frame_bundle import (
    frame_fingerprints_match,
    frame_perceptual_digest,
    perceptual_hash_image,
)
from cecli.helpers.computer_use.utils.image_utils import (  # noqa: F401
    MAX_DECISION_IMAGE_SIDE as _MAX_DECISION_IMAGE_SIDE,
)
from cecli.helpers.computer_use.utils.image_utils import decode_frame as _decode_frame
from cecli.helpers.computer_use.utils.image_utils import (  # noqa: F401
    draw_cursor_on_image as _draw_cursor_on_image,
)
from cecli.helpers.computer_use.utils.image_utils import (  # noqa: F401
    fit_decision_image as _fit_decision_image,
)
from cecli.helpers.computer_use.utils.windows import (  # noqa: F401
    _VISIBLE_WINDOWS_LIMIT,
    _list_backend_windows,
    _resolve_window_target,
)

logger = logging.getLogger(__name__)

_INSPECT_CROP_SIDE = 480
_CURSOR_CROP_SIDE = 320


def _refinement_crop_box(
    center: tuple[float, float],
    width: int,
    height: int,
    crop_side: int,
) -> tuple[int, int, int, int]:
    side = max(1, min(width, height, crop_side))
    half = side / 2.0
    left = max(0, min(width - side, round(center[0] - half)))
    top = max(0, min(height - side, round(center[1] - half)))
    return int(left), int(top), int(left + side), int(top + side)


_SCRATCHPAD_LIMIT = 12
_SCROLL_UNTIL_DEFAULT_MAX = 6
_SCROLL_UNTIL_MAX = 10
_SCROLL_UNTIL_THRESHOLD = 0.65
_SCROLL_UNTIL_MIN_SETTLE_MS = 250
_WAIT_POLL_MS = 250
_SETTLE_WAIT_MIN_MS = 500
_MAX_WAIT_MS = 1200.0
_SETTLE_UNCHANGED_CAP_MS = 400
_BATCH_CHANGE_THRESHOLD = 20.0
_DELAY_ACTIONS = frozenset({"move", "click", "drag", "scroll", "type_text", "key"})
_FAST_DELAY_ACTIONS = frozenset({"key", "type_text", "move"})
_BARE_MODIFIERS_RE = re.compile(r"^[\^!+~%]+$")
_CLICK_THEN_ACTIONS = frozenset(
    {
        "click",
        "left_click",
        "double",
        "double_click",
        "triple",
        "triple_click",
        "right",
        "right_click",
        "middle",
        "middle_click",
    }
)

_point_from = point_from
_frame_point = frame_point
_point_to_frame_xy = point_to_frame_xy


class GoalLoop:
    """Runs one goal as a bounded, serialized sequence of screen actions."""

    def __init__(
        self,
        backend: Any,
        planner: Any,
        locator: Optional[Any] = None,
        lease: Optional[Any] = None,
        owner: str = "cecli",
        task_id: str = "goal",
        lease_ttl_ms: int = 60000,
        timeout_s: Optional[float] = None,
        post_action_delay_ms: int = 0,
        stuck_repeat_limit: int = 3,
        debug: bool = False,
        sleep: Optional[Callable[[float], None]] = None,
        logger_override: Optional[logging.Logger] = None,
        observer: Optional[Callable[[str, dict[str, Any]], Any]] = None,
        visibility_fn: Optional[Callable[[ScreenFrame, str], Any]] = None,
        router: Optional[PlanRouter] = None,
        verify_done_fn: Optional[Callable[[ScreenFrame, GoalRequest], Any]] = None,
        steering_fn: Optional[Callable[[], list[str]]] = None,
        ask_fn: Optional[Callable[[str], Any]] = None,
        async_observe: bool = False,
        click_refine: bool = False,
        click_refine_window: int = DEFAULT_CLICK_REFINE_WINDOW,
        single_vlm: bool = False,
    ) -> None:
        self.backend = backend
        self.planner = planner
        self.locator = locator
        self.single_vlm = bool(single_vlm)
        self.lease = lease if lease is not None else InMemoryControlLease()
        self.owner = owner
        self.task_id = task_id
        self.lease_ttl_ms = lease_ttl_ms
        self.debug = debug
        self._sleep = sleep or time.sleep
        self._clock = time.monotonic
        self.timeout_s = timeout_s
        self.post_action_delay_ms = max(0, int(post_action_delay_ms))
        self.stuck_repeat_limit = max(1, int(stuck_repeat_limit))
        self._pending_frame: Optional[ScreenFrame] = None
        if self.planner is not None and callable(getattr(self.locator, "prefetch", None)):
            self.planner.on_target_streamed = self._prefetch_streamed_target
        self._pending_inspect: Optional[tuple[ScreenFrame, str]] = None
        self._cursor_point: Optional[Point] = None
        self._cursor_frame_xy: Optional[tuple[float, float]] = None
        self._last_clipboard: Optional[str] = None
        self._logger = logger_override or logger
        self._observer = observer
        self._visibility_fn = visibility_fn
        self._router = router if router is not None else PlanRouter()
        self._verify_done_fn = verify_done_fn
        self._steering_fn = steering_fn
        self._ask_fn = ask_fn

        self._last_step_settled = False
        self._last_active_window: Optional[str] = None
        self._window_last_frames: dict[str, bytes] = {}
        self._last_action_finished_at: Optional[float] = None
        self._last_action_wall_time: Optional[float] = None
        self.async_observe = bool(async_observe)
        self.click_refine = bool(click_refine)
        self.click_refine_window = max(3, int(click_refine_window))
        self._observe_executor: Optional[Any] = None
        self._next_observe_future: Optional[Any] = None

    def run(self, request: GoalRequest, cancel_event: Optional[Any] = None) -> GoalResult:
        """Execute ``request`` serially and return a compact result."""

        self._debug("goal_started", goal=request.goal, max_steps=request.max_steps)
        self._notify("goal_started", goal=request.goal, max_steps=request.max_steps)
        lease_info = self.lease.acquire(self.owner, self.task_id, self.lease_ttl_ms)
        steps: list[GoalStepResult] = []
        scratchpad: list[str] = []
        last_action: Optional[dict[str, Any]] = None
        self._reset_run_state()
        final_frame: Optional[ScreenFrame] = None
        status = "max_steps"
        summary = f"Reached max_steps={request.max_steps} without completing goal"

        started_at = self._clock()
        timeout_s = request.timeout_s if request.timeout_s is not None else self.timeout_s
        prev_observed_digest: Optional[bytes] = None
        tracker = _StuckTracker()
        counters = _RunCounters()
        active_plan: Optional[ActivePlan] = None
        pending_steering: list[str] = []
        renew_interval = max(0.5, self.lease_ttl_ms / 3000.0)
        before_action = self._make_before_action(
            cancel_event,
            lease_info,
            started_at=started_at,
            timeout_s=timeout_s,
            renew_interval=renew_interval,
        )

        try:
            for step_index in range(1, request.max_steps + 1):
                steering = pending_steering + self._drain_steering()
                pending_steering = []

                if steering:
                    active_plan = None
                    self._finish_planner_stream()
                    self._debug("steering", step=step_index, messages=steering)

                stop = before_action()
                if stop is not None:
                    status, summary = stop
                    break

                step_started_at = time.monotonic()
                observe_started_at = step_started_at
                lookahead_cancelled = False
                grounding_before = self._snapshot_grounding_stats()
                pending_frame = self._pending_frame
                self._pending_frame = None
                frame, visible_windows, active_window = self._observe_with_windows(pending_frame)
                observe_ms = max(0.0, (time.monotonic() - observe_started_at) * 1000.0)
                frame_fingerprint: Optional[bytes] = None
                elapsed_since_last_action_ms = (
                    max(0, int(round((time.monotonic() - self._last_action_finished_at) * 1000.0)))
                    if self._last_action_finished_at is not None
                    else None
                )

                if (
                    pending_frame is None
                    and active_window is not None
                    and self._last_active_window is not None
                    and active_window != self._last_active_window
                ):
                    self._last_step_settled = False

                if active_window is not None:
                    self._last_active_window = active_window
                    frame_fingerprint = self._remember_window_frame(active_window, frame)

                final_frame = frame
                if frame_fingerprint is None:
                    frame_fingerprint = frame_perceptual_digest(frame.png)

                frame_digest = frame_fingerprint

                if (
                    prev_observed_digest is not None
                    and last_action is not None
                    and last_action.get("action") != "wait"
                    and frame_fingerprints_match(frame_digest, prev_observed_digest)
                ):
                    last_action = dict(last_action, screen_unchanged=True)

                prev_observed_digest = frame_digest

                if getattr(self.planner, "lookahead_after_first_action", False):
                    check_fn = getattr(self.planner, "check_lookahead_frame", None)

                    if callable(check_fn):
                        cancelled = check_fn(
                            frame.png,
                            cursor_xy=self._cursor_frame_xy,
                            frame_size=(frame.width, frame.height),
                        )

                        if cancelled:
                            lookahead_cancelled = True
                            details = getattr(self.planner, "last_lookahead_cancel", None)
                            self._notify(
                                "lookahead_cancelled",
                                step=step_index,
                                last_action=last_action.get("action") if last_action else None,
                                **(details if isinstance(details, Mapping) else {}),
                            )
                inspect_frame: Optional[ScreenFrame] = None
                inspect_label: Optional[str] = None

                if self._pending_inspect is not None:
                    inspect_frame, inspect_label = self._pending_inspect
                    self._pending_inspect = None

                state = GoalState(
                    goal=request.goal,
                    success_criteria=request.success_criteria,
                    app=request.app,
                    inputs=request.inputs,
                    step=step_index,
                    max_steps=request.max_steps,
                    scratchpad=list(scratchpad),
                    last_action=last_action,
                    frame=frame,
                    inspect_frame=inspect_frame,
                    inspect_label=inspect_label,
                    steering=steering,
                    elapsed_since_last_action_ms=elapsed_since_last_action_ms,
                    cursor_xy=self._cursor_frame_xy,
                    windows=visible_windows,
                    active_window=active_window,
                    clipboard_preview=_format_clipboard_state(self._last_clipboard),
                )
                self._active_goal_state = state
                self._debug("step_started", step=step_index, frame_id=frame.frame_id)

                plan_started_at = time.monotonic()

                try:
                    action, active_plan, restart_step = self._select_action(
                        state,
                        active_plan,
                        step_index=step_index,
                        frame=frame,
                        visible_windows=visible_windows,
                        active_window=active_window,
                        counters=counters,
                    )
                except Exception as exc:
                    if _is_non_json_planner_error(exc) and counters.consecutive_non_json < 10:
                        counters.consecutive_non_json += 1
                        nudge = (
                            "Your previous response had no valid JSON actions. "
                            "Please add some JSON actions inline in your response, for example: "
                            '{"type":"click","target":"Save button"} or '
                            '{"type":"key","keys":"{ENTER}"} or '
                            '{"type":"done","summary":"task completed"}'
                        )
                        retry_step = GoalStepResult(
                            step=step_index,
                            action="planner",
                            status="retry",
                            frame_id=frame.frame_id,
                            message=nudge,
                        )
                        steps.append(retry_step)
                        last_action = {
                            "action": "planner",
                            "status": "retry",
                            "message": nudge,
                        }
                        self._notify("step_finished", step=step_index, result=retry_step.to_dict())
                        self._pending_frame = frame
                        continue

                    steps.append(
                        GoalStepResult(
                            step=step_index,
                            action="planner",
                            status="error",
                            frame_id=frame.frame_id,
                            message=f"{type(exc).__name__}: {exc}",
                        )
                    )
                    status = "failed"
                    summary = f"Planner failed: {exc}"
                    break

                plan_ms = max(0.0, (time.monotonic() - plan_started_at) * 1000.0)
                late_steering = self._drain_steering()

                if late_steering:
                    pending_steering.extend(late_steering)
                    active_plan = None
                    self._finish_planner_stream()
                    continue

                if restart_step:
                    continue

                stop = before_action()
                if stop is not None:
                    status, summary = stop
                    action_type = _action_type(action) or "unknown"
                    stopped_step = GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status=status,
                        frame_id=frame.frame_id,
                        message=summary,
                        action_input=_action_input_for_scratch(action_type, action),
                    )
                    steps.append(stopped_step)
                    self._notify("step_finished", step=step_index, result=stopped_step.to_dict())
                    break

                action_type = _action_type(action)
                self._notify(
                    "action_selected",
                    step=step_index,
                    frame_id=frame.frame_id,
                    active_window=active_window,
                    windows=visible_windows,
                    action=action_type,
                    payload=_sanitize_action(action),
                )

                if action_type is None:
                    steps.append(
                        GoalStepResult(
                            step=step_index,
                            action="unknown",
                            status="error",
                            frame_id=frame.frame_id,
                            message="planner returned an action without a type",
                        )
                    )
                    status = "failed"
                    summary = "Planner returned an action without a type"
                    break

                action_signature = _action_signature(action)
                stuck_reason = self._update_stuck_tracker(
                    action_type, action_signature, frame_digest, tracker
                )

                if stuck_reason is not None:
                    warning_message = f"Warning: {stuck_reason} [ref: {secrets.token_hex(4)}]"
                    stuck_step = GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="warning",
                        frame_id=frame.frame_id,
                        message=warning_message,
                        action_input=_action_input_for_scratch(action_type, action),
                    )
                    steps.append(stuck_step)
                    self._notify("step_finished", step=step_index, result=stuck_step.to_dict())
                    discard_queued = getattr(self.planner, "discard_queued_actions", None)

                    if callable(discard_queued):
                        discard_queued(reason="stuck_warning")

                    tracker.stuck_count = 0
                    tracker.last_frame_digest = None
                    tracker.last_action_signature = None
                    tracker.state_action_counts.clear()
                    tracker.recent_actions.clear()
                    tracker.recent_frames.clear()
                    last_action = {
                        "action": action_type,
                        "status": "warning",
                        "message": warning_message,
                        "frame_id": frame.frame_id,
                    }
                    prev_observed_digest = frame_digest
                    continue

                self._maybe_prefetch(state, action_type, action)
                self._last_step_refine_ms = 0.0
                execute_started_at = time.monotonic()
                step_result, terminal = self._execute_action_safely(
                    step_index,
                    action_type,
                    action,
                    frame,
                    request,
                    before_action=before_action,
                )
                execute_finished_at = time.monotonic()
                execute_ms = max(0.0, (execute_finished_at - execute_started_at) * 1000.0)
                self._last_action_finished_at = execute_finished_at
                self._last_action_wall_time = self._clock()
                last_action = self._record_step_result(
                    step_result,
                    step_index=step_index,
                    action_type=action_type,
                    frame=frame,
                    steps=steps,
                    scratchpad=scratchpad,
                )

                step_msg = (step_result.message or "").lower()
                copy_failed = "clipboard: empty" in step_msg or "clipboard: unchanged" in step_msg

                if step_result.status != "ok" or copy_failed:
                    discard_queued = getattr(self.planner, "discard_queued_actions", None)

                    if callable(discard_queued):
                        discard_queued(
                            reason="clipboard_copy_failed" if copy_failed else "step_error"
                        )

                delay_started_at = time.monotonic()
                skipped_delay_for_queue = False

                if terminal is not None:
                    self._emit_step_timing(
                        step_index=step_index,
                        action_type=action_type,
                        status=step_result.status,
                        frame=frame,
                        frame_unchanged=bool(last_action.get("screen_unchanged")),
                        observe_ms=observe_ms,
                        plan_ms=plan_ms,
                        execute_ms=execute_ms,
                        delay_ms=0.0,
                        total_ms=max(0.0, (time.monotonic() - step_started_at) * 1000.0),
                        elapsed_since_last_action_ms=elapsed_since_last_action_ms,
                        lookahead_cancelled=lookahead_cancelled,
                        grounding_before=grounding_before,
                    )
                    status, summary = terminal
                    break

                if (
                    (
                        action_type in ("key", "type_text")
                        or (
                            action_type == "focus_window"
                            and bool((step_result.result or {}).get("skipped"))
                        )
                    )
                    and step_result.status == "ok"
                    and self._pending_frame is None
                    and getattr(self.planner, "has_queued_deterministic_action", lambda: False)()
                ):
                    self._pending_frame = frame
                    skipped_delay_for_queue = True

                if not skipped_delay_for_queue:
                    self._maybe_delay_after_action(
                        step_result, action_type, frame=frame, action=action
                    )

                    if self.async_observe and self._pending_frame is None:
                        self._schedule_next_observe()

                delay_ms = max(0.0, (time.monotonic() - delay_started_at) * 1000.0)
                self._emit_step_timing(
                    step_index=step_index,
                    action_type=action_type,
                    status=step_result.status,
                    frame=frame,
                    frame_unchanged=bool(last_action.get("screen_unchanged")),
                    observe_ms=observe_ms,
                    plan_ms=plan_ms,
                    execute_ms=execute_ms,
                    delay_ms=delay_ms,
                    total_ms=max(0.0, (time.monotonic() - step_started_at) * 1000.0),
                    elapsed_since_last_action_ms=elapsed_since_last_action_ms,
                    lookahead_cancelled=lookahead_cancelled,
                    grounding_before=grounding_before,
                )

                if skipped_delay_for_queue:
                    continue
        finally:
            self._shutdown_observe_executor()
            self._finish_planner_stream()
            self.lease.release(lease_info)

        return self._build_goal_result(
            status=status,
            summary=summary,
            steps=steps,
            final_frame=final_frame,
            started_at=started_at,
            counters=counters,
        )

    def _ensure_observe_executor(self) -> Any:
        if self._observe_executor is None:
            from concurrent.futures import ThreadPoolExecutor

            self._observe_executor = ThreadPoolExecutor(max_workers=2)

        return self._observe_executor

    def _schedule_next_observe(self) -> None:
        if not self.async_observe or self._next_observe_future is not None:
            return

        executor = self._ensure_observe_executor()
        has_windows = callable(getattr(self.backend, "windows", None))

        frame_future = executor.submit(self.backend.observe)
        windows_future = (
            executor.submit(_list_backend_windows, self.backend) if has_windows else None
        )

        def _capture() -> tuple[ScreenFrame, Optional[list[str]], Optional[str]]:
            frame = frame_future.result()

            if windows_future is None:
                return frame, None, None

            visible_windows, active_window = windows_future.result()
            return frame, visible_windows, active_window

        self._next_observe_future = executor.submit(_capture)

    def _prefetch_streamed_target(self, target: str, frame_png: Optional[bytes]) -> None:
        prefetch = getattr(self.locator, "prefetch", None)
        state = self._active_goal_state

        if not callable(prefetch) or state is None or not target:
            return

        frame = state.frame

        if frame is None:
            return

        if frame_png is not None and frame.png != frame_png:
            return

        try:
            prefetch(frame, target)
        except Exception:
            pass

    def _shutdown_observe_executor(self) -> None:
        self._next_observe_future = None
        executor = self._observe_executor
        self._observe_executor = None

        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    def _observe_with_windows(
        self, existing_frame: Optional[ScreenFrame] = None
    ) -> tuple[ScreenFrame, Optional[list[str]], Optional[str]]:
        """Capture a frame and window list concurrently, or reuse ``existing_frame``."""

        if existing_frame is not None:
            self._next_observe_future = None
            visible_windows, active_window = _list_backend_windows(self.backend)
            return existing_frame, visible_windows, active_window

        if self._next_observe_future is not None:
            future = self._next_observe_future
            self._next_observe_future = None
            return future.result()

        if not callable(getattr(self.backend, "windows", None)):
            return self.backend.observe(), None, None

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as executor:
            frame_future = executor.submit(self.backend.observe)
            windows_future = executor.submit(_list_backend_windows, self.backend)
            frame = frame_future.result()
            visible_windows, active_window = windows_future.result()

        return frame, visible_windows, active_window

    def _prefetch_mid_batch(self, frame: ScreenFrame, wait_action: Mapping[str, Any]) -> None:
        """Start speculative planning on a fresh frame before a trailing batch wait."""

        if not getattr(self.planner, "lookahead_after_first_action", False):
            return

        state = self._active_goal_state

        if state is None:
            return

        start_fn = getattr(self.planner, "start_lookahead", None)

        if not callable(start_fn):
            return

        from dataclasses import replace

        fresh_state = replace(state, frame=frame)
        start_fn(fresh_state, executing_action=wait_action, queued_actions=[])

    def _notify(self, event: str, **fields: Any) -> None:
        """Send a best-effort progress event to the optional observer."""

        if self._observer is None:
            return

        try:
            self._observer(event, fields)
        except Exception:
            pass

    def _drain_steering(self) -> list[str]:
        if self._steering_fn is None:
            return []

        try:
            raw = self._steering_fn()
        except Exception:
            return []

        if isinstance(raw, str):
            raw = [raw]

        if not raw:
            return []

        return [str(item).strip() for item in raw if str(item).strip()]

    def _next_action(self, state: GoalState) -> Mapping[str, Any]:
        if hasattr(self.planner, "next_action"):
            action = self.planner.next_action(state)
        elif callable(self.planner):
            action = self.planner(state)
        else:
            raise TypeError("planner must define next_action(state) or be callable")

        if not isinstance(action, Mapping):
            raise TypeError("planner action must be a mapping")

        return action

    def _execute_action(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        before_action: Optional[Callable[[], Optional[tuple[str, str]]]] = None,
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        """Dispatch one action mapping to its action handler."""

        def stop_check() -> Optional[tuple[str, str]]:
            return before_action() if before_action is not None else None

        if action_type not in ("wait", "batch"):
            self._last_step_settled = False
            self._pending_frame = None

        if action_type == "batch":
            return self._execute_batch(
                step_index,
                action_type,
                action,
                frame,
                request,
                stop_check=stop_check,
                before_action=before_action,
            )

        if action_type == "move":
            return self._execute_move(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "click":
            return self._execute_click(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "drag":
            return self._execute_drag(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "select":
            return self._execute_select(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "scroll":
            return self._execute_scroll(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "type_text":
            return self._execute_type_text(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "key":
            return self._execute_key(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "inspect":
            return self._execute_inspect(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "focus_window":
            return self._execute_focus_window(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "launch_app":
            return self._execute_launch_app(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "wait":
            return self._execute_wait(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "done":
            return self._execute_done(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type in ("message", "ask"):
            return self._execute_ask(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "note":
            note_text = str(
                action.get("text") or action.get("note") or action.get("message") or ""
            ).strip()

            if not note_text:
                return (
                    _step_error(step_index, action_type, frame, "note requires non-empty text"),
                    None,
                )

            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    message=note_text,
                    frame_id=frame.frame_id,
                    action_input={"text": note_text},
                ),
                None,
            )

        if action_type == "clear":
            return self._execute_clear(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        return (
            _step_error(
                step_index,
                action_type,
                frame,
                f"unknown action type {action_type!r}; emit a valid action like "
                '{"type":"click","target":"..."}, {"type":"key","keys":"..."}, or {"actions":[...]}',
            ),
            None,
        )

    def _check_batch_assertion(
        self,
        expect_spec: Any,
        before_frame: ScreenFrame,
        before_window: Optional[str],
    ) -> tuple[Optional[str], ScreenFrame, Optional[str]]:
        """Evaluate an optional per-step batch assertion after a sub-action."""

        checks: dict[str, Any] = {}

        if isinstance(expect_spec, str):
            raw_items = [expect_spec]
        elif isinstance(expect_spec, (list, tuple)):
            raw_items = [str(item) for item in expect_spec]
        elif isinstance(expect_spec, Mapping):
            raw_items = []
            checks = dict(expect_spec)
        else:
            return None, before_frame, before_window

        for item in raw_items:
            text = item.strip()

            if not text:
                continue

            lowered = text.lower()

            if lowered in {"window_changed", "screen_changed"}:
                checks[lowered] = True
            elif lowered.startswith("active_window_contains:"):
                checks["active_window_contains"] = text.split(":", 1)[1].strip()

        if not checks:
            return None, before_frame, before_window

        after_frame, _visible_windows, after_window = self._observe_with_windows()

        if checks.get("window_changed"):
            changed = bool(after_window and after_window != before_window)

            if not changed:
                return (
                    f"expected window_changed (still {after_window or before_window!r})",
                    after_frame,
                    after_window,
                )

        if checks.get("screen_changed"):
            diff = _frame_diff_score(before_frame, after_frame)

            if diff < 0.5 and before_frame.png == after_frame.png:
                return "expected screen_changed (frame unchanged)", after_frame, after_window

        needle = checks.get("active_window_contains")

        if isinstance(needle, str) and needle:
            if needle.lower() not in (after_window or "").lower():
                return (
                    f"expected active_window_contains {needle!r} (got {after_window!r})",
                    after_frame,
                    after_window,
                )

        return None, after_frame, after_window

    def _execute_batch(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
        before_action: Optional[Callable[[], Optional[tuple[str, str]]]] = None,
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        sub_actions = action.get("actions")

        if not isinstance(sub_actions, list) or not sub_actions:
            return (
                _step_error(
                    step_index, action_type, frame, "batch requires a non-empty actions list"
                ),
                None,
            )

        sub_results: list[GoalStepResult] = []
        terminal_result: Optional[tuple[str, str]] = None
        capped = sub_actions[:5]
        current_frame = frame
        prev_sub_type: Optional[str] = None
        prev_sub_action: Optional[Mapping[str, Any]] = None
        interrupted_reason: Optional[str] = None
        assertion_failed = False

        for sub_index, sub_action in enumerate(capped):
            if sub_index > 0:
                stop = stop_check()

                if stop is not None:
                    terminal_result = stop
                    break

            if not isinstance(sub_action, Mapping):
                sub_results.append(
                    _step_error(step_index, "unknown", frame, "batch item must be an object")
                )
                break

            sub_type = _action_type(sub_action)

            if sub_type is None or sub_type == "batch":
                sub_results.append(
                    _step_error(
                        step_index,
                        sub_type or "unknown",
                        frame,
                        "batch item requires a non-batch action type",
                    )
                )
                break

            if sub_index > 0 and _needs_fresh_subframe(sub_type, sub_action):
                fresh_frame = self.backend.observe()
                diff_score = _frame_diff_score(current_frame, fresh_frame)

                if (
                    (
                        sub_type in {"type_text", "click", "key"}
                        or (
                            sub_type == "move"
                            and str(sub_action.get("then") or "")
                            .strip()
                            .lower()
                            .replace("-", "_")
                            .replace(" ", "_")
                            in {"click", "double_click", "triple_click", "right_click", "select"}
                        )
                    )
                    and diff_score >= _BATCH_CHANGE_THRESHOLD
                    and not _batch_change_exempt(prev_sub_type, prev_sub_action)
                ):
                    current_frame = fresh_frame
                    self._pending_frame = fresh_frame
                    interrupted_reason = "batch interrupted: unexpected screen change"
                    break

                current_frame = fresh_frame

            prev_sub_type = sub_type
            prev_sub_action = sub_action
            if (
                sub_index > 0
                and sub_index == len(capped) - 1
                and sub_type == "wait"
                and all(item.status == "ok" for item in sub_results)
            ):
                self._prefetch_mid_batch(current_frame, sub_action)

            expect_spec = sub_action.get("expect")
            before_window: Optional[str] = None

            if expect_spec:
                before_window = getattr(self, "_last_active_window", None)

            sub_step, sub_terminal = self._execute_action(
                step_index,
                sub_type,
                sub_action,
                current_frame,
                request,
                before_action=before_action,
            )
            sub_results.append(sub_step)

            if sub_terminal is not None:
                terminal_result = sub_terminal
                break

            if sub_step.status != "ok":
                break

            sub_msg = (sub_step.message or "").lower()

            if "clipboard: empty" in sub_msg or "clipboard: unchanged" in sub_msg:
                remaining = len(capped) - sub_index - 1
                interrupted_reason = "batch interrupted: clipboard copy failed" + (
                    f" (skipped {remaining} remaining action(s))" if remaining > 0 else ""
                )
                break

            if expect_spec:
                assertion_error, after_frame, after_window = self._check_batch_assertion(
                    expect_spec,
                    current_frame,
                    before_window,
                )

                if after_window is not None:
                    self._last_active_window = after_window

                current_frame = after_frame

                if assertion_error is not None:
                    self._pending_frame = after_frame
                    remaining = len(capped) - sub_index - 1
                    interrupted_reason = f"batch assertion failed: {assertion_error}" + (
                        f" (skipped {remaining} remaining action(s))" if remaining > 0 else ""
                    )
                    assertion_failed = True
                    break

            if (
                sub_index < len(capped) - 1
                and sub_type in _DELAY_ACTIONS
                and self.post_action_delay_ms
            ):
                sub_delay_ms = _post_action_delay_ms_for(
                    self.post_action_delay_ms, sub_type, sub_action
                )

                if sub_delay_ms > 0:
                    self._sleep(sub_delay_ms / 1000.0)

        last_sub = sub_results[-1] if sub_results else None
        all_ok = all(item.status == "ok" for item in sub_results)
        summary_parts = [
            f"{item.action}({item.status})" + (f": {item.message}" if item.message else "")
            for item in sub_results
        ]

        if interrupted_reason is not None:
            summary_parts.append(interrupted_reason)
        merged_location = _merge_location_metadata(*(item.location for item in sub_results))
        final_status = (
            terminal_result[0]
            if terminal_result is not None
            else (
                "failed"
                if assertion_failed
                else ("ok" if all_ok else (last_sub.status if last_sub else "error"))
            )
        )

        return (
            GoalStepResult(
                step=step_index,
                action="batch",
                status="done" if final_status == "completed" else final_status,
                target=next((item.target for item in reversed(sub_results) if item.target), None),
                resolved_point=next(
                    (item.resolved_point for item in reversed(sub_results) if item.resolved_point),
                    None,
                ),
                confidence=next(
                    (
                        item.confidence
                        for item in reversed(sub_results)
                        if item.confidence is not None
                    ),
                    None,
                ),
                result={
                    "action": "batch",
                    "ok": all_ok,
                    "count": len(sub_results),
                    **({"interrupted": True} if interrupted_reason is not None else {}),
                },
                frame_id=current_frame.frame_id,
                message="; ".join(summary_parts),
                action_input={
                    "actions": [
                        {
                            "action": item.action,
                            "status": item.status,
                            **({"input": item.action_input} if item.action_input else {}),
                        }
                        for item in sub_results
                    ]
                },
                location=merged_location,
            ),
            terminal_result,
        )

    def _execute_move(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        from concurrent.futures import ThreadPoolExecutor

        description = action.get("target") or action.get("description")
        point_value = action.get("point")
        norm_xy = _parse_inline_norm1000(action.get("x"), action.get("y"))
        then_raw = action.get("then")
        then_action = str(then_raw or "none").strip().lower().replace("-", "_").replace(" ", "_")

        if then_action == "scroll" and action.get("until"):
            return self._execute_scroll(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if norm_xy is None and not description and point_value is None and then_action != "scroll":
            return (
                _step_error(step_index, action_type, frame, "move requires a target description"),
                None,
            )

        located: Optional[LocatedPoint] = None
        target_desc: Optional[str] = None
        near_cursor = bool(action.get("near_cursor"))
        prefetched_select_end: Optional[tuple[str, LocatedPoint, int, int]] = None
        frame_xy: Optional[tuple[float, float]] = (
            self._cursor_frame_xy if then_action == "scroll" else None
        )
        point: Optional[Point] = self._cursor_point if then_action == "scroll" else None

        if norm_xy is not None:
            nx, ny = norm_xy
            fx = max(0.0, min(float(frame.width - 1), (nx / 1000.0) * float(frame.width)))
            fy = max(0.0, min(float(frame.height - 1), (ny / 1000.0) * float(frame.height)))
            target_desc = str(description).strip() if description else None
            is_placeholder = _is_placeholder_target_description(target_desc)

            if (
                self.single_vlm
                and then_action in _CLICK_THEN_ACTIONS
                and (not target_desc or is_placeholder)
            ):
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM click actions require a plain-language target description "
                        "with normalized 0..1000 x/y coordinates",
                    ),
                    None,
                )

            if (
                target_desc
                and not is_placeholder
                and then_action != "scroll"
                and self.locator is not None
                and frame.png
            ):
                crop_frame, crop_left, crop_top = _crop_quarter_frame_around(frame, (fx, fy))
                parallel_end: Optional[tuple[str, ScreenFrame, int, int]] = None

                if then_action == "select":
                    end_value_pf = action.get("end")
                    end_norm_pf = _parse_norm1000_spec(end_value_pf)
                    raw_end_desc_pf = (
                        (end_value_pf.get("target") or end_value_pf.get("description"))
                        if isinstance(end_value_pf, Mapping)
                        else None
                    )
                    raw_end_desc_pf = (
                        raw_end_desc_pf or action.get("end_target") or action.get("end_description")
                    )
                    end_desc_pf = str(raw_end_desc_pf).strip() if raw_end_desc_pf else None

                    if (
                        end_norm_pf is not None
                        and end_desc_pf
                        and not _is_placeholder_target_description(end_desc_pf)
                    ):
                        end_xy_pf = _norm1000_frame_xy(frame, end_norm_pf)
                        end_crop_pf, end_left_pf, end_top_pf = _crop_quarter_frame_around(
                            frame, end_xy_pf
                        )
                        parallel_end = (end_desc_pf, end_crop_pf, end_left_pf, end_top_pf)

                if parallel_end is not None:

                    end_desc_pf, end_crop_pf, end_left_pf, end_top_pf = parallel_end
                    refine_before = getattr(self, "_last_step_refine_ms", 0.0)
                    wall_started = time.monotonic()

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        start_future = pool.submit(self._locate_target, crop_frame, target_desc)
                        end_future = pool.submit(self._locate_target, end_crop_pf, end_desc_pf)
                        located = start_future.result()
                        end_located_pf = end_future.result()

                    self._last_step_refine_ms = refine_before + max(
                        0.0, (time.monotonic() - wall_started) * 1000.0
                    )
                    prefetched_select_end = (
                        end_desc_pf,
                        end_located_pf,
                        end_left_pf,
                        end_top_pf,
                    )
                else:
                    located = self._locate_target(crop_frame, target_desc)
                stop = stop_check()

                if stop is not None:
                    return (
                        _step_stopped(step_index, action_type, frame, stop, target=target_desc),
                        stop,
                    )

                fx = max(0.0, min(float(frame.width - 1), float(crop_left) + located.x))
                fy = max(0.0, min(float(frame.height - 1), float(crop_top) + located.y))

            frame_xy = (fx, fy)
            point = _frame_point(frame, fx, fy)
        elif description:
            if self.single_vlm:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM mode requires normalized 0..1000 x/y coordinates for move targets",
                    ),
                    None,
                )
            target_desc = str(description)
            located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

            frame_xy = (located.x, located.y)
            point = _frame_point(frame, located.x, located.y)
        elif point_value is not None:
            raw_point = _point_from(point_value)
            frame_xy = (float(raw_point.x), float(raw_point.y))
            point = _frame_point(frame, raw_point.x, raw_point.y)

        refine_meta = None

        if then_action in _CLICK_THEN_ACTIONS and frame_xy is not None:
            frame_xy, refine_meta = self._refine_click_frame_xy(frame, frame_xy)
            point = _frame_point(frame, frame_xy[0], frame_xy[1])

        if then_action in ("", "none", "hover"):
            result = self.backend.move(point)
            then_action = "none"
        elif then_action in ("click", "left_click"):
            result = self.backend.click(point, button="left", count=1)
        elif then_action in ("double", "double_click"):
            result = self.backend.click(point, button="left", count=2)
        elif then_action in ("triple", "triple_click"):
            result = self.backend.click(point, button="left", count=3)
        elif then_action in ("right", "right_click"):
            result = self.backend.click(point, button="right", count=1)
        elif then_action in ("middle", "middle_click"):
            result = self.backend.click(point, button="middle", count=1)
        elif then_action == "scroll":
            direction = str(action.get("direction") or "").strip().lower()

            if not direction:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "move with then='scroll' requires a direction",
                    ),
                    None,
                )

            amount = action.get("amount", 5)
            result = self.backend.scroll(direction, amount, point=point)
        elif then_action == "select":
            end_value = action.get("end") if "end" in action else action.get("to")

            if end_value is None and (
                action.get("end_x") is not None or action.get("end_y") is not None
            ):
                end_value = {"x": action.get("end_x"), "y": action.get("end_y")}

            if end_value is None:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "move with then='select' requires an 'end' target",
                    ),
                    None,
                )

            end_desc: Optional[str] = None
            end_norm: Optional[tuple[float, float]] = None
            end_located: Optional[LocatedPoint] = None

            if self.single_vlm:
                end_norm = _parse_norm1000_spec(end_value)

                if end_norm is None:
                    return (
                        _step_error(
                            step_index,
                            action_type,
                            frame,
                            "single-VLM mode requires normalized 0..1000 start/end coordinates for select",
                        ),
                        None,
                    )

                raw_end_desc = (
                    (end_value.get("target") or end_value.get("description"))
                    if isinstance(end_value, Mapping)
                    else None
                )
                raw_end_desc = (
                    raw_end_desc or action.get("end_target") or action.get("end_description")
                )
                end_desc = str(raw_end_desc).strip() if raw_end_desc else None
                end_xy = _norm1000_frame_xy(frame, end_norm)

                if (
                    end_desc
                    and not _is_placeholder_target_description(end_desc)
                    and self.locator is not None
                    and frame.png
                ):
                    if prefetched_select_end is not None:
                        _, end_located, end_crop_left, end_crop_top = prefetched_select_end
                    else:
                        end_crop_frame, end_crop_left, end_crop_top = _crop_quarter_frame_around(
                            frame, end_xy
                        )
                        end_located = self._locate_target(end_crop_frame, end_desc)
                    stop = stop_check()

                    if stop is not None:
                        return (
                            _step_stopped(step_index, action_type, frame, stop, target=end_desc),
                            stop,
                        )

                    end_xy = (
                        max(
                            0.0,
                            min(
                                float(frame.width - 1),
                                float(end_crop_left) + end_located.x,
                            ),
                        ),
                        max(
                            0.0,
                            min(
                                float(frame.height - 1),
                                float(end_crop_top) + end_located.y,
                            ),
                        ),
                    )

                end_point = _frame_point(frame, end_xy[0], end_xy[1])
            else:
                end_desc = str(end_value)
                end_located = self._locate_target(frame, end_desc, near_cursor=False)
                stop = stop_check()

                if stop is not None:
                    return (
                        _step_stopped(step_index, action_type, frame, stop, target=end_desc),
                        stop,
                    )

                end_xy = (end_located.x, end_located.y)
                end_point = _frame_point(frame, end_xy[0], end_xy[1])

            select_fn = getattr(self.backend, "select", None)
            result = (
                select_fn(point, end_point)
                if callable(select_fn)
                else self.backend.drag(point, end_point)
            )

            if bool(action.get("copy")):
                copy_res = self.backend.key("^c")
                result = copy_res if not getattr(copy_res, "delivered", True) else result

            point = end_point
            frame_xy = end_xy
        else:
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    f"unsupported move then={then_raw!r}; use none, click, double_click, "
                    "triple_click, right_click, select, or scroll",
                ),
                None,
            )
        if point is not None and frame_xy is not None:
            self._remember_cursor(point, frame_xy)

        action_input: dict[str, Any] = {}

        if target_desc:
            action_input["target"] = target_desc
        elif point is not None:
            action_input["point"] = point.to_dict()

        if then_action != "none":
            action_input["then"] = then_action

        if then_action == "scroll":
            action_input["direction"] = direction
            action_input["amount"] = amount

        if then_action == "select":
            if end_norm is not None and end_desc is not None:
                action_input["end"] = {
                    "x": end_norm[0],
                    "y": end_norm[1],
                    "target": end_desc,
                }
            elif end_desc is not None:
                action_input["end"] = end_desc
            elif end_norm is not None:
                action_input["end"] = {"x": end_norm[0], "y": end_norm[1]}

            if bool(action.get("copy")):
                action_input["copy"] = True

        if near_cursor:
            action_input["near_cursor"] = True

        if refine_meta is not None:
            action_input["refine"] = refine_meta

        step_result = _step_from_result(
            step_index,
            action_type,
            frame,
            result,
            target=target_desc,
            point=point,
            confidence=located.confidence if located is not None else None,
            action_input=action_input,
            location=_location_metadata(located),
        )

        if then_action == "select" and bool(action.get("copy")):
            self._last_clipboard = _append_clipboard_feedback(
                step_result,
                "^c",
                self.backend,
                self._sleep,
                previous_clipboard=self._last_clipboard,
            )

        return step_result, None

    def _execute_click(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        description = action.get("target") or action.get("description")
        norm_xy = _parse_inline_norm1000(action.get("x"), action.get("y"))

        if norm_xy is None and self.single_vlm:
            norm_xy = _parse_norm1000_spec(action.get("point"))

        button = str(action.get("button", "left"))
        count = int(action.get("count", 1))
        near_cursor = bool(action.get("near_cursor"))
        located = None
        target_desc = None

        if norm_xy is not None:
            nx, ny = norm_xy
            frame_xy = _norm1000_frame_xy(frame, norm_xy)
            point = _frame_point(frame, frame_xy[0], frame_xy[1])
            target_desc = str(description).strip() if description else None

            if self.single_vlm and (
                not target_desc or _is_placeholder_target_description(target_desc)
            ):
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM click actions require a plain-language target description "
                        "with normalized 0..1000 x/y coordinates",
                    ),
                    None,
                )

            if (
                target_desc
                and not _is_placeholder_target_description(target_desc)
                and self.locator is not None
                and frame.png
            ):
                crop_frame, crop_left, crop_top = _crop_quarter_frame_around(frame, frame_xy)
                located = self._locate_target(crop_frame, target_desc)
                stop = stop_check()

                if stop is not None:
                    return (
                        _step_stopped(step_index, action_type, frame, stop, target=target_desc),
                        stop,
                    )

                frame_xy = (
                    max(
                        0.0,
                        min(float(frame.width - 1), float(crop_left) + located.x),
                    ),
                    max(
                        0.0,
                        min(float(frame.height - 1), float(crop_top) + located.y),
                    ),
                )
                point = _frame_point(frame, frame_xy[0], frame_xy[1])

            action_input = {"button": button, "count": count}

            if target_desc:
                action_input["target"] = target_desc
            else:
                action_input["x"] = nx
                action_input["y"] = ny

            if near_cursor:
                action_input["near_cursor"] = True
        elif not description:
            if self._cursor_point is None:
                return _step_error(step_index, action_type, frame, "click requires a target"), None

            point = self._cursor_point
            frame_xy = self._cursor_frame_xy
            action_input = {"at_cursor": True, "button": button, "count": count}
        else:
            if self.single_vlm:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM mode requires normalized 0..1000 x/y coordinates for clicks",
                    ),
                    None,
                )

            target_desc = str(description)

            if button == "left" and count == 1 and "taskbar" in target_desc.lower():
                matched_window = _match_open_window_from_taskbar_target(self.backend, target_desc)

                if matched_window is not None:
                    return self._execute_focus_window(
                        step_index,
                        "focus_window",
                        {"window": matched_window},
                        frame,
                        request,
                        stop_check=stop_check,
                    )
            located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

            frame_xy = (located.x, located.y)
            point = _frame_point(frame, located.x, located.y)
            action_input = {"target": target_desc, "button": button, "count": count}

            if near_cursor:
                action_input["near_cursor"] = True

        refine_meta = None

        if frame_xy is not None:
            frame_xy, refine_meta = self._refine_click_frame_xy(frame, frame_xy)

            if refine_meta is not None:
                point = _frame_point(frame, frame_xy[0], frame_xy[1])
                action_input["refine"] = refine_meta

        result = self.backend.click(point, button=button, count=count)
        self._remember_cursor(point, frame_xy)

        return (
            _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=target_desc,
                point=point,
                confidence=located.confidence if located is not None else None,
                action_input=action_input,
                location=_location_metadata(located),
            ),
            None,
        )

    def _execute_drag(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        start_value = action.get("start") if "start" in action else action.get("from")
        end_value = action.get("end") if "end" in action else action.get("to")

        if start_value is None and (
            action.get("from_x") is not None or action.get("from_y") is not None
        ):
            start_value = {"x": action.get("from_x"), "y": action.get("from_y")}

        if end_value is None and (
            action.get("end_x") is not None or action.get("end_y") is not None
        ):
            end_value = {"x": action.get("end_x"), "y": action.get("end_y")}

        if end_value is None:
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    "drag requires start and end; to copy visible text use "
                    '{"select":[x1,y1,x2,y2]} or move with then="triple_click" then ^c',
                ),
                None,
            )

        from_cursor = False

        if self.single_vlm:
            end_norm = _parse_norm1000_spec(end_value)

            if end_norm is None:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM mode requires normalized 0..1000 start/end coordinates for drag",
                    ),
                    None,
                )

            end_xy = _norm1000_frame_xy(frame, end_norm)
            end = _frame_point(frame, end_xy[0], end_xy[1])
            end_target = None
            end_located = None

            if start_value is None:
                if self._cursor_point is None:
                    return (
                        _step_error(step_index, action_type, frame, "drag requires start and end"),
                        None,
                    )

                start = self._cursor_point
                start_target = None
                start_located = None
                from_cursor = True
            else:
                start_norm = _parse_norm1000_spec(start_value)

                if start_norm is None:
                    return (
                        _step_error(
                            step_index,
                            action_type,
                            frame,
                            "single-VLM mode requires normalized 0..1000 start/end coordinates for drag",
                        ),
                        None,
                    )

                start_xy = _norm1000_frame_xy(frame, start_norm)
                start = _frame_point(frame, start_xy[0], start_xy[1])
                start_target = None
                start_located = None
        elif start_value is None:
            if self._cursor_point is None:
                return (
                    _step_error(step_index, action_type, frame, "drag requires start and end"),
                    None,
                )

            start = self._cursor_point
            start_target = None
            start_located = None
            from_cursor = True
            end, end_target, end_located = self._resolve_plan_point(frame, end_value)
        elif (
            isinstance(start_value, str)
            and start_value.strip()
            and isinstance(end_value, str)
            and end_value.strip()
        ):
            start_desc = start_value.strip()
            end_desc = end_value.strip()
            start_located, end_located = self._resolve_drag_descriptions(
                frame, start_desc, end_desc
            )
            start_target = start_desc
            end_target = end_desc
            start = _frame_point(frame, start_located.x, start_located.y)
            end = _frame_point(frame, end_located.x, end_located.y)
        else:
            start, start_target, start_located = self._resolve_plan_point(frame, start_value)
            end, end_target, end_located = self._resolve_plan_point(frame, end_value)
        stop = stop_check()

        if stop is not None:
            return _step_stopped(step_index, action_type, frame, stop, target=start_target), stop

        duration_ms = int(action.get("duration_ms", 250))
        result = self.backend.drag(start, end, duration_ms=duration_ms)
        self._remember_cursor(end, _point_to_frame_xy(frame, end))
        action_input: dict[str, Any] = {
            "start": start.to_dict(),
            "end": end.to_dict(),
            "duration_ms": duration_ms,
        }

        if from_cursor:
            action_input["from_cursor"] = True

        if start_target:
            action_input["start_target"] = start_target

        if end_target:
            action_input["end_target"] = end_target

        return (
            _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=start_target or end_target,
                point=start,
                action_input=action_input,
                location=_merge_location_metadata(
                    _location_metadata(start_located),
                    _location_metadata(end_located),
                ),
            ),
            None,
        )

    def _execute_select(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        from cecli.helpers.ocr import extract_text_from_box

        box_raw = action.get("box") or action.get("bbox")
        box: Optional[tuple[float, float, float, float]] = None

        if isinstance(box_raw, (list, tuple)) and len(box_raw) == 4:
            try:
                x1_n, y1_n, x2_n, y2_n = (max(0.0, min(1000.0, float(v))) for v in box_raw)
                if x1_n > x2_n:
                    x1_n, x2_n = x2_n, x1_n
                if y1_n > y2_n:
                    y1_n, y2_n = y2_n, y1_n
                box = (x1_n, y1_n, x2_n, y2_n)
            except (TypeError, ValueError):
                box = None

        if box is None:
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    'select requires a normalized 0..1000 bounding box: {"select":[x1,y1,x2,y2]}',
                ),
                None,
            )

        if not frame.png:
            return (
                _step_error(step_index, action_type, frame, "select requires a captured frame"),
                None,
            )

        target_desc = str(action.get("target") or "").strip() or None
        raw_copy = action.get("copy", True)
        copy_to_clipboard = True if raw_copy is None else bool(raw_copy)
        stop = stop_check()

        if stop is not None:
            return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

        ocr_png = frame.png
        ocr_box: tuple[float, float, float, float] = box
        crop_fn = getattr(self.backend, "observe_crop", None)

        if callable(crop_fn) and frame.width > 0 and frame.height > 0:
            top_left = _frame_point(
                frame,
                (box[0] / 1000.0) * frame.width,
                (box[1] / 1000.0) * frame.height,
            )
            bottom_right = _frame_point(
                frame,
                (box[2] / 1000.0) * frame.width,
                (box[3] / 1000.0) * frame.height,
            )
            bounds_min = _frame_point(frame, 0.0, 0.0)
            bounds_max = _frame_point(frame, float(frame.width), float(frame.height))
            pad_x = 16
            pad_y = 16
            left = max(bounds_min.x, top_left.x - pad_x)
            top = max(bounds_min.y, top_left.y - pad_y)
            right = min(bounds_max.x, bottom_right.x + pad_x)
            bottom = min(bounds_max.y, bottom_right.y + pad_y)

            if right > left and bottom > top:
                try:
                    crop_frame = crop_fn((left, top, right, bottom))

                    if crop_frame is not None and crop_frame.png:
                        ocr_png = crop_frame.png
                        ocr_box = (0.0, 0.0, 1000.0, 1000.0)
                except Exception:
                    pass

        try:
            ocr_result = extract_text_from_box(ocr_png, ocr_box)
        except Exception as exc:
            return (
                _step_error(step_index, action_type, frame, f"select failed: {exc}"),
                None,
            )

        self._last_step_refine_ms = getattr(self, "_last_step_refine_ms", 0.0) + max(
            0.0, ocr_result.elapsed_ms
        )
        text = ocr_result.text
        action_input: dict[str, Any] = {"box": list(box)}

        if target_desc:
            action_input["target"] = target_desc

        if not copy_to_clipboard:
            action_input["copy"] = False

        if not text:
            empty_note = (
                "no text found in box; clipboard unchanged"
                if copy_to_clipboard
                else "no text found in box"
            )
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    target=target_desc,
                    frame_id=frame.frame_id,
                    message=empty_note,
                    action_input=action_input,
                ),
                None,
            )

        if copy_to_clipboard:
            setter = getattr(self.backend, "set_clipboard_text", None)
            copied = bool(setter(text)) if callable(setter) else False

            if copied:
                self._last_clipboard = text
                message = f"copied {len(text)} char(s) to clipboard:\n{text}"
            else:
                message = f"extracted {len(text)} char(s) (clipboard write unavailable):\n{text}"
        else:
            message = f"extracted {len(text)} char(s):\n{text}"

        return (
            GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                target=target_desc,
                frame_id=frame.frame_id,
                message=message,
                action_input=action_input,
            ),
            None,
        )

    def _execute_scroll(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        direction = action.get("direction")

        if not direction:
            return _step_error(step_index, action_type, frame, "scroll requires a direction"), None

        target_raw = action.get("target")
        target_desc = str(target_raw).strip() if isinstance(target_raw, str) else ""
        point_value = action.get("point")
        norm_xy = _parse_inline_norm1000(action.get("x"), action.get("y"))

        if norm_xy is None and self.single_vlm:
            norm_xy = _parse_norm1000_spec(target_raw)

            if norm_xy is None:
                norm_xy = _parse_norm1000_spec(point_value)

        if norm_xy is not None:
            target = target_desc or None
            point = _frame_point(frame, *_norm1000_frame_xy(frame, norm_xy))
            location = None
        elif target_desc:
            if self.single_vlm:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM mode requires normalized 0..1000 x/y coordinates for scroll targets",
                    ),
                    None,
                )

            point, target, located = self._resolve_plan_point(frame, target_desc, refine=False)
            location = _location_metadata(located) if located is not None else None
        elif point_value is not None:
            point, target, located = self._resolve_plan_point(frame, point_value, refine=False)
            location = _location_metadata(located) if located is not None else None
        else:
            point = self._cursor_point
            target = None
            location = None

        stop = stop_check()

        if stop is not None:
            return _step_stopped(step_index, action_type, frame, stop, target=target), stop

        amount = action.get("amount", 3)
        until_raw = action.get("until")
        until_desc = str(until_raw).strip() if isinstance(until_raw, str) else ""

        if until_desc:
            max_scrolls = _bounded_int(
                action.get("max_scrolls", _SCROLL_UNTIL_DEFAULT_MAX),
                minimum=1,
                maximum=_SCROLL_UNTIL_MAX,
            )
            return self._scroll_until_visible(
                step_index,
                frame,
                str(direction),
                amount,
                until_desc,
                max_scrolls=max_scrolls,
                point=point,
                target=target,
                location=location,
                stop_check=stop_check,
            )

        result = self.backend.scroll(str(direction), amount, point=point)

        if point is not None:
            self._remember_cursor(point, _point_to_frame_xy(frame, point))
        action_input = {"direction": str(direction), "amount": amount}

        if point is not None:
            action_input["point"] = point.to_dict()

        if target:
            action_input["target"] = target

        return (
            _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=target,
                point=point,
                action_input=action_input,
                location=location,
            ),
            None,
        )

    def _execute_type_text(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        raw_text = str(action.get("text", action.get("value", "")))
        text, stripped_keys = _strip_inline_key_tokens(raw_text)

        if stripped_keys and not text:
            joined = ", ".join(stripped_keys)
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    f"type_text contained only key token(s) ({joined}); use a key action instead",
                ),
                None,
            )

        result = self.backend.type_text(text)
        step_result = _step_from_result(
            step_index,
            action_type,
            frame,
            result,
            action_input={"text": _text_preview(text), "length": len(text)},
        )

        if stripped_keys:
            joined = ", ".join(stripped_keys)
            _append_step_message(
                step_result,
                f"stripped inline key token(s): {joined}; use key actions to press keys",
            )

        return step_result, None

    def _execute_key(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        keys = action.get("keys", action.get("key"))

        if keys is None:
            return _step_error(step_index, action_type, frame, "key requires keys"), None

        if isinstance(keys, str) and _BARE_MODIFIERS_RE.match(keys.strip()):
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    f"key {keys!r} is a bare modifier with no key; pair modifiers with a key (e.g. '^s', '+{{END}}')",
                ),
                None,
            )

        repeat = _bounded_int(action.get("repeat", action.get("count", 1)), minimum=1, maximum=20)
        result = None

        for repeat_index in range(repeat):
            if repeat_index:
                stop = stop_check()

                if stop is not None:
                    return _step_stopped(step_index, action_type, frame, stop), stop

            result = self.backend.key(keys)

            if not _action_ok(result):
                break

        step_result = _step_from_result(
            step_index,
            action_type,
            frame,
            result,
            action_input={"keys": _key_preview(keys), "repeat": repeat},
        )
        self._last_clipboard = _append_clipboard_feedback(
            step_result,
            keys,
            self.backend,
            self._sleep,
            previous_clipboard=self._last_clipboard,
        )

        return step_result, None

    def _execute_inspect(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        target_value = action.get("target") or action.get("description") or action.get("point")
        norm_xy = _parse_inline_norm1000(action.get("x"), action.get("y"))

        if norm_xy is None and self.single_vlm:
            norm_xy = _parse_norm1000_spec(action.get("point"))

        if target_value is None and norm_xy is None:
            return (
                _step_error(step_index, action_type, frame, "inspect requires a target or point"),
                None,
            )

        located: Optional[LocatedPoint] = None
        target_desc: Optional[str] = None

        if isinstance(target_value, str) and target_value.strip():
            target_desc = target_value.strip()
            target_key = target_desc.lower()

            if target_key in {
                "current desktop screenshot",
                "desktop screenshot",
                "full screenshot",
                "full desktop",
                "entire screen",
                "current screen",
                "desktop",
                "screen",
            }:
                return (
                    GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="ok",
                        target=target_desc,
                        result={"action": action_type, "ok": True, "skipped": True},
                        frame_id=frame.frame_id,
                        message=(
                            "inspect skipped: you already have the full desktop screenshot; "
                            "act directly or specify a small UI region"
                        ),
                    ),
                    None,
                )

            if norm_xy is None and self.single_vlm and self.locator is None:
                return (
                    _step_error(
                        step_index,
                        action_type,
                        frame,
                        "single-VLM inspect requires normalized 0..1000 x/y coordinates "
                        "or a configured look locator",
                    ),
                    None,
                )

            if norm_xy is not None:
                center_xy = _norm1000_frame_xy(frame, norm_xy)
            else:
                inspect_key = (frame.frame_id, target_key)

                if getattr(self, "_last_inspect_key", None) == inspect_key:
                    return (
                        GoalStepResult(
                            step=step_index,
                            action=action_type,
                            status="ok",
                            target=target_desc,
                            result={"action": action_type, "ok": True, "skipped": True},
                            frame_id=frame.frame_id,
                            message=(
                                "inspect skipped: this region was already inspected on the current "
                                "frame; take the next action"
                            ),
                        ),
                        None,
                    )

                self._last_inspect_key = inspect_key
                locator = self.locator or DirectVlmLocator()
                self.locator = locator
                located = locator.locate(frame, target_desc, refine=False, max_guesses=1)
                stop = stop_check()

                if stop is not None:
                    return (
                        _step_stopped(step_index, action_type, frame, stop, target=target_desc),
                        stop,
                    )

                center_xy = (located.x, located.y)
        elif norm_xy is not None:
            center_xy = _norm1000_frame_xy(frame, norm_xy)
        else:
            if self.single_vlm:
                point_norm = _parse_norm1000_spec(target_value)

                if point_norm is None:
                    return (
                        _step_error(
                            step_index,
                            action_type,
                            frame,
                            "single-VLM mode requires normalized 0..1000 x/y coordinates for inspect",
                        ),
                        None,
                    )

                center_xy = _norm1000_frame_xy(frame, point_norm)
            else:
                raw_point = _point_from(target_value)
                center_xy = (float(raw_point.x), float(raw_point.y))

        raw_image = _decode_frame(frame)
        crop_side = _bounded_int(action.get("size", _INSPECT_CROP_SIDE), minimum=160, maximum=960)
        crop_box = _refinement_crop_box(center_xy, raw_image.width, raw_image.height, crop_side)
        crop_image = raw_image.crop(crop_box)
        buffer = io.BytesIO()
        crop_image.save(buffer, format="PNG")
        left, top, right, bottom = crop_box
        inspect_frame = ScreenFrame(
            frame_id=f"{frame.frame_id}-inspect",
            png=buffer.getvalue(),
            width=crop_image.width,
            height=crop_image.height,
            origin_x=left,
            origin_y=top,
            scale=frame.scale,
            captured_at=frame.captured_at,
        )
        subject = f" of {target_desc!r}" if target_desc else ""
        inspect_label = (
            f"Zoomed inspection crop ({crop_image.width}x{crop_image.height}){subject} "
            f"at ({left},{top})-({right},{bottom})"
        )
        self._pending_inspect = (inspect_frame, inspect_label)
        point = _frame_point(frame, center_xy[0], center_xy[1])
        action_input: dict[str, Any] = {"crop_box": list(crop_box)}

        if target_desc:
            action_input["target"] = target_desc

        return (
            GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                target=target_desc,
                resolved_point=point,
                confidence=located.confidence if located is not None else None,
                result={"action": "inspect", "ok": True, "crop_box": list(crop_box)},
                frame_id=frame.frame_id,
                message=inspect_label,
                action_input=action_input,
                location=_location_metadata(located),
            ),
            None,
        )

    def _execute_launch_app(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        """Focus an existing matching window or launch *app* via the Run dialog."""

        app_raw = action.get("app") or action.get("name") or action.get("target") or ""
        app_name = str(app_raw).strip()

        if not app_name:
            return (
                _step_error(step_index, action_type, frame, "launch_app requires an app name"),
                None,
            )

        matched_window = _match_open_window_from_taskbar_target(self.backend, app_name)

        if matched_window is not None:
            return self._execute_focus_window(
                step_index,
                "focus_window",
                {"window": matched_window},
                frame,
                request,
                stop_check=stop_check,
            )

        stop = stop_check()

        if stop is not None:
            return _step_stopped(step_index, action_type, frame, stop, target=app_name), stop

        has_spaces = any(ch.isspace() for ch in app_name)
        is_quoted = app_name.startswith('"') and app_name.endswith('"')
        looks_like_executable = (
            "\\" in app_name
            or "/" in app_name
            or app_name.lower().endswith((".exe", ".bat", ".cmd", ".msc"))
        )

        if has_spaces and not is_quoted and not looks_like_executable:
            self.backend.key("^{ESC}")

            if self.post_action_delay_ms:
                self._sleep(max(self.post_action_delay_ms, 250) / 1000.0)

            self.backend.type_text(app_name)

            if self.post_action_delay_ms:
                self._sleep(max(self.post_action_delay_ms, 200) / 1000.0)

            raw_result = self.backend.key("{ENTER}")
        else:
            self.backend.key("~r")

            if self.post_action_delay_ms:
                self._sleep(max(self.post_action_delay_ms, 200) / 1000.0)

            run_target = f'"{app_name}"' if has_spaces and not is_quoted else app_name
            self.backend.type_text(run_target)
            raw_result = self.backend.key("{ENTER}")
        step_result = _step_from_result(
            step_index,
            action_type,
            frame,
            raw_result,
            target=app_name,
            action_input={"app": app_name},
        )

        if step_result.status == "ok":
            step_result.message = f"launched app {app_name}"

        return step_result, None

    def _execute_focus_window(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        window_query = str(
            action.get("window") or action.get("target") or action.get("title") or ""
        ).strip()

        if not window_query:
            return (
                _step_error(
                    step_index, action_type, frame, "focus_window requires a window title or handle"
                ),
                None,
            )

        activate_fn = getattr(self.backend, "activate", None)

        if not callable(activate_fn):
            return (
                _step_error(
                    step_index, action_type, frame, "backend does not support focus_window"
                ),
                None,
            )

        active_window = getattr(self, "_last_active_window", None)

        if active_window and window_query.strip().lower() == active_window.strip().lower():
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    target=active_window,
                    frame_id=frame.frame_id,
                    message=f"window already active: {active_window}",
                    result={"action": "activate", "ok": True, "skipped": True},
                    action_input={"window": window_query},
                ),
                None,
            )

        resolved_id, resolved_label = _resolve_window_target(self.backend, window_query)
        active_window = getattr(self, "_last_active_window", None)

        if (
            active_window
            and resolved_label
            and resolved_label.strip().lower() == active_window.strip().lower()
        ):
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    target=resolved_label,
                    frame_id=frame.frame_id,
                    message=f"window already active: {resolved_label}",
                    result={"action": "activate", "ok": True, "skipped": True},
                    action_input={"window": window_query},
                ),
                None,
            )
        stop = stop_check()

        if stop is not None:
            return _step_stopped(step_index, action_type, frame, stop, target=resolved_label), stop

        raw_result = activate_fn(resolved_id)
        step_result = _step_from_result(
            step_index,
            action_type,
            frame,
            raw_result,
            target=resolved_label,
            action_input={"window": window_query},
        )

        if step_result.status == "ok" and not step_result.message:
            step_result.message = f"focused window {resolved_label}"

        return step_result, None

    def _execute_wait(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        duration_ms = action.get("duration_ms")

        if duration_ms is None:
            duration_ms = action.get("ms")

        if duration_ms is None:
            duration_ms = float(action.get("seconds", 0.0)) * 1000.0

        until_changed = bool(action.get("until_changed") or action.get("settle"))
        is_fixed = action.get("fixed") is True
        requested_ms = max(0.0, float(duration_ms))

        if not is_fixed and requested_ms > _MAX_WAIT_MS:
            requested_ms = _MAX_WAIT_MS
        credit_elapsed = not is_fixed and requested_ms >= _SETTLE_WAIT_MIN_MS
        already_elapsed_ms = (
            max(0.0, (time.monotonic() - self._last_action_finished_at) * 1000.0)
            if self._last_action_finished_at is not None and credit_elapsed
            else 0.0
        )

        if (
            credit_elapsed
            and self._last_action_finished_at is not None
            and already_elapsed_ms >= requested_ms
        ):
            self._last_step_settled = True
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    result={
                        "action": "wait",
                        "ok": True,
                        "duration_ms": duration_ms,
                        "waited_ms": 0.0,
                        "elapsed_since_last_action_ms": round(already_elapsed_ms, 1),
                        "skipped": True,
                    },
                    frame_id=frame.frame_id,
                    message=(
                        f"skipped wait ({requested_ms:.0f}ms requested); "
                        f"{already_elapsed_ms:.0f}ms already elapsed since last action — "
                        "take the next action now"
                    ),
                    action_input={
                        "duration_ms": duration_ms,
                        "skipped": True,
                        "already_elapsed_ms": round(already_elapsed_ms, 1),
                    },
                ),
                None,
            )

        effective_ms = (
            max(0.0, requested_ms - already_elapsed_ms) if credit_elapsed else requested_ms
        )

        if self._last_step_settled and not until_changed and action.get("fixed") is not True:
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    result={
                        "action": "wait",
                        "ok": True,
                        "duration_ms": duration_ms,
                        "waited_ms": 0.0,
                        "skipped": True,
                    },
                    frame_id=frame.frame_id,
                    message=(
                        "skipped redundant wait; screen is already settled — "
                        "do NOT wait again, take the next action now"
                    ),
                    action_input={"duration_ms": duration_ms, "skipped": True},
                ),
                None,
            )

        if until_changed:
            self._last_step_settled = True
            changed, waited_ms = self._wait_until_changed(frame, effective_ms)
            message = (
                f"waited {waited_ms:.0f}ms; screen changed"
                if changed
                else f"waited {waited_ms:.0f}ms; screen unchanged"
            )

            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    result={
                        "action": "wait",
                        "ok": True,
                        "duration_ms": duration_ms,
                        "until_changed": True,
                        "waited_ms": waited_ms,
                        "changed": changed,
                    },
                    frame_id=frame.frame_id,
                    message=message,
                    action_input={
                        "duration_ms": duration_ms,
                        "until_changed": True,
                        "waited_ms": waited_ms,
                        "changed": changed,
                    },
                ),
                None,
            )
        duration_s = effective_ms / 1000.0

        auto_settle = duration_s * 1000.0 >= _SETTLE_WAIT_MIN_MS and action.get("fixed") is not True

        if auto_settle:
            self._last_step_settled = True
            changed, waited_ms = self._wait_until_settled(frame, effective_ms)
            message = (
                f"waited {waited_ms:.0f}ms; screen changed and settled"
                if changed
                else f"waited {waited_ms:.0f}ms; screen unchanged"
            )

            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="ok",
                    result={
                        "action": "wait",
                        "ok": True,
                        "duration_ms": duration_ms,
                        "settle": True,
                        "waited_ms": waited_ms,
                        "changed": changed,
                    },
                    frame_id=frame.frame_id,
                    message=message,
                    action_input={
                        "duration_ms": duration_ms,
                        "settle": True,
                        "waited_ms": waited_ms,
                        "changed": changed,
                    },
                ),
                None,
            )

        self._sleep(duration_s)

        return (
            GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                result={"action": "wait", "ok": True, "duration_ms": duration_ms},
                frame_id=frame.frame_id,
                action_input={"duration_ms": duration_ms},
            ),
            None,
        )

    def _execute_done(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        summary = str(action.get("summary") or action.get("message") or request.goal)
        verified = False
        v_in = 0
        v_out = 0

        critic_reason = ""
        review_done_fn = getattr(self.planner, "review_done", None)

        if int(getattr(self, "_done_rejections", 0) or 0) >= 1:
            verified = True
        elif callable(review_done_fn) and getattr(self.planner, "critic_fn", None) is not None:
            done_state = GoalState(
                goal=request.goal,
                success_criteria=request.success_criteria,
                app=request.app,
                inputs=request.inputs,
                step=step_index,
                max_steps=request.max_steps,
                scratchpad=[],
                last_action=None,
                frame=frame,
                active_window=getattr(self, "_last_active_window", None),
            )
            critic_feedback = review_done_fn(
                done_state,
                grader_verified=None,
                proposed_summary=summary,
            )

            if critic_feedback is not None:
                if critic_feedback.done:
                    verified = True
                    summary = critic_feedback.done_summary or summary
                elif critic_feedback.caution:
                    verified = False
                    critic_reason = critic_feedback.caution
                    self._done_rejections = int(getattr(self, "_done_rejections", 0) or 0) + 1
                else:
                    verified = True
            else:
                verified = True
        else:
            verified, v_in, v_out = self._verify_goal_done(frame, request)

        if not verified:
            self._finish_planner_stream()
            criteria_note = (
                f" (criteria: {request.success_criteria})" if request.success_criteria else ""
            )
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="rejected",
                    message=(
                        "Premature done rejected: the full goal is not yet visibly "
                        f"complete on screen. Continue working toward: {request.goal}{criteria_note}"
                        + (f" Critic note: {critic_reason}" if critic_reason else "")
                    ),
                    frame_id=frame.frame_id,
                    location=(
                        {"input_tokens": v_in, "output_tokens": v_out} if (v_in or v_out) else None
                    ),
                ),
                None,
            )

        return GoalStepResult(
            step=step_index,
            action=action_type,
            status="done",
            message=summary,
            frame_id=frame.frame_id,
            location=({"input_tokens": v_in, "output_tokens": v_out} if (v_in or v_out) else None),
        ), ("completed", summary)

    def _execute_ask(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        question = str(
            action.get("text")
            or action.get("message")
            or action.get("question")
            or action.get("summary")
            or "Input required"
        )
        input_key = "message" if action_type == "message" else "question"
        delivered = "unavailable"

        if self._ask_fn is not None:
            try:
                delivered = str(self._ask_fn(question) or "queued")
            except Exception as exc:
                return (
                    GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="error",
                        frame_id=frame.frame_id,
                        message=(
                            "Failed to deliver message to primary agent: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                        action_input={input_key: question},
                    ),
                    None,
                )

        return (
            GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                message=question,
                result={"delivered": delivered},
                frame_id=frame.frame_id,
                action_input={input_key: question},
            ),
            None,
        )

    def _execute_clear(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        handler = getattr(self.planner, "clear_history", None) or getattr(
            self.planner, "compact_history", None
        )

        if not callable(handler):
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    "This planner does not support clearing history.",
                ),
                None,
            )

        self._finish_planner_stream()

        try:
            outcome = handler()
        except Exception as exc:
            return (
                _step_error(
                    step_index,
                    action_type,
                    frame,
                    f"Failed to clear history: {type(exc).__name__}: {exc}",
                ),
                None,
            )

        if isinstance(outcome, Mapping):
            result = dict(outcome)
            status = str(result.get("status") or "").strip().lower()
            cleared = bool(result.get("cleared", result.get("compacted", False)))
            message = str(result.get("message") or "")

            if cleared or status in {"cleared", "compacted", "ok"}:
                return (
                    GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="ok",
                        frame_id=frame.frame_id,
                        message=message or "Cleared prior screenshots and summarized history.",
                        result=result,
                    ),
                    None,
                )

            if status in {"too_early", "not_ready"}:
                return (
                    GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="rejected",
                        frame_id=frame.frame_id,
                        message=message or "Cannot clear history yet.",
                        result=result,
                    ),
                    None,
                )

            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="error",
                    frame_id=frame.frame_id,
                    message=message or "History was not cleared.",
                    result=result,
                ),
                None,
            )

        if outcome is False:
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="rejected",
                    frame_id=frame.frame_id,
                    message="Cannot clear history yet.",
                ),
                None,
            )

        message = str(outcome) if isinstance(outcome, str) and outcome.strip() else ""

        return (
            GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                frame_id=frame.frame_id,
                message=message or "Cleared prior screenshots and summarized history.",
            ),
            None,
        )

    def _verify_goal_done(self, frame: ScreenFrame, request: GoalRequest) -> tuple[bool, int, int]:
        """Verify via the fast decision model that the entire goal is complete on screen."""

        if self.single_vlm:
            return True, 0, 0

        if self._done_rejections >= 1:
            return True, 0, 0

        if self._verify_done_fn is not None:
            raw = self._verify_done_fn(frame, request)

            if isinstance(raw, tuple) and len(raw) >= 3:
                ok, inp, out = bool(raw[0]), int(raw[1]), int(raw[2])
            else:
                ok, inp, out = bool(raw), 0, 0

            if not ok:
                self._done_rejections += 1

            return ok, inp, out

        client, lalc = locator_decision_client(self.locator)

        if client is None:
            return True, 0, 0

        from cecli.helpers import decisions

        criteria = request.success_criteria or "(infer from goal)"
        state = decision_state_for_frame(
            frame,
            lalc,
            (
                f"Goal: {request.goal}\n"
                f"Success criteria: {criteria}\n"
                "Inspect the screenshot carefully to check whether every part of the goal is done."
            ),
            "done_check.png",
        )
        extra_images = self._recent_other_window_thumbnails(
            exclude_window=self._last_active_window,
            limit=2,
        )

        if extra_images and isinstance(state, dict):
            existing_images = list(state.get("images") or [])
            titles = [title for title, _thumb in extra_images]
            state["text"] = (
                f"{state.get('text', '')}\n"
                "Additional attached images show the most recently observed state of "
                f"other windows: {', '.join(titles)}."
            )

            for idx, (title, thumb_bytes) in enumerate(extra_images, start=1):
                existing_images.append(
                    decisions.image_bytes(
                        thumb_bytes,
                        filename=f"window_{idx}.jpg",
                    )
                    if hasattr(decisions, "image_bytes")
                    else thumb_bytes
                )

            state["images"] = existing_images

        question = decisions.predicate(
            "Does this screenshot (along with any attached last-seen window snapshots) show "
            "that the ENTIRE goal and ALL success criteria are completely finished?",
            true="Every required step and deliverable of the goal is visibly complete.",
            false="At least one required part of the goal is still missing, unpasted, unopened, or unfinished.",
        )

        try:
            response = _run_awaitable(client.evaluate(state, {"done": question}))
            answer = response["done"]
            prob = answer_probability(answer)
            inp, out = extract_usage(getattr(response, "usage", None))
            ok = prob >= 0.25

            if not ok:
                self._done_rejections += 1

            return ok, inp, out
        except Exception:
            return True, 0, 0

    def _resolve_plan_point(
        self, frame: ScreenFrame, value: Any, *, refine: bool = True
    ) -> tuple[Point, Optional[str], Optional[LocatedPoint]]:
        """Resolve a point mapping or a natural-language target description."""

        if isinstance(value, str) and value.strip():
            description = value.strip()
            locator = self.locator or DirectVlmLocator()
            self._bind_locator_crop_fn(locator)
            self.locator = locator
            located = locator.locate(frame, description, refine=refine)

            return _frame_point(frame, located.x, located.y), description, located

        raw_point = _point_from(value)

        return _frame_point(frame, raw_point.x, raw_point.y), None, None

    def _resolve_drag_descriptions(
        self, frame: ScreenFrame, start_desc: str, end_desc: str
    ) -> tuple[LocatedPoint, LocatedPoint]:
        locator = self.locator or DirectVlmLocator()
        self.locator = locator
        self._bind_locator_crop_fn(locator)

        async def resolve_both() -> tuple[LocatedPoint, LocatedPoint]:
            ensure_probed = getattr(locator, "_ensure_probed_async", None)

            if callable(ensure_probed):
                await ensure_probed(frame)
            start_located, end_located = await asyncio.gather(
                locator.allocate(frame, start_desc),
                locator.allocate(frame, end_desc),
            )

            return start_located, end_located

        return _run_awaitable(resolve_both())

    def _bind_locator_crop_fn(self, locator: Any) -> None:
        if getattr(locator, "_crop_fn", None) is not None:
            return

        observe_crop = getattr(self.backend, "observe_crop", None)

        if callable(observe_crop) and hasattr(locator, "_crop_fn"):
            locator._crop_fn = observe_crop

    def _locate_target(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        near_cursor: bool = False,
    ) -> LocatedPoint:
        locator = self.locator or DirectVlmLocator()
        self.locator = locator
        self._bind_locator_crop_fn(locator)

        self._debug("locate_started", description=description, near_cursor=near_cursor)
        started = time.monotonic()

        try:
            if near_cursor and self._cursor_frame_xy is not None:
                located = locator.locate_near_point(frame, description, self._cursor_frame_xy)
            else:
                located = locator.locate(frame, description, cursor_xy=self._cursor_frame_xy)
        except Exception as exc:
            self._debug(
                "locate_failed",
                description=description,
                elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
                error=str(exc),
            )
            raise

        self._debug(
            "locate_finished",
            description=description,
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            x=round(located.x, 1),
            y=round(located.y, 1),
            mode=getattr(located, "mode_family", None),
        )
        self._last_step_refine_ms = getattr(self, "_last_step_refine_ms", 0.0) + max(
            0.0, (time.monotonic() - started) * 1000.0
        )
        return located

    def _scroll_until_visible(
        self,
        step_index: int,
        initial_frame: ScreenFrame,
        direction: str,
        amount: Any,
        until_desc: str,
        *,
        max_scrolls: int,
        point: Optional[Point],
        target: Optional[str],
        location: Optional[dict[str, Any]],
        stop_check: Callable[[], Optional[tuple[str, str]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        prev_frame = initial_frame
        last_result: Any = None
        scrolls_done = 0
        found = False
        partially_visible = False
        boundary_reached = False
        predicate_in = 0
        predicate_out = 0

        for scroll_idx in range(max_scrolls):
            if scroll_idx > 0:
                stop = stop_check()

                if stop is not None:
                    return (
                        _step_stopped(step_index, "scroll", prev_frame, stop, target=until_desc),
                        stop,
                    )

            anchor = point if scroll_idx == 0 else None
            last_result = self.backend.scroll(direction, amount, point=anchor)

            if anchor is not None:
                self._remember_cursor(anchor, _point_to_frame_xy(initial_frame, anchor))

            scrolls_done += 1

            if not _action_ok(last_result):
                break

            settle_ms = max(self.post_action_delay_ms, _SCROLL_UNTIL_MIN_SETTLE_MS)
            changed, _ = self._wait_until_settled(prev_frame, settle_ms)
            next_frame = self._pending_frame or self.backend.observe()
            self._pending_frame = None

            if not changed:
                boundary_reached = True
                prev_frame = next_frame
                self._pending_frame = next_frame
                break

            prev_frame = next_frame
            visibility_status, p_in, p_out = self._assess_scroll_target(
                next_frame, until_desc, direction=direction
            )
            predicate_in += p_in
            predicate_out += p_out

            if visibility_status in ("visible", "partially_visible"):
                found = True
                partially_visible = visibility_status == "partially_visible"
                self._pending_frame = next_frame
                break

        merged_location = location

        if predicate_in or predicate_out:
            merged_location = _merge_location_metadata(
                location,
                {"input_tokens": predicate_in, "output_tokens": predicate_out, "locator_calls": 0},
            )

        action_input: dict[str, Any] = {
            "direction": direction,
            "amount": amount,
            "until": until_desc,
            "scrolls": scrolls_done,
            "found": found,
        }

        if boundary_reached:
            action_input["boundary_reached"] = True

        if partially_visible:
            action_input["partially_visible"] = True

        if point is not None:
            action_input["point"] = point.to_dict()

        if target:
            action_input["target"] = target

        step_result = _step_from_result(
            step_index,
            "scroll",
            prev_frame,
            last_result,
            target=until_desc,
            point=point,
            action_input=action_input,
            location=merged_location,
        )

        if found and partially_visible:
            _append_step_message(
                step_result, f"target partially visible after {scrolls_done} scroll(s)"
            )
        elif found:
            _append_step_message(step_result, f"target visible after {scrolls_done} scroll(s)")
        elif boundary_reached:
            _append_step_message(
                step_result,
                f"reached scroll boundary (screen unchanged after {scrolls_done} scroll(s))",
            )
        else:
            _append_step_message(step_result, f"target not visible after {scrolls_done} scroll(s)")

        return step_result, None

    def _check_visible(
        self, frame: ScreenFrame, description: str, direction: str = "down"
    ) -> tuple[bool, int, int]:
        status, inp, out = self._assess_scroll_target(frame, description, direction=direction)
        return status in ("visible", "partially_visible"), inp, out

    def _assess_scroll_target(
        self, frame: ScreenFrame, description: str, direction: str = "down"
    ) -> tuple[str, int, int]:
        if self._visibility_fn is not None:
            raw = self._visibility_fn(frame, description)

            if isinstance(raw, tuple) and len(raw) == 3:
                return ("visible" if raw[0] else "not_visible"), int(raw[1]), int(raw[2])

            return ("visible" if raw else "not_visible"), 0, 0

        client, lalc = locator_decision_client(self.locator)

        if client is None:
            return "not_visible", 0, 0

        from cecli.helpers import decisions

        state = decision_state_for_frame(
            frame,
            lalc,
            "Inspect the attached desktop screenshot and answer the scroll visibility checks.",
            "scroll_check.png",
        )
        questions = {
            "visible": decisions.predicate(
                f"Is {description} visible on the screen?",
                true=f"{description} is visible on the screen.",
                false=f"{description} is not visible on the screen.",
            ),
            "partially_visible": decisions.predicate(
                f"Is {description} partially visible on the screen (for example, cut off near an edge)?",
                true=f"{description} is partially visible on the screen.",
                false=f"No part of {description} is visible on the screen.",
            ),
            "more_scroll_needed": decisions.predicate(
                f"Is more scrolling {direction} needed to bring {description} into view?",
                true=f"More scrolling {direction} is needed to bring {description} into view.",
                false=f"No more scrolling {direction} is needed.",
            ),
        }

        try:
            response = _run_awaitable(client.evaluate(state, questions))
            visible_prob = answer_probability(response.get("visible"))
            partial_prob = answer_probability(response.get("partially_visible"))
            more_prob = answer_probability(response.get("more_scroll_needed"))
            inp, out = extract_usage(getattr(response, "usage", None))

            if visible_prob >= _SCROLL_UNTIL_THRESHOLD:
                return "visible", inp, out

            if partial_prob >= _SCROLL_UNTIL_THRESHOLD and more_prob < _SCROLL_UNTIL_THRESHOLD:
                return "partially_visible", inp, out

            return "not_visible", inp, out
        except Exception:
            return "not_visible", 0, 0

    def _remember_cursor(
        self,
        point: Point,
        frame_xy: Optional[tuple[float, float]],
    ) -> None:
        self._cursor_point = point

        if frame_xy is not None:
            self._cursor_frame_xy = frame_xy

    def _wait_until_settled(
        self,
        initial_frame: ScreenFrame,
        duration_ms: float,
        *,
        require_change: bool = False,
    ) -> tuple[bool, float]:
        started_at = self._clock()
        deadline = started_at + max(0.0, duration_ms) / 1000.0
        poll_interval_s = _WAIT_POLL_MS / 1000.0
        changed = False
        prev_fresh: Optional[ScreenFrame] = None

        initial_sleep_s = (max(0.0, float(duration_ms)) / 3.0) / 1000.0

        if not require_change and initial_sleep_s > 0.0:
            self._sleep(min(initial_sleep_s, max(0.0, deadline - self._clock())))

        poll_started_at = self._clock()
        unchanged_cap_ms = min(max(0.0, float(duration_ms)), _SETTLE_UNCHANGED_CAP_MS)

        while True:
            if prev_fresh is not None and self._clock() >= deadline:
                waited_ms = max(0.0, (self._clock() - started_at) * 1000.0)
                self._pending_frame = prev_fresh
                return changed, waited_ms

            fresh_frame = self.backend.observe()

            if prev_fresh is None:
                changed = _frame_changed(initial_frame, fresh_frame)
            else:
                changed = changed or _frame_changed(initial_frame, fresh_frame)
                stable = not _frame_changed(prev_fresh, fresh_frame)
                waited_ms = max(0.0, (self._clock() - started_at) * 1000.0)

                if changed and (require_change or stable):
                    self._pending_frame = fresh_frame
                    return True, waited_ms

                poll_elapsed_ms = max(0.0, (self._clock() - poll_started_at) * 1000.0)

                if (
                    not require_change
                    and not changed
                    and stable
                    and poll_elapsed_ms >= unchanged_cap_ms
                ):
                    self._pending_frame = fresh_frame
                    return False, waited_ms

            if require_change and changed:
                waited_ms = max(0.0, (self._clock() - started_at) * 1000.0)
                self._pending_frame = fresh_frame
                return True, waited_ms

            prev_fresh = fresh_frame
            remaining = deadline - self._clock()

            if remaining <= 0:
                waited_ms = max(0.0, (self._clock() - started_at) * 1000.0)
                self._pending_frame = fresh_frame
                return changed, waited_ms

            self._sleep(min(poll_interval_s, remaining))

    def _wait_until_changed(
        self, initial_frame: ScreenFrame, duration_ms: float
    ) -> tuple[bool, float]:
        return self._wait_until_settled(initial_frame, duration_ms, require_change=True)

    async def _check_stale_action_with_decisions(
        self, frame_png: bytes, action: Mapping[str, Any]
    ) -> bool:
        client, _lalc = locator_decision_client(self.locator)

        if client is None or not frame_png:
            return False

        from cecli.helpers import decisions

        try:
            prompt = f"Proposed queued action: {action}"
            state = decision_state_from_png(frame_png, prompt, "stale_check.png")
            questions = {
                "valid": decisions.predicate(
                    "The screen changed since this action was planned. "
                    "Is the proposed queued action still valid, safe, and appropriate "
                    "to execute on this current screenshot?",
                    true="The queued action still clearly matches the current screen state.",
                    false="The screen changed in a way that makes the action stale, wrong, or risky.",
                )
            }
            response = await client.evaluate(state, questions)
            answer = response.answers.get("valid")
            probability = getattr(answer, "probability", None)

            if probability is not None:
                return float(probability) >= 0.6

            return bool(getattr(answer, "value", False))
        except Exception:
            return False

    def _debug(self, event: str, **fields: Any) -> None:
        if not self.debug:
            return

        details = " ".join(f"{key}={value!r}" for key, value in fields.items())
        self._logger.debug("computer_use %s %s", event, details)

    def _reset_run_state(self) -> None:
        self._last_step_settled = False
        self._last_active_window = None
        self._window_last_frames.clear()
        self._pending_frame = None
        self._pending_inspect = None
        self._cursor_point = None
        self._cursor_frame_xy = None
        self._last_clipboard = None
        self._done_rejections = 0
        self._last_done_rejection_reason = ""
        self._done_rejections_compaction_count = 0
        self._last_action_finished_at = None
        self._last_action_wall_time = None

    def _remember_window_frame(self, active_window: str, frame: ScreenFrame) -> Optional[bytes]:
        key = str(active_window or "").strip()

        if not key or not frame.png:
            return None

        try:
            thumb, fingerprint = _encode_window_thumbnail(frame.png)
        except Exception:
            return None

        self._window_last_frames.pop(key, None)
        self._window_last_frames[key] = thumb

        while len(self._window_last_frames) > 3:
            oldest_key = next(iter(self._window_last_frames))
            self._window_last_frames.pop(oldest_key, None)

        return fingerprint

    def _recent_other_window_thumbnails(
        self,
        *,
        exclude_window: Optional[str],
        limit: int = 2,
    ) -> list[tuple[str, bytes]]:
        excluded = str(exclude_window or "").strip()
        items = [
            (title, thumb)
            for title, thumb in reversed(list(self._window_last_frames.items()))
            if title != excluded
        ]
        return items[: max(0, int(limit))]

    def _make_before_action(
        self,
        cancel_event: Optional[Any],
        lease_info: Any,
        *,
        started_at: float,
        timeout_s: Optional[float],
        renew_interval: float,
    ) -> Callable[[], Optional[tuple[str, str]]]:
        last_renew = started_at

        def before_action() -> Optional[tuple[str, str]]:
            nonlocal last_renew

            if _is_cancelled(cancel_event):
                return ("cancelled", "Goal cancelled before executing action")

            now = self._clock()

            if timeout_s is not None and now - started_at > timeout_s:
                return ("timeout", f"Goal timed out after {timeout_s:g}s")

            if now - last_renew >= renew_interval:
                try:
                    self.lease.renew(lease_info)
                except ControlBusy as exc:
                    return ("failed", f"Control lease lost: {exc}")

                last_renew = now

            return None

        return before_action

    def _select_action(
        self,
        state: GoalState,
        active_plan: Optional[ActivePlan],
        *,
        step_index: int,
        frame: ScreenFrame,
        visible_windows: Optional[list[str]],
        active_window: Optional[str],
        counters: "_RunCounters",
    ) -> tuple[Mapping[str, Any], Optional[ActivePlan], bool]:
        action, active_plan = self._route_action(
            state,
            active_plan,
            step_index=step_index,
            frame=frame,
            counters=counters,
        )

        if action is None:
            self._notify(
                "planning",
                step=step_index,
                frame_id=frame.frame_id,
                active_window=active_window,
                windows=visible_windows,
            )
            action = self._next_action(state)
            counters.planner_calls += 1
            p_in, p_out = _extract_planner_usage(self.planner)
            counters.planner_input_tokens += p_in
            counters.planner_output_tokens += p_out
            resp_text = str(
                getattr(self.planner, "last_response", "")
                or getattr(self.planner, "last_response_text", "")
                or ""
            )
            resp_chars = len(resp_text)
            counters.planner_response_chars += resp_chars

            if p_in == 0 and p_out == 0:
                counters.planner_zero_usage_calls += 1

            if p_out > counters.planner_max_step_out_tokens:
                counters.planner_max_step_out_tokens = p_out

            self._notify(
                "planner_usage",
                step=step_index,
                input_tokens=p_in,
                output_tokens=p_out,
                response_chars=resp_chars,
                response_tokens_est=(resp_chars + 3) // 4,
            )
            counters.consecutive_non_json = 0

            if _action_type(action) == "plan":
                active_plan = ActivePlan.from_action(action)
                self._notify(
                    "plan_started",
                    step=step_index,
                    steps=list(active_plan.steps),
                    targets=list(active_plan.targets),
                )

                if active_plan.steps and self._router.can_route(self.locator):
                    self._pending_frame = frame

                    return action, active_plan, True

                active_plan = None

        return action, active_plan, False

    def _route_action(
        self,
        state: GoalState,
        active_plan: Optional[ActivePlan],
        *,
        step_index: int,
        frame: ScreenFrame,
        counters: "_RunCounters",
    ) -> tuple[Optional[Mapping[str, Any]], Optional[ActivePlan]]:
        action: Optional[Mapping[str, Any]] = None

        while active_plan is not None and self._router.can_route(self.locator):
            self._notify(
                "routing",
                step=step_index,
                frame_id=frame.frame_id,
                plan_step=active_plan.current_step,
                plan_index=active_plan.step_index,
            )
            decision = self._router.route(state, active_plan, locator=self.locator)
            counters.router_calls += 1
            counters.router_input_tokens += decision.input_tokens
            counters.router_output_tokens += decision.output_tokens

            if decision.route == "next_step":
                if active_plan.advance():
                    self._notify(
                        "plan_step_advanced",
                        step=step_index,
                        plan_step=active_plan.current_step,
                        plan_index=active_plan.step_index,
                    )
                    continue

                active_plan = None
                break

            routed_action = decision.to_action(active_plan)

            if routed_action is not None:
                active_plan.record_action(f"{decision.route}({decision.target or ''})")
                action = routed_action
                break

            active_plan = None
            break

        return action, active_plan

    def _update_stuck_tracker(
        self,
        action_type: str,
        action_signature: str,
        frame_digest: bytes,
        tracker: "_StuckTracker",
    ) -> Optional[str]:
        if self._last_clipboard != tracker.last_clipboard:
            tracker.state_action_counts.clear()
            tracker.last_clipboard = self._last_clipboard
        if action_type in {"wait", "clear"}:
            tracker.stuck_count = 0
            tracker.last_frame_digest = None
            tracker.last_action_signature = None
            tracker.recent_actions.clear()

            return None

        if (
            frame_fingerprints_match(frame_digest, tracker.last_frame_digest)
            and action_signature == tracker.last_action_signature
        ):
            tracker.stuck_count += 1
        else:
            if (
                tracker.last_action_signature is not None
                and action_signature != tracker.last_action_signature
            ):
                tracker.state_action_counts.clear()

            tracker.stuck_count = 1
            tracker.last_frame_digest = frame_digest
            tracker.last_action_signature = action_signature

        pair_key = (frame_digest, action_signature)
        pair_count = tracker.state_action_counts.get(pair_key, 0) + 1
        tracker.state_action_counts[pair_key] = pair_count
        tracker.recent_actions.append(action_signature)
        tracker.recent_frames.append(frame_digest)
        max_window = 4 * self.stuck_repeat_limit + 4

        if len(tracker.recent_actions) > max_window:
            del tracker.recent_actions[:-max_window]
            del tracker.recent_frames[:-max_window]

        if tracker.stuck_count >= self.stuck_repeat_limit:
            return (
                f"Repeated action {action_type!r} on an unchanged screen "
                f"{tracker.stuck_count} times; try a different action."
            )

        if pair_count >= self.stuck_repeat_limit:
            return (
                f"Repeated action {action_type!r} on the same screen state "
                f"{pair_count} times; try a different action."
            )

        cycle_len = _detect_action_cycle(tracker.recent_actions, self.stuck_repeat_limit)

        if cycle_len is not None:
            cycle_window = cycle_len * self.stuck_repeat_limit
            recent_window = tracker.recent_frames[-cycle_window:]

            if all(frame_fingerprints_match(fd, frame_digest) for fd in recent_window):
                return (
                    f"Detected a repeating {cycle_len}-step action cycle on an unchanged screen "
                    f"({self.stuck_repeat_limit} times); try a different action."
                )

        return None

    def _maybe_prefetch(
        self, state: GoalState, action_type: str, action: Mapping[str, Any]
    ) -> None:
        if not getattr(self.planner, "lookahead_after_first_action", False):
            return

        if action_type in (
            "done",
            "ask",
            "message",
            "note",
            "wait",
            "launch_app",
            "focus_window",
            "scroll",
            "drag",
        ):
            return

        if (state.last_action or {}).get("action") == "wait":
            return

        if (state.last_action or {}).get("screen_unchanged"):
            return

        start_fn = getattr(self.planner, "start_lookahead", None)

        if not callable(start_fn):
            return

        peek_fn = getattr(self.planner, "peek_queued_actions", None)
        queued = peek_fn() if callable(peek_fn) else []

        if any(
            isinstance(item, Mapping) and item.get("type") in ("focus_window", "launch_app")
            for item in queued
        ):
            return

        start_fn(state, executing_action=action, queued_actions=queued)

    def _execute_action_safely(
        self,
        step_index: int,
        action_type: str,
        action: Mapping[str, Any],
        frame: ScreenFrame,
        request: GoalRequest,
        *,
        before_action: Optional[Callable[[], Optional[tuple[str, str]]]],
    ) -> tuple[GoalStepResult, Optional[tuple[str, str]]]:
        try:
            return self._execute_action(
                step_index,
                action_type,
                action,
                frame,
                request,
                before_action=before_action,
            )
        except Exception as exc:
            return (
                GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="error",
                    frame_id=frame.frame_id,
                    message=f"{type(exc).__name__}: {exc}",
                ),
                None,
            )

    def _record_step_result(
        self,
        step_result: GoalStepResult,
        *,
        step_index: int,
        action_type: str,
        frame: ScreenFrame,
        steps: list[GoalStepResult],
        scratchpad: list[str],
    ) -> dict[str, Any]:
        steps.append(step_result)
        last_action = _compact_action(step_result)
        scratchpad.append(_scratch_entry(step_result))
        self._notify("step_finished", step=step_index, result=step_result.to_dict())

        if step_result.status == "error":
            self._finish_planner_stream()

        if len(scratchpad) > _SCRATCHPAD_LIMIT:
            del scratchpad[:-_SCRATCHPAD_LIMIT]

        self._debug(
            "step_finished",
            step=step_index,
            action=action_type,
            status=step_result.status,
            point=(
                step_result.resolved_point.to_dict()
                if step_result.resolved_point is not None
                else None
            ),
        )

        return last_action

    def _maybe_delay_after_action(
        self,
        step_result: GoalStepResult,
        action_type: str,
        *,
        frame: Optional[ScreenFrame] = None,
        action: Optional[Mapping[str, Any]] = None,
    ) -> None:

        if (
            step_result.status == "ok"
            and action_type in _DELAY_ACTIONS
            and self.post_action_delay_ms
        ):
            delay_ms = _post_action_delay_ms_for(self.post_action_delay_ms, action_type, action)

            if delay_ms <= 0:
                return

            target_delay_s = delay_ms / 1000.0

            if (
                frame is not None
                and getattr(frame, "captured_at", 0.0) > 0.0
                and self._last_action_wall_time is not None
                and self._last_action_finished_at is not None
            ):
                elapsed_s = max(0.0, self._clock() - self._last_action_wall_time)
                remaining_s = target_delay_s - elapsed_s

                if remaining_s > 0.0:
                    self._sleep(remaining_s)
            else:
                self._sleep(target_delay_s)

    def _snapshot_grounding_stats(self) -> Optional[dict[str, int]]:
        stats = getattr(self.locator, "grounding_stats", None)

        if isinstance(stats, Mapping):
            return {
                "hits": int(stats.get("hits", 0)),
                "misses": int(stats.get("misses", 0)),
            }

        return None

    def _emit_step_timing(
        self,
        *,
        step_index: int,
        action_type: str,
        status: str,
        frame: ScreenFrame,
        frame_unchanged: bool,
        observe_ms: float,
        plan_ms: float,
        execute_ms: float,
        delay_ms: float,
        total_ms: float,
        elapsed_since_last_action_ms: Optional[int],
        lookahead_cancelled: bool,
        grounding_before: Optional[dict[str, int]],
    ) -> None:
        fields: dict[str, Any] = {
            "step": step_index,
            "action": action_type,
            "status": status,
            "frame_id": frame.frame_id,
            "frame_unchanged": frame_unchanged,
            "observe_ms": round(observe_ms, 2),
            "plan_ms": round(plan_ms, 2),
            "execute_ms": round(execute_ms, 2),
            "refine_ms": round(getattr(self, "_last_step_refine_ms", 0.0), 2),
            "bridge_ms": round(
                max(0.0, execute_ms - getattr(self, "_last_step_refine_ms", 0.0)), 2
            ),
            "delay_ms": round(delay_ms, 2),
            "total_ms": round(total_ms, 2),
            "elapsed_since_last_action_ms": elapsed_since_last_action_ms,
            "lookahead_cancelled": lookahead_cancelled,
        }
        grounding_after = self._snapshot_grounding_stats()

        if grounding_before is not None and grounding_after is not None:
            fields["grounding_cache_hits"] = max(
                0, grounding_after["hits"] - grounding_before["hits"]
            )
            fields["grounding_cache_misses"] = max(
                0, grounding_after["misses"] - grounding_before["misses"]
            )

        stream_timing = getattr(self.planner, "last_stream_timing", None)

        if isinstance(stream_timing, Mapping):
            for key in ("ttft_ms", "first_action_ms", "decode_ms"):
                if stream_timing.get(key) is not None:
                    fields[key] = stream_timing[key]

            try:
                self.planner.last_stream_timing = None
            except Exception:
                pass

        planner_stats = getattr(self.planner, "stream_stats", None)

        if isinstance(planner_stats, Mapping):
            fields["planner_stream_stats"] = dict(planner_stats)

        self._notify("step_timing", **fields)

    def _finish_planner_stream(self) -> None:
        finish_stream = getattr(self.planner, "finish_stream", None)

        if callable(finish_stream):
            try:
                finish_stream()
            except Exception:
                pass

    def _build_goal_result(
        self,
        *,
        status: str,
        summary: str,
        steps: list[GoalStepResult],
        final_frame: Optional[ScreenFrame],
        started_at: float,
        counters: "_RunCounters",
    ) -> GoalResult:
        self._debug("goal_finished", status=status, steps=len(steps))
        usage = _aggregate_usage(
            steps,
            self._clock() - started_at,
            planner_input_tokens=counters.planner_input_tokens,
            planner_output_tokens=counters.planner_output_tokens,
            planner_calls=counters.planner_calls,
        )
        stream_stats = getattr(self.planner, "stream_stats", None)

        if isinstance(stream_stats, Mapping):
            for key, value in stream_stats.items():
                usage[f"planner_stream_{key}"] = int(value or 0)

        if counters.planner_calls > 0:
            usage["planner_response_chars"] = counters.planner_response_chars
            usage["planner_response_tokens_est"] = (counters.planner_response_chars + 3) // 4
            usage["planner_zero_usage_calls"] = counters.planner_zero_usage_calls
            usage["planner_max_step_out_tokens"] = counters.planner_max_step_out_tokens

        if counters.router_calls > 0:
            usage["router_calls"] = counters.router_calls
            usage["router_input_tokens"] = counters.router_input_tokens
            usage["router_output_tokens"] = counters.router_output_tokens

        return GoalResult(
            status=status,
            summary=summary,
            steps=steps,
            final_frame=final_frame,
            usage=usage,
        )

    def _refine_click_frame_xy(
        self,
        frame: ScreenFrame,
        frame_xy: tuple[float, float],
    ) -> tuple[tuple[float, float], Optional[dict[str, Any]]]:
        """Snap a click point just past the strongest nearby edge when enabled."""

        if not self.click_refine:
            return frame_xy, None

        refined = refine_click_point(
            frame,
            frame_xy[0],
            frame_xy[1],
            window=self.click_refine_window,
        )

        if not refined.applied:
            return frame_xy, None

        return (refined.x, refined.y), refined.to_metadata()


def _frame_diff_score(previous: ScreenFrame, current: ScreenFrame) -> float:
    from cecli.helpers.computer_use.utils.frame_bundle import frame_gray_diff_score

    return frame_gray_diff_score(previous.png, current.png)


def _frame_changed(previous: ScreenFrame, current: ScreenFrame) -> bool:
    return _frame_diff_score(previous, current) >= 0.5


def _run_awaitable(value: Any) -> Any:
    return run_awaitable_sync(value, exceptions=Exception)


@dataclass
class _RunCounters:
    planner_input_tokens: int = 0
    planner_output_tokens: int = 0
    planner_calls: int = 0
    router_calls: int = 0
    router_input_tokens: int = 0
    router_output_tokens: int = 0
    consecutive_non_json: int = 0
    planner_response_chars: int = 0
    planner_zero_usage_calls: int = 0
    planner_max_step_out_tokens: int = 0


@dataclass
class _StuckTracker:
    last_frame_digest: Optional[bytes] = None
    last_action_signature: Optional[str] = None
    stuck_count: int = 0
    state_action_counts: dict[tuple[bytes, str], int] = field(default_factory=dict)
    recent_actions: list[str] = field(default_factory=list)
    recent_frames: list[bytes] = field(default_factory=list)
    last_clipboard: Optional[str] = None


_TASKBAR_FILLER_WORDS = frozenset(
    {
        "icon",
        "button",
        "app",
        "application",
        "window",
        "tab",
        "tile",
        "in",
        "on",
        "at",
        "near",
        "the",
        "of",
        "from",
        "taskbar",
        "windows",
        "bottom",
        "dock",
        "bar",
        "system",
        "tray",
        "pinned",
        "open",
    }
)


def _match_open_window_from_taskbar_target(backend: Any, target_desc: str) -> Optional[str]:
    """Return an open window title matching a taskbar-icon click description, if any."""

    windows_fn = getattr(backend, "windows", None)

    if not callable(windows_fn):
        return None

    import re

    tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", target_desc.lower())
        if tok not in _TASKBAR_FILLER_WORDS and not tok.isdigit()
    ]

    if not tokens:
        return None

    try:
        entries = windows_fn()
    except Exception:
        return None

    if not isinstance(entries, (list, tuple)):
        return None

    query = " ".join(tokens)
    matches: list[str] = []

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue

        title = str(entry.get("title") or "").strip()
        process = str(entry.get("process") or entry.get("app") or "").strip()
        haystack = f"{title} {process}".lower()

        if title and (query in haystack or all(tok in haystack for tok in tokens)):
            matches.append(title)

    return matches[0] if len(matches) == 1 else None


def _encode_window_thumbnail(
    png_bytes: bytes, max_size: tuple[int, int] = (448, 256)
) -> tuple[bytes, bytes]:
    """Downscale a frame to a JPEG thumbnail and return its perceptual hash."""

    import io

    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail(max_size)
        fingerprint = perceptual_hash_image(rgb)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=65)
        return buf.getvalue(), fingerprint


def _format_clipboard_state(text: Optional[str], edge: int = 80) -> Optional[str]:
    from cecli.helpers.computer_use.utils.action_results import (
        _clipboard_head_tail_preview,
    )

    if not text:
        return None

    stripped = text.strip()

    if not stripped:
        return None

    preview = _clipboard_head_tail_preview(stripped, edge=edge)
    return f"({len(text)} chars) {preview}"


def _parse_inline_norm1000(x_val: Any, y_val: Any) -> Optional[tuple[float, float]]:
    import math

    if x_val is None or y_val is None or isinstance(x_val, bool) or isinstance(y_val, bool):
        return None

    try:
        nx = float(x_val)
        ny = float(y_val)
    except (TypeError, ValueError):
        return None

    if not (math.isfinite(nx) and math.isfinite(ny)):
        return None

    return (max(0.0, min(1000.0, nx)), max(0.0, min(1000.0, ny)))


def _is_placeholder_target_description(description: Optional[str]) -> bool:
    if not description:
        return False

    return description.strip().lower() in {
        "target",
        "start",
        "end",
        "element",
        "object",
        "point",
    }


def _parse_norm1000_spec(value: Any) -> Optional[tuple[float, float]]:
    if isinstance(value, Mapping):
        return _parse_inline_norm1000(value.get("x"), value.get("y"))

    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return _parse_inline_norm1000(value[0], value[1])

    return None


def _norm1000_frame_xy(frame: ScreenFrame, norm_xy: tuple[float, float]) -> tuple[float, float]:
    nx, ny = norm_xy
    return (
        max(0.0, min(float(frame.width - 1), (nx / 1000.0) * float(frame.width))),
        max(0.0, min(float(frame.height - 1), (ny / 1000.0) * float(frame.height))),
    )


def _crop_quarter_frame_around(
    frame: ScreenFrame,
    center: tuple[float, float],
    *,
    quality: int = 85,
) -> tuple[ScreenFrame, int, int]:
    """Crop a 1/2-width x 1/2-height (1/4-area) region centered on ``center``."""

    import io

    from PIL import Image

    crop_w = max(1, frame.width // 2)
    crop_h = max(1, frame.height // 2)
    left = max(0, min(frame.width - crop_w, int(round(center[0] - crop_w / 2.0))))
    top = max(0, min(frame.height - crop_h, int(round(center[1] - crop_h / 2.0))))
    right = left + crop_w
    bottom = top + crop_h

    img = Image.open(io.BytesIO(frame.png)).convert("RGB")
    if img.size != (frame.width, frame.height):
        img = img.resize((frame.width, frame.height))

    crop_img = img.crop((left, top, right, bottom))
    buf = io.BytesIO()
    crop_img.save(buf, format="JPEG", quality=quality)
    crop_frame = ScreenFrame(
        frame_id=f"{frame.frame_id}-qcrop",
        png=buf.getvalue(),
        width=crop_w,
        height=crop_h,
        origin_x=frame.origin_x + left,
        origin_y=frame.origin_y + top,
        scale=frame.scale,
        captured_at=frame.captured_at,
    )
    return (crop_frame, left, top)


_INLINE_KEY_TOKENS = frozenset(
    {
        "enter",
        "return",
        "tab",
        "esc",
        "escape",
        "backspace",
        "bs",
        "delete",
        "del",
        "space",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pgup",
        "pgdn",
        "pageup",
        "pagedown",
        "insert",
        "ins",
        *(f"f{n}" for n in range(1, 13)),
    }
)


def _strip_inline_key_tokens(text: str) -> tuple[str, list[str]]:
    """Strip ``{KEY}`` tokens from typed text while honoring Python ``{{``/``}}`` escaping."""

    if "{" not in text and "}" not in text:
        return text, []

    out: list[str] = []
    stripped: list[str] = []
    i = 0
    length = len(text)

    while i < length:
        ch = text[i]

        if ch == "{":
            if i + 1 < length and text[i + 1] == "{":
                out.append("{")
                i += 2
                continue

            close = text.find("}", i + 1)

            if close != -1:
                inner = text[i + 1 : close].strip()

                if inner.lower() in _INLINE_KEY_TOKENS:
                    stripped.append(text[i : close + 1])
                    i = close + 1
                    continue

        elif ch == "}":
            if i + 1 < length and text[i + 1] == "}":
                out.append("}")
                i += 2
                continue

        out.append(ch)
        i += 1

    return "".join(out), stripped


def _post_action_delay_ms_for(
    base_delay_ms: int,
    action_type: str,
    action: Optional[Mapping[str, Any]] = None,
) -> int:
    """Return the two-bin post-action settle delay (fast local input vs standard UI action)."""

    base = max(0, int(base_delay_ms or 0))

    if base == 0:
        return 0

    if action_type in ("key", "type_text"):
        return base // 2

    if action_type == "move":
        then_val = (
            str((action or {}).get("then") or "")
            .strip()
            .lower()
            .replace("-", "_")
            .replace(" ", "_")
        )

        if then_val not in _CLICK_THEN_ACTIONS and then_val not in ("select", "drag"):
            return base // 2

    return base
