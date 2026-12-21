"""Synchronous ephemeral goal loop for computer-use tasks."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from cecli.helpers.computer_use.grounding.lalc import LookAndLookCloser  # noqa: F401
from cecli.helpers.computer_use.grounding.locator import (  # noqa: F401
    _CURSOR_CROP_SIDE,
    _INSPECT_CROP_SIDE,
    _REFINE_CROP_SIDE,
    _REFINE_MIN_HEIGHT,
    _REFINE_MIN_WIDTH,
    LalcLocator,
    LocatedPoint,
    _combine_native_refined_located,
    _combine_refined_located,
    _located_metadata,
    _normalize_located,
    _optional_float,
    _refinement_crop_box,
    _rescale_located,
    _shift_located,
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
from cecli.helpers.computer_use.utils.decisions import (
    answer_probability,
    decision_state_for_frame,
    decision_state_from_png,
    extract_usage,
    locator_decision_client,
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

_SCRATCHPAD_LIMIT = 12
_SCROLL_UNTIL_DEFAULT_MAX = 6
_SCROLL_UNTIL_MAX = 10
_SCROLL_UNTIL_THRESHOLD = 0.65
_SCROLL_UNTIL_MIN_SETTLE_MS = 250
_WAIT_POLL_MS = 200
_SETTLE_WAIT_MIN_MS = 500
_SETTLE_UNCHANGED_CAP_MS = 400
_BATCH_CHANGE_THRESHOLD = 20.0
_DELAY_ACTIONS = frozenset({"move", "click", "drag", "scroll", "type_text", "key"})

_point_from = point_from
_frame_point = frame_point
_point_to_frame_xy = point_to_frame_xy


class GoalLoop:
    """Runs one goal as a bounded, serialized sequence of screen actions."""

    def __init__(
        self,
        backend: Any,
        planner: Any,
        locator: Optional[LalcLocator] = None,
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
    ) -> None:
        self.backend = backend
        self.planner = planner
        self.locator = locator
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
        self._pending_inspect: Optional[tuple[ScreenFrame, str]] = None
        self._cursor_point: Optional[Point] = None
        self._cursor_frame_xy: Optional[tuple[float, float]] = None
        self._last_clipboard: Optional[str] = None
        self._logger = logger_override or logger
        self._observer = observer
        self._visibility_fn = visibility_fn
        self._router = router if router is not None else PlanRouter()
        self._verify_done_fn = verify_done_fn

        if (
            hasattr(self.planner, "stale_check_fn")
            and getattr(self.planner, "stale_check_fn", None) is None
        ):
            lalc = getattr(self.locator, "_lalc", None)

            if getattr(lalc, "client", None) is not None:
                self.planner.stale_check_fn = self._check_stale_action_with_decisions
        self._last_step_settled = False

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
                stop = before_action()
                if stop is not None:
                    status, summary = stop
                    break

                pending_frame = self._pending_frame
                self._pending_frame = None
                frame, visible_windows, active_window = self._observe_with_windows(pending_frame)

                final_frame = frame
                frame_digest = hashlib.sha256(frame.png).digest()

                if (
                    prev_observed_digest is not None
                    and last_action is not None
                    and last_action.get("action") != "wait"
                    and frame_digest == prev_observed_digest
                ):
                    last_action = dict(last_action, screen_unchanged=True)

                prev_observed_digest = frame_digest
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
                    cursor_xy=self._cursor_frame_xy,
                    windows=visible_windows,
                    active_window=active_window,
                )
                self._active_goal_state = state
                self._debug("step_started", step=step_index, frame_id=frame.frame_id)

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
                    stuck_step = GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="needs_user",
                        frame_id=frame.frame_id,
                        message=stuck_reason,
                        action_input=_action_input_for_scratch(action_type, action),
                    )
                    steps.append(stuck_step)
                    self._notify("step_finished", step=step_index, result=stuck_step.to_dict())
                    status = "needs_user"
                    summary = stuck_reason
                    break

                self._maybe_prefetch(state, action_type, action)
                step_result, terminal = self._execute_action_safely(
                    step_index,
                    action_type,
                    action,
                    frame,
                    request,
                    before_action=before_action,
                )
                last_action = self._record_step_result(
                    step_result,
                    step_index=step_index,
                    action_type=action_type,
                    frame=frame,
                    steps=steps,
                    scratchpad=scratchpad,
                )

                if terminal is not None:
                    status, summary = terminal
                    break

                self._maybe_delay_after_action(step_result, action_type)
        finally:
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

    def _observe_with_windows(
        self, existing_frame: Optional[ScreenFrame] = None
    ) -> tuple[ScreenFrame, Optional[list[str]], Optional[str]]:
        """Capture a frame and window list concurrently, or reuse ``existing_frame``."""

        if existing_frame is not None:
            visible_windows, active_window = _list_backend_windows(self.backend)
            return existing_frame, visible_windows, active_window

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

        base_state = getattr(self, "_active_goal_state", None)
        prefetch = getattr(self.planner, "prefetch_next_action", None)

        if base_state is None or not callable(prefetch):
            return

        from dataclasses import replace

        try:
            fresh_frame, visible_windows, active_window = self._observe_with_windows()
            mid_state = replace(
                base_state,
                frame=fresh_frame,
                windows=visible_windows,
                active_window=active_window,
            )
            prefetch(mid_state, wait_action)
        except Exception:
            pass

    def _notify(self, event: str, **fields: Any) -> None:
        """Send a best-effort progress event to the optional observer."""

        if self._observer is None:
            return

        try:
            self._observer(event, fields)
        except Exception:
            pass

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

        if action_type == "wait":
            return self._execute_wait(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "done":
            return self._execute_done(
                step_index, action_type, action, frame, request, stop_check=stop_check
            )

        if action_type == "ask_user":
            return self._execute_ask_user(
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
                    sub_type in {"type_text", "click"}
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

            if (
                sub_index < len(capped) - 1
                and sub_type in _DELAY_ACTIONS
                and self.post_action_delay_ms
            ):
                self._sleep(self.post_action_delay_ms / 1000.0)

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
            else ("ok" if all_ok else (last_sub.status if last_sub else "error"))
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
        description = action.get("target") or action.get("description")
        point_value = action.get("point")

        if not description and point_value is None:
            return (
                _step_error(step_index, action_type, frame, "move requires a target or point"),
                None,
            )

        located: Optional[LocatedPoint] = None
        target_desc: Optional[str] = None
        near_cursor = bool(action.get("near_cursor"))

        if description:
            target_desc = str(description)
            located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

            frame_xy = (located.x, located.y)
            point = _frame_point(frame, located.x, located.y)
        else:
            raw_point = _point_from(point_value)
            frame_xy = (float(raw_point.x), float(raw_point.y))
            point = _frame_point(frame, raw_point.x, raw_point.y)

        result = self.backend.move(point)
        self._remember_cursor(point, frame_xy)
        action_input: dict[str, Any] = {}

        if target_desc:
            action_input["target"] = target_desc
        else:
            action_input["point"] = point.to_dict()

        if near_cursor:
            action_input["near_cursor"] = True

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
        button = str(action.get("button", "left"))
        count = int(action.get("count", 1))
        near_cursor = bool(action.get("near_cursor"))
        located = None
        target_desc = None

        if not description:
            if self._cursor_point is None:
                return _step_error(step_index, action_type, frame, "click requires a target"), None

            point = self._cursor_point
            frame_xy = self._cursor_frame_xy
            action_input = {"at_cursor": True, "button": button, "count": count}
        else:
            target_desc = str(description)
            located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

            frame_xy = (located.x, located.y)
            point = _frame_point(frame, located.x, located.y)
            action_input = {"target": target_desc, "button": button, "count": count}

            if near_cursor:
                action_input["near_cursor"] = True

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

        if end_value is None:
            return _step_error(step_index, action_type, frame, "drag requires start and end"), None

        from_cursor = False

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

        point = None
        target = None
        location = None
        point_value = action.get("point")

        if point_value is not None:
            point, target, located = self._resolve_plan_point(frame, point_value, refine=False)

            if located is not None:
                location = _location_metadata(located)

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
        text = str(action.get("text", action.get("value", "")))
        result = self.backend.type_text(text)

        return (
            _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                action_input={"text": _text_preview(text), "length": len(text)},
            ),
            None,
        )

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

        if target_value is None:
            return (
                _step_error(step_index, action_type, frame, "inspect requires a target or point"),
                None,
            )

        located: Optional[LocatedPoint] = None
        target_desc: Optional[str] = None

        if isinstance(target_value, str) and target_value.strip():
            target_desc = target_value.strip()
            locator = self.locator or LalcLocator()
            self.locator = locator
            located = locator.locate(frame, target_desc, refine=False, max_guesses=1)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(step_index, action_type, frame, stop, target=target_desc), stop

            center_xy = (located.x, located.y)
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

        resolved_id, resolved_label = _resolve_window_target(self.backend, window_query)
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
            changed, waited_ms = self._wait_until_changed(frame, max(0.0, float(duration_ms)))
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
        duration_s = max(0.0, float(duration_ms)) / 1000.0

        auto_settle = duration_s * 1000.0 >= _SETTLE_WAIT_MIN_MS and action.get("fixed") is not True

        if auto_settle:
            self._last_step_settled = True
            changed, waited_ms = self._wait_until_settled(frame, max(0.0, float(duration_ms)))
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

    def _execute_ask_user(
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
            action.get("question")
            or action.get("message")
            or action.get("summary")
            or "User input required"
        )

        return GoalStepResult(
            step=step_index,
            action=action_type,
            status="needs_user",
            message=question,
            frame_id=frame.frame_id,
        ), ("needs_user", question)

    def _verify_goal_done(self, frame: ScreenFrame, request: GoalRequest) -> tuple[bool, int, int]:
        """Verify via the fast decision model that the entire goal is complete on screen."""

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
        question = decisions.predicate(
            "Does this screenshot show that the ENTIRE goal and ALL success criteria are completely finished?",
            true="Every required step and deliverable of the goal is visibly complete on screen.",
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
            locator = self.locator or LalcLocator()
            self._bind_locator_crop_fn(locator)
            self.locator = locator
            located = locator.locate(frame, description, refine=refine)

            return _frame_point(frame, located.x, located.y), description, located

        raw_point = _point_from(value)

        return _frame_point(frame, raw_point.x, raw_point.y), None, None

    def _resolve_drag_descriptions(
        self, frame: ScreenFrame, start_desc: str, end_desc: str
    ) -> tuple[LocatedPoint, LocatedPoint]:
        locator = self.locator or LalcLocator()
        self.locator = locator
        self._bind_locator_crop_fn(locator)

        async def resolve_both() -> tuple[LocatedPoint, LocatedPoint]:
            await locator._ensure_probed_async(frame)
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
        locator = self.locator or LalcLocator()
        self.locator = locator
        self._bind_locator_crop_fn(locator)

        if near_cursor and self._cursor_frame_xy is not None:
            return locator.locate_near_point(frame, description, self._cursor_frame_xy)

        return locator.locate(frame, description, cursor_xy=self._cursor_frame_xy)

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
        settle_s = max(self.post_action_delay_ms, _SCROLL_UNTIL_MIN_SETTLE_MS) / 1000.0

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

            self._sleep(settle_s)
            next_frame = self.backend.observe()

            if not _frame_changed(prev_frame, next_frame):
                boundary_reached = True
                prev_frame = next_frame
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

                if not require_change and not changed and stable and waited_ms >= unchanged_cap_ms:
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
        self._pending_frame = None
        self._pending_inspect = None
        self._cursor_point = None
        self._cursor_frame_xy = None
        self._last_clipboard = None
        self._done_rejections = 0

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
        if action_type == "wait":
            tracker.stuck_count = 0
            tracker.last_frame_digest = None
            tracker.last_action_signature = None
            tracker.recent_actions.clear()

            return None

        if (
            frame_digest == tracker.last_frame_digest
            and action_signature == tracker.last_action_signature
        ):
            tracker.stuck_count += 1
        else:
            tracker.stuck_count = 1
            tracker.last_frame_digest = frame_digest
            tracker.last_action_signature = action_signature

        pair_key = (frame_digest, action_signature)
        pair_count = tracker.state_action_counts.get(pair_key, 0) + 1
        tracker.state_action_counts[pair_key] = pair_count
        tracker.recent_actions.append(action_signature)
        max_window = 4 * self.stuck_repeat_limit + 4

        if len(tracker.recent_actions) > max_window:
            del tracker.recent_actions[:-max_window]

        if tracker.stuck_count >= self.stuck_repeat_limit:
            return (
                f"Repeated action {action_type!r} on an unchanged screen "
                f"{tracker.stuck_count} times; asking user to redirect."
            )

        if pair_count >= self.stuck_repeat_limit:
            return (
                f"Repeated action {action_type!r} on the same screen state "
                f"{pair_count} times; asking user to redirect."
            )

        cycle_len = _detect_action_cycle(tracker.recent_actions, self.stuck_repeat_limit)

        if cycle_len is not None:
            return (
                f"Detected a repeating {cycle_len}-step action cycle "
                f"({self.stuck_repeat_limit} times); asking user to redirect."
            )

        return None

    def _maybe_prefetch(
        self, state: GoalState, action_type: str, action: Mapping[str, Any]
    ) -> None:
        if _should_skip_prefetch(action_type, action):
            return

        prefetch = getattr(self.planner, "prefetch_next_action", None)

        if callable(prefetch):
            try:
                prefetch(state, action)
            except Exception:
                pass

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

    def _maybe_delay_after_action(self, step_result: GoalStepResult, action_type: str) -> None:
        if (
            step_result.status == "ok"
            and action_type in _DELAY_ACTIONS
            and self.post_action_delay_ms
        ):
            self._sleep(self.post_action_delay_ms / 1000.0)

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


def _frame_diff_score(previous: ScreenFrame, current: ScreenFrame) -> float:
    if previous.png == current.png:
        return 0.0

    try:
        prev_img = _decode_frame(previous).convert("L").resize((64, 64))
        curr_img = _decode_frame(current).convert("L").resize((64, 64))
        prev_bytes = prev_img.tobytes()
        curr_bytes = curr_img.tobytes()

        return sum(abs(a - b) for a, b in zip(prev_bytes, curr_bytes)) / len(prev_bytes)
    except Exception:
        return 255.0 if previous.png != current.png else 0.0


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


@dataclass
class _StuckTracker:
    last_frame_digest: Optional[bytes] = None
    last_action_signature: Optional[str] = None
    stuck_count: int = 0
    state_action_counts: dict[tuple[bytes, str], int] = field(default_factory=dict)
    recent_actions: list[str] = field(default_factory=list)
