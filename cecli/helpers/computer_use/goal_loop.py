"""Synchronous ephemeral goal loop for computer-use tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import inspect
import io
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from PIL import Image

from cecli.helpers.computer_use.lalc import LookAndLookCloser
from cecli.helpers.computer_use.lease import ControlBusy, InMemoryControlLease
from cecli.helpers.computer_use.router import ActivePlan, PlanRouter
from cecli.helpers.computer_use.types import (
    BackendResult,
    GoalRequest,
    GoalResult,
    GoalState,
    GoalStepResult,
    Point,
    ScreenFrame,
)

logger = logging.getLogger(__name__)

_SCRATCHPAD_LIMIT = 12
_SCRATCH_TEXT_LIMIT = 160
_MAX_DECISION_IMAGE_SIDE = 1560
_REFINE_MIN_WIDTH = 1600
_REFINE_MIN_HEIGHT = 900
_REFINE_CROP_SIDE = 640
_INSPECT_CROP_SIDE = 480
_CURSOR_CROP_SIDE = 320
_SCROLL_UNTIL_DEFAULT_MAX = 6
_SCROLL_UNTIL_MAX = 10
_SCROLL_UNTIL_THRESHOLD = 0.65
_SCROLL_UNTIL_MIN_SETTLE_MS = 250
_WAIT_POLL_MS = 200
_SETTLE_WAIT_MIN_MS = 500
_SETTLE_UNCHANGED_CAP_MS = 400
_BATCH_CHANGE_THRESHOLD = 20.0
_DELAY_ACTIONS = frozenset({"move", "click", "drag", "scroll", "type_text", "key"})
_COPY_SHORTCUTS = frozenset({"^c", "^x", "~c", "~x"})


@dataclass(frozen=True)
class LocatedPoint:
    """Resolved target coordinates plus optional confidence."""

    x: float
    y: float
    confidence: Optional[float] = None
    raw: Any = None
    step1_xy: Optional[tuple[float, float]] = None
    guesses_executed: Optional[int] = None
    gate_triggered: Optional[bool] = None
    gate_reasons: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    mode_family: Optional[str] = None


class LalcLocator:
    """Session-cached wrapper around ``LookAndLookCloser``.

    A probe runs at most once per session before the first locate call. Tests
    can inject a synchronous ``locate_fn(frame, description)`` to avoid the
    decisions API and network access entirely.
    """

    def __init__(
        self,
        lalc: Optional[LookAndLookCloser] = None,
        locate_fn: Optional[Callable[[ScreenFrame, str], Any]] = None,
        session_id: str = "default",
        refine_crop_side: int = _REFINE_CROP_SIDE,
        probe_cache_key: Optional[tuple[Any, Any]] = None,
        probe_cache_path: Optional[Path] = None,
        crop_fn: Optional[Callable[[tuple[int, int, int, int]], ScreenFrame]] = None,
    ) -> None:
        self._lalc = lalc if lalc is not None else (None if locate_fn else LookAndLookCloser())
        self._locate_fn = locate_fn
        self.session_id = session_id
        self._refine_crop_side = max(0, int(refine_crop_side))
        self._probe_cache_key = probe_cache_key
        self._probe_cache_path = probe_cache_path
        self._crop_fn = crop_fn
        self._probed_sessions: set[str] = set()
        self._preset_mode = self._lalc.mode_family is not None if self._lalc is not None else False

    def locate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Resolve ``description`` against ``frame`` synchronously."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = _run_awaitable(
            self._alocate(
                frame,
                description,
                session_id or self.session_id,
                cursor_xy=cursor_xy,
                refine=refine,
                max_guesses=max_guesses,
            )
        )

        return _normalize_located(result)

    async def alocate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Async variant of :meth:`locate`."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = await self._alocate(
            frame,
            description,
            session_id or self.session_id,
            cursor_xy=cursor_xy,
            refine=refine,
            max_guesses=max_guesses,
        )

        return _normalize_located(result)

    async def _alocate(
        self,
        frame: ScreenFrame,
        description: str,
        session_id: str,
        *,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> Any:
        if self._lalc is None:
            raise RuntimeError("LALC locator is not configured")

        raw_image = _decode_frame(frame)
        await self._ensure_probed(raw_image, session_id)

        locate_raw = (
            _draw_cursor_on_image(raw_image, cursor_xy)
            if cursor_xy is not None
            else raw_image
        )

        image, scale_x, scale_y = _fit_decision_image(locate_raw, self._lalc)
        frame_scale = frame.scale if frame.scale else 1.0
        use_native_crop = (
            refine
            and frame_scale < 1.0
            and self._crop_fn is not None
            and self._refine_crop_side > 0
        )
        should_refine = use_native_crop or (refine and self._should_refine(locate_raw))
        coarse = _normalize_located(
            _rescale_located(
                await self._locate(
                    image,
                    description,
                    max_guesses=1 if should_refine else max_guesses,
                ),
                scale_x,
                scale_y,
            )
        )

        if not should_refine:
            return coarse

        if use_native_crop and self._crop_fn is not None:
            phys_x = frame.origin_x + coarse.x / frame_scale
            phys_y = frame.origin_y + coarse.y / frame_scale
            phys_width = max(1, int(round(raw_image.width / frame_scale)))
            phys_height = max(1, int(round(raw_image.height / frame_scale)))
            phys_crop_box = _refinement_crop_box(
                (phys_x, phys_y),
                phys_width,
                phys_height,
                self._refine_crop_side,
            )

            try:
                crop_frame = self._crop_fn(phys_crop_box)
                crop_image = _decode_frame(crop_frame)
                refined = _normalize_located(
                    await self._lalc.locate(crop_image, description, auto_probe=True)
                )
            except Exception:
                return coarse

            return _combine_native_refined_located(coarse, refined, frame, crop_frame)

        crop_box = _refinement_crop_box(
            (coarse.x, coarse.y),
            locate_raw.width,
            locate_raw.height,
            self._refine_crop_side,
        )
        refined_crop = locate_raw.crop(crop_box)
        refined = _normalize_located(
            await self._lalc.locate(refined_crop, description, auto_probe=True)
        )

        return _combine_refined_located(coarse, refined, crop_box)

    def locate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        center_xy: tuple[float, float],
        *,
        crop_side: int = _CURSOR_CROP_SIDE,
        session_id: Optional[str] = None,
    ) -> LocatedPoint:
        """Resolve ``description`` in a tight native crop around ``center_xy``."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = _run_awaitable(
            self._alocate_near_point(
                frame,
                description,
                center_xy,
                crop_side=crop_side,
                session_id=session_id or self.session_id,
            )
        )

        return _normalize_located(result)

    async def _alocate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        center_xy: tuple[float, float],
        *,
        crop_side: int,
        session_id: str,
    ) -> LocatedPoint:
        if self._lalc is None:
            raise RuntimeError("LALC locator is not configured")

        raw_image = _decode_frame(frame)

        await self._ensure_probed(raw_image, session_id)

        crop_box = _refinement_crop_box(
            center_xy,
            raw_image.width,
            raw_image.height,
            crop_side,
        )
        crop_image = raw_image.crop(crop_box)
        crop_image = _draw_cursor_on_image(
            crop_image,
            (center_xy[0] - crop_box[0], center_xy[1] - crop_box[1]),
        )
        located = _normalize_located(
            await self._lalc.locate(crop_image, description, auto_probe=True)
        )

        return _shift_located(located, crop_box)

    def _should_refine(self, image: Image.Image) -> bool:
        if self._refine_crop_side <= 0:
            return False

        return (
            max(image.width, image.height) >= _REFINE_MIN_WIDTH
            and min(image.width, image.height) >= _REFINE_MIN_HEIGHT
            and min(image.width, image.height) > self._refine_crop_side
        )

    @property
    def probed_sessions(self) -> set[str]:
        """Return a copy of sessions whose probe has been cached."""

        return set(self._probed_sessions)

    async def _locate(
        self,
        image: Image.Image,
        description: str,
        *,
        max_guesses: Optional[int] = None,
    ) -> Any:
        locate = self._lalc.locate

        if max_guesses is None:
            return await locate(image, description, auto_probe=True)

        try:
            parameters = inspect.signature(locate).parameters
        except (TypeError, ValueError):
            parameters = {}

        accepts_max_guesses = "max_guesses" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

        if not accepts_max_guesses:
            return await locate(image, description, auto_probe=True)

        try:
            return await locate(
                image, description, auto_probe=True, max_guesses=max_guesses
            )
        except TypeError:
            return await locate(image, description, auto_probe=True)

    async def _ensure_probed(self, raw_image: Image.Image, session_id: str) -> None:
        if session_id in self._probed_sessions:
            return

        if not self._preset_mode:
            probe_image, _, _ = _fit_decision_image(raw_image, self._lalc)
            await self._lalc.probe(probe_image)
            self._save_probe_cache()

        self._probed_sessions.add(session_id)

    async def _ensure_probed_async(
        self, frame: ScreenFrame, session_id: Optional[str] = None
    ) -> None:
        if self._locate_fn is not None:
            return

        if self._lalc is None:
            return

        raw_image = _decode_frame(frame)
        await self._ensure_probed(raw_image, session_id or self.session_id)

    def _save_probe_cache(self) -> None:
        if self._probe_cache_key is None:
            return

        if self._lalc is None:
            return

        try:
            from cecli.helpers.computer_use.probe_cache import save_cached_mode_family

            api, model_name = self._probe_cache_key
            save_cached_mode_family(
                api,
                model_name,
                self._lalc.mode_family,
                cache_path=self._probe_cache_path,
            )
        except Exception:
            pass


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
        self._last_step_settled = False
        final_frame: Optional[ScreenFrame] = None
        status = "max_steps"
        summary = f"Reached max_steps={request.max_steps} without completing goal"

        started_at = self._clock()
        timeout_s = request.timeout_s if request.timeout_s is not None else self.timeout_s
        last_frame_digest: Optional[bytes] = None
        prev_observed_digest: Optional[bytes] = None
        last_action_signature: Optional[str] = None
        stuck_count = 0
        state_action_counts: dict[tuple[bytes, str], int] = {}
        recent_actions: list[str] = []
        planner_input_tokens = 0
        planner_output_tokens = 0
        planner_calls = 0
        active_plan: Optional[ActivePlan] = None
        router_calls = 0
        router_input_tokens = 0
        router_output_tokens = 0
        self._pending_frame = None
        self._pending_inspect = None
        self._cursor_point = None
        self._cursor_frame_xy = None
        self._last_clipboard = None
        self._done_rejections = 0
        consecutive_non_json = 0
        last_renew = started_at
        renew_interval = max(0.5, self.lease_ttl_ms / 3000.0)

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
                    action: Optional[Mapping[str, Any]] = None

                    while active_plan is not None and self._router.can_route(self.locator):
                        self._notify(
                            "routing",
                            step=step_index,
                            frame_id=frame.frame_id,
                            plan_step=active_plan.current_step,
                            plan_index=active_plan.step_index,
                        )
                        decision = self._router.route(
                            state, active_plan, locator=self.locator
                        )
                        router_calls += 1
                        router_input_tokens += decision.input_tokens
                        router_output_tokens += decision.output_tokens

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
                            active_plan.record_action(
                                f"{decision.route}({decision.target or ''})"
                            )
                            action = routed_action
                            break

                        active_plan = None
                        break

                    if action is None:
                        self._notify(
                            "planning",
                            step=step_index,
                            frame_id=frame.frame_id,
                            active_window=active_window,
                            windows=visible_windows,
                        )
                        action = self._next_action(state)
                        planner_calls += 1
                        p_in, p_out = _extract_planner_usage(self.planner)
                        planner_input_tokens += p_in
                        planner_output_tokens += p_out
                        consecutive_non_json = 0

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
                                continue

                            active_plan = None
                except Exception as exc:
                    if _is_non_json_planner_error(exc) and consecutive_non_json < 10:
                        consecutive_non_json += 1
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

                stuck_reason: Optional[str] = None

                if action_type == "wait":
                    stuck_count = 0
                    last_frame_digest = None
                    last_action_signature = None
                    recent_actions.clear()
                else:
                    if frame_digest == last_frame_digest and action_signature == last_action_signature:
                        stuck_count += 1
                    else:
                        stuck_count = 1
                        last_frame_digest = frame_digest
                        last_action_signature = action_signature

                    pair_key = (frame_digest, action_signature)
                    pair_count = state_action_counts.get(pair_key, 0) + 1
                    state_action_counts[pair_key] = pair_count
                    recent_actions.append(action_signature)
                    max_window = 4 * self.stuck_repeat_limit + 4

                    if len(recent_actions) > max_window:
                        del recent_actions[:-max_window]

                    if stuck_count >= self.stuck_repeat_limit:
                        stuck_reason = (
                            f"Repeated action {action_type!r} on an unchanged screen "
                            f"{stuck_count} times; asking user to redirect."
                        )
                    elif pair_count >= self.stuck_repeat_limit:
                        stuck_reason = (
                            f"Repeated action {action_type!r} on the same screen state "
                            f"{pair_count} times; asking user to redirect."
                        )
                    else:
                        cycle_len = _detect_action_cycle(recent_actions, self.stuck_repeat_limit)

                        if cycle_len is not None:
                            stuck_reason = (
                                f"Detected a repeating {cycle_len}-step action cycle "
                                f"({self.stuck_repeat_limit} times); asking user to redirect."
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

                skip_prefetch = _should_skip_prefetch(action_type, action)

                if not skip_prefetch:
                    prefetch = getattr(self.planner, "prefetch_next_action", None)

                    if callable(prefetch):
                        try:
                            prefetch(state, action)
                        except Exception:
                            pass
                try:
                    step_result, terminal = self._execute_action(
                        step_index,
                        action_type,
                        action,
                        frame,
                        request,
                        before_action=before_action,
                    )
                except Exception as exc:
                    step_result = GoalStepResult(
                        step=step_index,
                        action=action_type,
                        status="error",
                        frame_id=frame.frame_id,
                        message=f"{type(exc).__name__}: {exc}",
                    )
                    terminal = None

                steps.append(step_result)
                last_action = _compact_action(step_result)
                scratchpad.append(_scratch_entry(step_result))
                self._notify(
                    "step_finished", step=step_index, result=step_result.to_dict()
                )

                if step_result.status == "error":
                    finish_stream = getattr(self.planner, "finish_stream", None)

                    if callable(finish_stream):
                        try:
                            finish_stream()
                        except Exception:
                            pass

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

                if terminal is not None:
                    status, summary = terminal
                    break

                if (
                    step_result.status == "ok"
                    and action_type in _DELAY_ACTIONS
                    and self.post_action_delay_ms
                ):
                    self._sleep(self.post_action_delay_ms / 1000.0)
        finally:
            finish_stream = getattr(self.planner, "finish_stream", None)

            if callable(finish_stream):
                try:
                    finish_stream()
                except Exception:
                    pass

            self.lease.release(lease_info)

        self._debug("goal_finished", status=status, steps=len(steps))

        usage = _aggregate_usage(
            steps,
            self._clock() - started_at,
            planner_input_tokens=planner_input_tokens,
            planner_output_tokens=planner_output_tokens,
            planner_calls=planner_calls,
        )

        stream_stats = getattr(self.planner, "stream_stats", None)

        if isinstance(stream_stats, Mapping):
            for key, value in stream_stats.items():
                usage[f"planner_stream_{key}"] = int(value or 0)

        if router_calls > 0:
            usage["router_calls"] = router_calls
            usage["router_input_tokens"] = router_input_tokens
            usage["router_output_tokens"] = router_output_tokens
        return GoalResult(
            status=status,
            summary=summary,
            steps=steps,
            final_frame=final_frame,
            usage=usage,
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
    def _prefetch_mid_batch(
        self, frame: ScreenFrame, wait_action: Mapping[str, Any]
    ) -> None:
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
        def stop_check() -> Optional[tuple[str, str]]:
            return before_action() if before_action is not None else None

        if action_type not in ("wait", "batch"):
            self._last_step_settled = False
            self._pending_frame = None

        if action_type == "batch":
            sub_actions = action.get("actions")

            if not isinstance(sub_actions, list) or not sub_actions:
                return _step_error(
                    step_index, action_type, frame, "batch requires a non-empty actions list"
                ), None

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
                        interrupted_reason = (
                            "batch interrupted: unexpected screen change"
                        )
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

            return GoalStepResult(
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
            ), terminal_result

        if action_type == "move":
            description = action.get("target") or action.get("description")
            point_value = action.get("point")

            if not description and point_value is None:
                return _step_error(
                    step_index, action_type, frame, "move requires a target or point"
                ), None

            located: Optional[LocatedPoint] = None
            target_desc: Optional[str] = None
            near_cursor = bool(action.get("near_cursor"))

            if description:
                target_desc = str(description)
                located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
                stop = stop_check()

                if stop is not None:
                    return _step_stopped(
                        step_index, action_type, frame, stop, target=target_desc
                    ), stop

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

            return _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=target_desc,
                point=point,
                confidence=located.confidence if located is not None else None,
                action_input=action_input,
                location=_location_metadata(located),
            ), None

        if action_type == "click":
            description = action.get("target") or action.get("description")
            button = str(action.get("button", "left"))
            count = int(action.get("count", 1))
            near_cursor = bool(action.get("near_cursor"))
            located = None
            target_desc = None

            if not description:
                if self._cursor_point is None:
                    return _step_error(
                        step_index, action_type, frame, "click requires a target"
                    ), None

                point = self._cursor_point
                frame_xy = self._cursor_frame_xy
                action_input = {"at_cursor": True, "button": button, "count": count}
            else:
                target_desc = str(description)
                located = self._locate_target(frame, target_desc, near_cursor=near_cursor)
                stop = stop_check()

                if stop is not None:
                    return _step_stopped(
                        step_index, action_type, frame, stop, target=target_desc
                    ), stop

                frame_xy = (located.x, located.y)
                point = _frame_point(frame, located.x, located.y)
                action_input = {"target": target_desc, "button": button, "count": count}

                if near_cursor:
                    action_input["near_cursor"] = True

            result = self.backend.click(point, button=button, count=count)
            self._remember_cursor(point, frame_xy)

            return _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=target_desc,
                point=point,
                confidence=located.confidence if located is not None else None,
                action_input=action_input,
                location=_location_metadata(located),
            ), None

        if action_type == "drag":
            start_value = action.get("start") if "start" in action else action.get("from")
            end_value = action.get("end") if "end" in action else action.get("to")

            if end_value is None:
                return _step_error(
                    step_index, action_type, frame, "drag requires start and end"
                ), None

            from_cursor = False

            if start_value is None:
                if self._cursor_point is None:
                    return _step_error(
                        step_index, action_type, frame, "drag requires start and end"
                    ), None

                start = self._cursor_point
                start_target = None
                start_located = None
                from_cursor = True
                end, end_target, end_located = self._resolve_plan_point(
                    frame, end_value
                )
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
                start, start_target, start_located = self._resolve_plan_point(
                    frame, start_value
                )
                end, end_target, end_located = self._resolve_plan_point(
                    frame, end_value
                )
            stop = stop_check()

            if stop is not None:
                return _step_stopped(
                    step_index, action_type, frame, stop, target=start_target
                ), stop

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

            return _step_from_result(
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
            ), None

        if action_type == "scroll":
            direction = action.get("direction")

            if not direction:
                return _step_error(
                    step_index, action_type, frame, "scroll requires a direction"
                ), None

            point = None
            target = None
            location = None
            point_value = action.get("point")

            if point_value is not None:
                point, target, located = self._resolve_plan_point(
                    frame, point_value, refine=False
                )

                if located is not None:
                    location = _location_metadata(located)

            stop = stop_check()

            if stop is not None:
                return _step_stopped(
                    step_index, action_type, frame, stop, target=target
                ), stop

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

            return _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                target=target,
                point=point,
                action_input=action_input,
                location=location,
            ), None

        if action_type == "type_text":
            text = str(action.get("text", action.get("value", "")))
            result = self.backend.type_text(text)

            return _step_from_result(
                step_index,
                action_type,
                frame,
                result,
                action_input={"text": _text_preview(text), "length": len(text)},
            ), None

        if action_type == "key":
            keys = action.get("keys", action.get("key"))

            if keys is None:
                return _step_error(
                    step_index, action_type, frame, "key requires keys"
                ), None

            repeat = _bounded_int(
                action.get("repeat", action.get("count", 1)), minimum=1, maximum=20
            )
            result = None

            for repeat_index in range(repeat):
                if repeat_index:
                    stop = stop_check()

                    if stop is not None:
                        return _step_stopped(
                            step_index, action_type, frame, stop
                        ), stop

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

        if action_type == "inspect":
            target_value = (
                action.get("target")
                or action.get("description")
                or action.get("point")
            )

            if target_value is None:
                return _step_error(
                    step_index, action_type, frame, "inspect requires a target or point"
                ), None

            located: Optional[LocatedPoint] = None
            target_desc: Optional[str] = None

            if isinstance(target_value, str) and target_value.strip():
                target_desc = target_value.strip()
                locator = self.locator or LalcLocator()
                self.locator = locator
                located = locator.locate(
                    frame, target_desc, refine=False, max_guesses=1
                )
                stop = stop_check()

                if stop is not None:
                    return _step_stopped(
                        step_index, action_type, frame, stop, target=target_desc
                    ), stop

                center_xy = (located.x, located.y)
            else:
                raw_point = _point_from(target_value)
                center_xy = (float(raw_point.x), float(raw_point.y))

            raw_image = _decode_frame(frame)
            crop_side = _bounded_int(
                action.get("size", _INSPECT_CROP_SIDE), minimum=160, maximum=960
            )
            crop_box = _refinement_crop_box(
                center_xy, raw_image.width, raw_image.height, crop_side
            )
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

            return GoalStepResult(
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
            ), None

        if action_type == "focus_window":
            window_query = str(
                action.get("window") or action.get("target") or action.get("title") or ""
            ).strip()

            if not window_query:
                return _step_error(
                    step_index, action_type, frame, "focus_window requires a window title or handle"
                ), None

            activate_fn = getattr(self.backend, "activate", None)

            if not callable(activate_fn):
                return _step_error(
                    step_index, action_type, frame, "backend does not support focus_window"
                ), None

            resolved_id, resolved_label = _resolve_window_target(self.backend, window_query)
            stop = stop_check()

            if stop is not None:
                return _step_stopped(
                    step_index, action_type, frame, stop, target=resolved_label
                ), stop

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

        if action_type == "wait":
            duration_ms = action.get("duration_ms")

            if duration_ms is None:
                duration_ms = action.get("ms")

            if duration_ms is None:
                duration_ms = float(action.get("seconds", 0.0)) * 1000.0

            until_changed = bool(
                action.get("until_changed") or action.get("settle")
            )

            if (
                self._last_step_settled
                and not until_changed
                and action.get("fixed") is not True
            ):
                return GoalStepResult(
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
                    message="skipped redundant wait; screen is already settled — do NOT wait again, take the next action now",
                    action_input={"duration_ms": duration_ms, "skipped": True},
                ), None

            if until_changed:
                self._last_step_settled = True
                changed, waited_ms = self._wait_until_changed(
                    frame, max(0.0, float(duration_ms))
                )
                message = (
                    f"waited {waited_ms:.0f}ms; screen changed"
                    if changed
                    else f"waited {waited_ms:.0f}ms; screen unchanged"
                )

                return GoalStepResult(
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
                ), None
            duration_s = max(0.0, float(duration_ms)) / 1000.0

            auto_settle = (
                duration_s * 1000.0 >= _SETTLE_WAIT_MIN_MS
                and action.get("fixed") is not True
            )

            if auto_settle:
                self._last_step_settled = True
                changed, waited_ms = self._wait_until_settled(
                    frame, max(0.0, float(duration_ms))
                )
                message = (
                    f"waited {waited_ms:.0f}ms; screen changed and settled"
                    if changed
                    else f"waited {waited_ms:.0f}ms; screen unchanged"
                )

                return GoalStepResult(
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
                ), None

            self._sleep(duration_s)

            return GoalStepResult(
                step=step_index,
                action=action_type,
                status="ok",
                result={"action": "wait", "ok": True, "duration_ms": duration_ms},
                frame_id=frame.frame_id,
                action_input={"duration_ms": duration_ms},
            ), None

        if action_type == "done":
            summary = str(
                action.get("summary")
                or action.get("message")
                or request.goal
            )
            verified, v_in, v_out = self._verify_goal_done(frame, request)

            if not verified:
                finish_stream = getattr(self.planner, "finish_stream", None)

                if callable(finish_stream):
                    try:
                        finish_stream()
                    except Exception:
                        pass

                criteria_note = (
                    f" (criteria: {request.success_criteria})"
                    if request.success_criteria
                    else ""
                )
                return GoalStepResult(
                    step=step_index,
                    action=action_type,
                    status="rejected",
                    message=(
                        "Premature done rejected: the full goal is not yet visibly "
                        f"complete on screen. Continue working toward: {request.goal}{criteria_note}"
                    ),
                    frame_id=frame.frame_id,
                    location=(
                        {"input_tokens": v_in, "output_tokens": v_out}
                        if (v_in or v_out)
                        else None
                    ),
                ), None

            return GoalStepResult(
                step=step_index,
                action=action_type,
                status="done",
                message=summary,
                frame_id=frame.frame_id,
                location=(
                    {"input_tokens": v_in, "output_tokens": v_out}
                    if (v_in or v_out)
                    else None
                ),
            ), ("completed", summary)

        if action_type == "ask_user":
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

        return _step_error(
            step_index,
            action_type,
            frame,
            f"unknown action type {action_type!r}; emit a valid action like "
            '{"type":"click","target":"..."}, {"type":"key","keys":"..."}, or {"actions":[...]}',
        ), None

    def _verify_goal_done(
        self, frame: ScreenFrame, request: GoalRequest
    ) -> tuple[bool, int, int]:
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

        lalc = getattr(self.locator, "_lalc", None)
        client = getattr(lalc, "client", None)

        if client is None:
            return True, 0, 0

        from cecli.helpers import decisions
        from cecli.helpers.computer_use.lalc import _extract_usage, _image_state

        raw_image = _decode_frame(frame)
        image, _, _ = _fit_decision_image(raw_image, lalc)
        criteria = request.success_criteria or "(infer from goal)"
        state = _image_state(
            image,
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
            prob = float(getattr(answer, "probability", 0.0) or 0.0)
            inp, out = _extract_usage(getattr(response, "usage", None))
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
                locator.alocate(frame, start_desc),
                locator.alocate(frame, end_desc),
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
                    return _step_stopped(
                        step_index, "scroll", prev_frame, stop, target=until_desc
                    ), stop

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
            _append_step_message(
                step_result, f"target visible after {scrolls_done} scroll(s)"
            )
        elif boundary_reached:
            _append_step_message(
                step_result,
                f"reached scroll boundary (screen unchanged after {scrolls_done} scroll(s))",
            )
        else:
            _append_step_message(
                step_result, f"target not visible after {scrolls_done} scroll(s)"
            )

        return step_result, None

    def _check_visible(
        self, frame: ScreenFrame, description: str, direction: str = "down"
    ) -> tuple[bool, int, int]:
        status, inp, out = self._assess_scroll_target(
            frame, description, direction=direction
        )
        return status in ("visible", "partially_visible"), inp, out

    def _assess_scroll_target(
        self, frame: ScreenFrame, description: str, direction: str = "down"
    ) -> tuple[str, int, int]:
        if self._visibility_fn is not None:
            raw = self._visibility_fn(frame, description)

            if isinstance(raw, tuple) and len(raw) == 3:
                return ("visible" if raw[0] else "not_visible"), int(raw[1]), int(raw[2])

            return ("visible" if raw else "not_visible"), 0, 0

        lalc = getattr(self.locator, "_lalc", None)
        client = getattr(lalc, "client", None)

        if client is None:
            return "not_visible", 0, 0

        from cecli.helpers import decisions
        from cecli.helpers.computer_use.lalc import _extract_usage, _image_state

        raw_image = _decode_frame(frame)
        image, _, _ = _fit_decision_image(raw_image, lalc)
        state = _image_state(
            image,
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
            visible_prob = float(getattr(response.get("visible"), "probability", 0.0) or 0.0)
            partial_prob = float(
                getattr(response.get("partially_visible"), "probability", 0.0) or 0.0
            )
            more_prob = float(
                getattr(response.get("more_scroll_needed"), "probability", 0.0) or 0.0
            )
            inp, out = _extract_usage(getattr(response, "usage", None))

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
        lalc = getattr(self.locator, "_lalc", None)
        client = getattr(lalc, "client", None)

        if client is None or not frame_png:
            return False

        import io

        from PIL import Image

        from cecli.helpers import decisions
        from cecli.helpers.computer_use.lalc import _image_state

        try:
            image = Image.open(io.BytesIO(frame_png)).convert("RGB")

            if max(image.width, image.height) > 960:
                scale = 960 / max(image.width, image.height)
                image = image.resize(
                    (
                        max(1, int(round(image.width * scale))),
                        max(1, int(round(image.height * scale))),
                    ),
                    Image.Resampling.LANCZOS,
                )

            prompt = f"Proposed queued action: {action}"
            state = _image_state(image, prompt, "stale_check.png")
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


def _normalize_located(value: Any) -> LocatedPoint:
    if isinstance(value, LocatedPoint):
        return value

    if isinstance(value, Point):
        return LocatedPoint(float(value.x), float(value.y), raw=value)

    metadata = _located_metadata(value)

    if isinstance(value, Mapping):
        return LocatedPoint(
            float(value.get("x", 0.0)),
            float(value.get("y", 0.0)),
            raw=value,
            **metadata,
        )

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return LocatedPoint(float(value[0]), float(value[1]), raw=value)

    if hasattr(value, "x") and hasattr(value, "y"):
        return LocatedPoint(
            float(value.x),
            float(value.y),
            raw=value,
            **metadata,
        )

    raise TypeError(f"unsupported locate result: {value!r}")


def _located_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        getter = value.get
    else:

        def getter(key: str, default: Any = None) -> Any:
            return getattr(value, key, default)

    step1 = getter("step1_xy")
    step1_xy = None

    if isinstance(step1, (tuple, list)) and len(step1) >= 2:
        step1_xy = (float(step1[0]), float(step1[1]))

    guesses = getter("guesses_executed")
    gate_triggered = getter("gate_triggered")
    gate_reasons = getter("gate_reasons") or ()
    input_tokens = getter("input_tokens", 0) or 0
    output_tokens = getter("output_tokens", 0) or 0
    mode_family = getter("mode_family")

    return {
        "confidence": _optional_float(getter("confidence")),
        "step1_xy": step1_xy,
        "guesses_executed": int(guesses) if guesses is not None else None,
        "gate_triggered": bool(gate_triggered) if gate_triggered is not None else None,
        "gate_reasons": tuple(str(reason) for reason in gate_reasons),
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "mode_family": str(mode_family) if mode_family is not None else None,
    }


def _optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None

    return float(value)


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


def _needs_fresh_subframe(sub_type: str, sub_action: Mapping[str, Any]) -> bool:
    if sub_type in {"type_text", "click"}:
        return True

    if sub_type not in {"click", "move", "drag", "scroll"}:
        return False

    if sub_action.get("target") or sub_action.get("description"):
        return True

    if sub_type == "drag":
        for key in ("start", "from", "end", "to"):
            value = sub_action.get(key)

            if isinstance(value, str) and value.strip():
                return True

    if sub_type == "scroll":
        point = sub_action.get("point")

        if isinstance(point, str) and point.strip():
            return True

    return False


def _batch_change_exempt(
    prev_sub_type: Optional[str], prev_sub_action: Optional[Mapping[str, Any]]
) -> bool:
    if prev_sub_type in {None, "wait", "click"}:
        return True

    if prev_sub_type == "key":
        return _is_launch_or_nav_key(prev_sub_action or {})

    return False


def _is_launch_or_nav_key(action: Mapping[str, Any]) -> bool:
    keys = action.get("keys", action.get("key"))

    if keys is None:
        return False

    if isinstance(keys, (list, tuple)):
        tokens = [str(token).strip().strip("{}").lower() for token in keys]
    else:
        raw = str(keys).strip().lower()
        tokens = [token.strip("{}") for token in raw.replace("+", " ").split()]

    joined = " ".join(tokens)

    if "~" in joined or "win" in joined or "super" in joined or "meta" in joined:
        return True

    nav_tokens = {
        "enter",
        "return",
        "tab",
        "escape",
        "esc",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pageup",
        "pagedown",
        "pgup",
        "pgdn",
    }

    if any(token in nav_tokens or token.strip("{}") in nav_tokens for token in tokens):
        return True

    for token in tokens:
        if token in {"^t", "^n", "^l", "^w", "^r", "^tab"}:
            return True

    return False


def _decode_frame(frame: ScreenFrame) -> Image.Image:
    image = Image.open(io.BytesIO(frame.png))
    image.load()

    return image


def _draw_cursor_on_image(
    image: Image.Image, cursor_xy: tuple[float, float]
) -> Image.Image:
    """Return a copy of ``image`` with a non-occluding cursor crosshair at ``cursor_xy``."""

    from PIL import ImageDraw

    annotated = image.convert("RGB").copy()
    cx = max(0, min(annotated.width - 1, int(round(cursor_xy[0]))))
    cy = max(0, min(annotated.height - 1, int(round(cursor_xy[1]))))
    draw = ImageDraw.Draw(annotated)
    radius = 10
    arm = 16
    gap = 4

    draw.ellipse(
        (cx - radius - 1, cy - radius - 1, cx + radius + 1, cy + radius + 1),
        outline=(0, 0, 0),
        width=3,
    )
    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        outline=(255, 0, 128),
        width=2,
    )

    for segment in (
        (cx - arm, cy, cx - gap, cy),
        (cx + gap, cy, cx + arm, cy),
        (cx, cy - arm, cx, cy - gap),
        (cx, cy + gap, cx, cy + arm),
    ):
        draw.line(segment, fill=(0, 0, 0), width=3)
        draw.line(segment, fill=(255, 0, 128), width=1)

    return annotated


def _fit_decision_image(image: Image.Image, lalc: Any) -> tuple[Image.Image, float, float]:
    config = getattr(lalc, "config", None)
    margin = int(getattr(config, "canvas_margin_px", 0))
    max_content = max(1, _MAX_DECISION_IMAGE_SIDE - 2 * margin)

    if image.width <= max_content and image.height <= max_content:
        return image, 1.0, 1.0

    scale = max_content / max(image.width, image.height)
    new_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    resized = image.resize(new_size, Image.Resampling.LANCZOS)

    return resized, image.width / new_size[0], image.height / new_size[1]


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


def _combine_refined_located(
    coarse: LocatedPoint,
    refined: LocatedPoint,
    crop_box: tuple[int, int, int, int],
) -> LocatedPoint:
    left, top, _right, _bottom = crop_box
    guesses = None

    if coarse.guesses_executed is not None or refined.guesses_executed is not None:
        guesses = (coarse.guesses_executed or 0) + (refined.guesses_executed or 0)

    gate_triggered = None

    if coarse.gate_triggered is not None or refined.gate_triggered is not None:
        gate_triggered = bool(coarse.gate_triggered or refined.gate_triggered)

    return LocatedPoint(
        x=left + refined.x,
        y=top + refined.y,
        confidence=refined.confidence if refined.confidence is not None else coarse.confidence,
        raw={"coarse": coarse.raw, "refined": refined.raw, "crop_box": list(crop_box)},
        step1_xy=(coarse.x, coarse.y),
        guesses_executed=guesses,
        gate_triggered=gate_triggered,
        gate_reasons=tuple(coarse.gate_reasons) + tuple(refined.gate_reasons),
        input_tokens=coarse.input_tokens + refined.input_tokens,
        output_tokens=coarse.output_tokens + refined.output_tokens,
        mode_family=refined.mode_family or coarse.mode_family,
    )


def _combine_native_refined_located(
    coarse: LocatedPoint,
    refined: LocatedPoint,
    frame: ScreenFrame,
    crop_frame: ScreenFrame,
) -> LocatedPoint:
    frame_scale = frame.scale if frame.scale else 1.0
    crop_scale = crop_frame.scale if crop_frame.scale else 1.0
    phys_x = crop_frame.origin_x + refined.x / crop_scale
    phys_y = crop_frame.origin_y + refined.y / crop_scale
    frame_x = (phys_x - frame.origin_x) * frame_scale
    frame_y = (phys_y - frame.origin_y) * frame_scale
    guesses = None

    if coarse.guesses_executed is not None or refined.guesses_executed is not None:
        guesses = (coarse.guesses_executed or 0) + (refined.guesses_executed or 0)

    gate_triggered = None

    if coarse.gate_triggered is not None or refined.gate_triggered is not None:
        gate_triggered = bool(coarse.gate_triggered or refined.gate_triggered)

    crop_box = [
        crop_frame.origin_x,
        crop_frame.origin_y,
        crop_frame.origin_x + int(round(crop_frame.width / crop_scale)),
        crop_frame.origin_y + int(round(crop_frame.height / crop_scale)),
    ]

    return LocatedPoint(
        x=frame_x,
        y=frame_y,
        confidence=refined.confidence if refined.confidence is not None else coarse.confidence,
        raw={"coarse": coarse.raw, "refined": refined.raw, "crop_box": crop_box, "native": True},
        step1_xy=(coarse.x, coarse.y),
        guesses_executed=guesses,
        gate_triggered=gate_triggered,
        gate_reasons=tuple(coarse.gate_reasons) + tuple(refined.gate_reasons),
        input_tokens=coarse.input_tokens + refined.input_tokens,
        output_tokens=coarse.output_tokens + refined.output_tokens,
        mode_family=refined.mode_family or coarse.mode_family,
    )


def _shift_located(
    located: LocatedPoint,
    crop_box: tuple[int, int, int, int],
) -> LocatedPoint:
    left, top, _right, _bottom = crop_box
    step1_xy = (
        (left + located.step1_xy[0], top + located.step1_xy[1])
        if located.step1_xy is not None
        else None
    )

    return LocatedPoint(
        x=left + located.x,
        y=top + located.y,
        confidence=located.confidence,
        raw={"located": located.raw, "crop_box": list(crop_box)},
        step1_xy=step1_xy,
        guesses_executed=located.guesses_executed,
        gate_triggered=located.gate_triggered,
        gate_reasons=located.gate_reasons,
        input_tokens=located.input_tokens,
        output_tokens=located.output_tokens,
        mode_family=located.mode_family,
    )


def _point_to_frame_xy(frame: ScreenFrame, point: Point) -> tuple[float, float]:
    scale = frame.scale if frame.scale else 1.0

    return (
        float(point.x - frame.origin_x) * scale,
        float(point.y - frame.origin_y) * scale,
    )


def _rescale_located(value: Any, scale_x: float, scale_y: float) -> Any:
    if scale_x == 1.0 and scale_y == 1.0:
        return value

    if isinstance(value, Mapping):
        scaled = dict(value)
        scaled["x"] = float(value.get("x", 0.0)) * scale_x
        scaled["y"] = float(value.get("y", 0.0)) * scale_y
        step1 = value.get("step1_xy")

        if isinstance(step1, (tuple, list)) and len(step1) >= 2:
            scaled["step1_xy"] = (
                float(step1[0]) * scale_x,
                float(step1[1]) * scale_y,
            )

        return scaled

    if hasattr(value, "x") and hasattr(value, "y"):
        metadata = _located_metadata(value)
        step1_xy = metadata["step1_xy"]

        if step1_xy is not None:
            metadata["step1_xy"] = (step1_xy[0] * scale_x, step1_xy[1] * scale_y)

        return LocatedPoint(
            float(value.x) * scale_x,
            float(value.y) * scale_y,
            raw=value,
            **metadata,
        )

    return value


def _run_awaitable(value: Any) -> Any:
    if not inspect.isawaitable(value):
        return value

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)

    result: dict[str, Any] = {}
    error: dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(value)
        except Exception as exc:  # pragma: no cover - defensive thread path
            error["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()

    if error:
        raise error["error"]

    return result.get("value")


def _action_type(action: Mapping[str, Any]) -> Optional[str]:
    value = action.get("type", action.get("action"))

    if value is None:
        return None

    action_type = str(value).strip().lower()

    return {
        "click_target": "click",
        "click_point": "click",
        "hover": "move",
    }.get(action_type, action_type)


def _is_cancelled(cancel_event: Optional[Any]) -> bool:
    if cancel_event is None:
        return False

    if hasattr(cancel_event, "is_set"):
        return bool(cancel_event.is_set())

    return bool(cancel_event)


def _point_from(value: Any) -> Point:
    if isinstance(value, Point):
        return value

    if isinstance(value, Mapping):
        if "x" not in value or "y" not in value:
            raise ValueError(f"point mapping requires x and y: {value!r}")

        return Point(int(round(float(value["x"]))), int(round(float(value["y"]))))

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return Point(int(round(float(value[0]))), int(round(float(value[1]))))

    raise ValueError(f"unsupported point value: {value!r}")


def _frame_point(frame: ScreenFrame, x: float, y: float) -> Point:
    scale = frame.scale if frame.scale else 1.0

    return Point(
        int(round(frame.origin_x + x / scale)),
        int(round(frame.origin_y + y / scale)),
    )


def _step_from_result(
    step_index: int,
    action_type: str,
    frame: ScreenFrame,
    result: Any,
    *,
    target: Optional[str] = None,
    point: Optional[Point] = None,
    confidence: Optional[float] = None,
    action_input: Optional[dict[str, Any]] = None,
    location: Optional[dict[str, Any]] = None,
) -> GoalStepResult:
    ok = _action_ok(result)
    message = None

    if isinstance(result, BackendResult):
        message = result.message
        result_dict: Optional[dict[str, Any]] = result.to_dict()
    elif isinstance(result, Mapping):
        message = result.get("message")
        result_dict = dict(result)
    elif result is None:
        result_dict = None
    elif hasattr(result, "to_dict"):
        message = getattr(result, "message", None)
        result_dict = result.to_dict()
    else:
        result_dict = {"value": str(result)}

    if not ok and not message:
        message = "action was not confirmed"

    return GoalStepResult(
        step=step_index,
        action=action_type,
        status="ok" if ok else "error",
        target=target,
        resolved_point=point,
        confidence=confidence,
        result=result_dict,
        frame_id=frame.frame_id,
        message=message,
        action_input=action_input,
        location=location,
    )


def _should_skip_prefetch(action_type: str, action: Mapping[str, Any]) -> bool:
    """Return True when the outcome of ``action`` is too indeterminate to prefetch."""

    if action_type in ("done", "ask_user", "plan", "wait", "inspect", "focus_window"):
        return True

    if action_type == "scroll" and bool(action.get("until")):
        return True

    if action_type == "batch":
        sub_actions = action.get("actions")

        if isinstance(sub_actions, list):
            for sub in sub_actions:
                if (
                    isinstance(sub, Mapping)
                    and str(sub.get("type", "")).strip().lower() == "scroll"
                    and bool(sub.get("until"))
                ):
                    return True

    return False


def _action_ok(result: Any) -> bool:
    if result is None:
        return True

    if isinstance(result, BackendResult):
        return result.delivered and not result.uncertain

    if isinstance(result, Mapping):
        if "ok" in result:
            return bool(result["ok"])

        if "delivered" in result:
            return bool(result.get("delivered")) and not bool(result.get("uncertain"))

        return True

    if hasattr(result, "delivered"):
        return bool(getattr(result, "delivered")) and not bool(
            getattr(result, "uncertain", False)
        )

    ok = getattr(result, "ok", None)

    return True if ok is None else bool(ok)


def _step_error(
    step_index: int, action_type: str, frame: ScreenFrame, message: str
) -> GoalStepResult:
    return GoalStepResult(
        step=step_index,
        action=action_type,
        status="error",
        frame_id=frame.frame_id,
        message=message,
    )


def _compact_action(step_result: GoalStepResult) -> dict[str, Any]:
    target = step_result.target
    point = (
        step_result.resolved_point.to_dict()
        if step_result.resolved_point is not None
        else None
    )

    message = step_result.message
    location = step_result.location

    if isinstance(location, Mapping) and location.get("gate_triggered"):
        reasons = location.get("gate_reasons")
        detail = (
            ", ".join(str(r) for r in reasons)
            if isinstance(reasons, list) and reasons
            else "high disagreement"
        )
        warning = f"low-confidence click ({detail})"
        message = f"{message}; {warning}" if message else warning

    return {
        "step": step_result.step,
        "action": step_result.action,
        "target": target,
        "point": point,
        "input": step_result.action_input,
        "status": step_result.status,
        "message": message,
    }


def _scratch_entry(step_result: GoalStepResult) -> str:
    detail = step_result.target

    if detail is None and step_result.resolved_point is not None:
        detail = f"({step_result.resolved_point.x},{step_result.resolved_point.y})"

    entry = f"{step_result.step} {step_result.action}"

    if detail:
        entry = f"{entry} {detail}"

    input_summary = _action_input_summary(step_result.action_input)

    if input_summary:
        entry = f"{entry} {input_summary}"

    entry = f"{entry} -> {step_result.status}"

    if step_result.message:
        entry = f"{entry}: {step_result.message}"

    return entry[:_SCRATCH_TEXT_LIMIT]


def _append_clipboard_feedback(
    step_result: GoalStepResult,
    keys: Any,
    backend: Any,
    sleep: Callable[[float], None],
    *,
    previous_clipboard: Optional[str] = None,
) -> Optional[str]:
    if not _is_clipboard_shortcut(keys):
        return previous_clipboard

    reader = getattr(backend, "clipboard_text", None)

    if not callable(reader):
        return previous_clipboard

    sleep(0.08)

    try:
        text = reader()
    except Exception:
        _append_step_message(step_result, "clipboard: unavailable")
        return previous_clipboard

    if text is None:
        _append_step_message(step_result, "clipboard: unavailable")
        return previous_clipboard

    if not text:
        _append_step_message(step_result, "clipboard: EMPTY (nothing copied)")
        return ""

    preview = _text_preview(text.strip(), limit=60)

    if previous_clipboard is not None and text == previous_clipboard:
        _append_step_message(
            step_result, f"clipboard: UNCHANGED (still {len(text)} chars: {preview})"
        )
        return text

    _append_step_message(
        step_result, f"clipboard: {len(text)} chars ({preview})"
    )

    return text


def _append_step_message(step_result: GoalStepResult, note: str) -> None:
    if step_result.message:
        step_result.message = f"{step_result.message}; {note}"
    else:
        step_result.message = note


def _is_clipboard_shortcut(keys: Any) -> bool:
    if isinstance(keys, (list, tuple)):
        return False

    return str(keys or "").strip().lower() in _COPY_SHORTCUTS


def _action_input_summary(action_input: Optional[dict[str, Any]]) -> str:
    if not action_input:
        return ""

    if "actions" in action_input and isinstance(action_input["actions"], list):
        parts = []

        for item in action_input["actions"]:
            if isinstance(item, Mapping):
                sub_summary = _action_input_summary(item.get("input"))
                name = str(item.get("action", "?"))
                parts.append(f"{name}({sub_summary})" if sub_summary else name)
            else:
                parts.append(str(item))

        return "actions=[" + ", ".join(parts) + "]"

    if "keys" in action_input:
        repeat = int(action_input.get("repeat", 1) or 1)

        return f"keys={action_input['keys']!r} repeat={repeat}"

    if "text" in action_input:
        return f"text={action_input['text']!r} length={action_input.get('length', 0)}"

    if "direction" in action_input:
        summary = f"direction={action_input['direction']} amount={action_input.get('amount')}"

        if "target" in action_input:
            summary = f"{summary} target={action_input['target']!r}"

        elif "point" in action_input:
            summary = f"{summary} point={action_input['point']}"

        return summary

    if "start" in action_input and "end" in action_input:
        return (
            f"start={action_input.get('start_target') or action_input['start']} "
            f"end={action_input.get('end_target') or action_input['end']} "
            f"duration_ms={action_input.get('duration_ms')}"
        )

    if "duration_ms" in action_input:
        return f"duration_ms={action_input['duration_ms']}"

    return _compact_json_text(action_input)


def _sanitize_action(action: Mapping[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    action_type = _action_type(action)

    for key, value in action.items():
        if action_type == "type_text" and key in ("text", "value") and isinstance(value, str):
            sanitized[key] = _text_preview(value)
            sanitized["length"] = len(value)
        elif action_type == "key" and key in ("keys", "key"):
            sanitized[key] = _key_preview(value)
        elif isinstance(value, str) and len(value) > 200:
            sanitized[key] = value[:197] + "..."
        else:
            sanitized[key] = value

    if action_type is not None:
        sanitized["type"] = action_type

    return sanitized


def _action_signature(action: Mapping[str, Any]) -> str:
    ignored = {"reason", "rationale", "why", "thought", "explanation"}
    comparable = {
        key: value for key, value in action.items() if str(key).lower() not in ignored
    }

    try:
        return json.dumps(comparable, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        return repr(sorted(comparable.items(), key=lambda item: str(item[0])))


def _action_input_for_scratch(action_type: str, action: Mapping[str, Any]) -> dict[str, Any]:
    if action_type == "type_text":
        text = str(action.get("text", action.get("value", "")))

        return {"text": _text_preview(text), "length": len(text)}

    if action_type == "key":
        keys = action.get("keys", action.get("key"))
        repeat = _bounded_int(action.get("repeat", action.get("count", 1)), minimum=1, maximum=20)

        return {"keys": _key_preview(keys), "repeat": repeat}

    if action_type == "scroll":
        return {"direction": action.get("direction"), "amount": action.get("amount", 3)}

    if action_type == "drag":
        start = action.get("start", action.get("from"))
        end = action.get("end", action.get("to"))

        return {"start": start, "end": end, "duration_ms": action.get("duration_ms", 250)}

    if action_type == "click":
        return {
            "target": action.get("target") or action.get("description"),
            "button": action.get("button", "left"),
            "count": action.get("count", 1),
        }

    return _sanitize_action(action)


def _step_stopped(
    step_index: int,
    action_type: str,
    frame: ScreenFrame,
    stop: tuple[str, str],
    target: Optional[str] = None,
) -> GoalStepResult:
    status, summary = stop

    return GoalStepResult(
        step=step_index,
        action=action_type,
        status=status,
        target=target,
        frame_id=frame.frame_id,
        message=summary,
    )


def _location_metadata(located: Optional[LocatedPoint]) -> Optional[dict[str, Any]]:
    if located is None:
        return None

    metadata: dict[str, Any] = {}

    if located.confidence is not None:
        metadata["confidence"] = located.confidence

    if located.step1_xy is not None:
        metadata["step1_xy"] = list(located.step1_xy)

    if located.guesses_executed is not None:
        metadata["guesses_executed"] = located.guesses_executed

    if located.gate_triggered is not None:
        metadata["gate_triggered"] = located.gate_triggered

    if located.gate_reasons:
        metadata["gate_reasons"] = list(located.gate_reasons)

    if located.input_tokens:
        metadata["input_tokens"] = located.input_tokens

    if located.output_tokens:
        metadata["output_tokens"] = located.output_tokens

    if located.mode_family:
        metadata["mode_family"] = located.mode_family

    return metadata


def _merge_location_metadata(
    *items: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    metadata_items = [item for item in items if item]

    if not metadata_items:
        return None

    if len(metadata_items) == 1:
        return metadata_items[0]

    merged = dict(metadata_items[0])
    merged["locator_calls"] = len(metadata_items)

    for key in ("input_tokens", "output_tokens", "guesses_executed"):
        merged[key] = sum(int(item.get(key, 0) or 0) for item in metadata_items)

    return merged


def _text_preview(text: str, limit: int = 80) -> str:
    collapsed = text.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")

    if len(collapsed) > limit:
        return collapsed[: limit - 3] + "..."

    return collapsed


def _key_preview(keys: Any) -> str:
    if isinstance(keys, (list, tuple)):
        rendered = "+".join(str(key) for key in keys)
    else:
        rendered = str(keys)

    return _text_preview(rendered, limit=60)


def _bounded_int(value: Any, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = minimum

    return min(max(parsed, minimum), maximum)


def _compact_json_text(value: Any, limit: int = 120) -> str:
    try:
        rendered = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        rendered = repr(value)

    return _text_preview(rendered, limit=limit)


def _extract_planner_usage(planner: Any) -> tuple[int, int]:
    usage = getattr(planner, "last_usage", None)

    if not isinstance(usage, Mapping):
        return 0, 0

    inp = int(usage.get("input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)

    return inp, out


def _detect_action_cycle(recent_actions: list[str], repeat_limit: int) -> Optional[int]:
    if repeat_limit < 2:
        return None

    total = len(recent_actions)

    for period in range(2, 5):
        needed = period * repeat_limit

        if total < needed:
            continue

        tail = recent_actions[-needed:]
        pattern = tail[:period]

        if len(set(pattern)) < 2:
            continue

        if all(tail[idx : idx + period] == pattern for idx in range(period, needed, period)):
            return period

    return None


def _aggregate_usage(
    steps: list[GoalStepResult],
    elapsed_s: float,
    *,
    planner_input_tokens: int = 0,
    planner_output_tokens: int = 0,
    planner_calls: int = 0,
) -> dict[str, int]:
    input_tokens = 0
    output_tokens = 0
    locator_calls = 0
    guesses_executed = 0

    for step in steps:
        location = step.location or {}

        if location:
            locator_calls += int(location.get("locator_calls", 1) or 0)

        input_tokens += int(location.get("input_tokens", 0) or 0)
        output_tokens += int(location.get("output_tokens", 0) or 0)
        guesses_executed += int(location.get("guesses_executed", 0) or 0)

    total_in = input_tokens + planner_input_tokens
    total_out = output_tokens + planner_output_tokens

    return {
        "elapsed_ms": max(0, int(round(elapsed_s * 1000))),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "locator_input_tokens": input_tokens,
        "locator_output_tokens": output_tokens,
        "planner_input_tokens": planner_input_tokens,
        "planner_output_tokens": planner_output_tokens,
        "planner_calls": planner_calls,
        "locator_calls": locator_calls,
        "guesses_executed": guesses_executed,
    }


def _is_non_json_planner_error(exc: BaseException) -> bool:
    """Return True for recoverable empty/non-JSON planner output errors."""

    if not isinstance(exc, ValueError):
        return False

    text = str(exc).lower()
    return (
        "without a valid json action" in text
        or "did not contain a json object" in text
        or "not valid json" in text
        or "empty response" in text
    )


_VISIBLE_WINDOWS_LIMIT = 20


def _list_backend_windows(backend: Any) -> tuple[Optional[list[str]], Optional[str]]:
    """Return ``(visible_titles, active_title)`` from ``backend.windows()`` if available."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return None, None

    try:
        raw_windows = list_fn()
    except Exception:
        return None, None

    if not raw_windows:
        return None, None

    titles: list[str] = []
    active: Optional[str] = None

    for item in raw_windows:
        if isinstance(item, Mapping):
            title = str(item.get("title") or "").strip()
            process = str(item.get("process_name") or "").strip()
            is_fg = bool(item.get("foreground"))
        else:
            title = str(getattr(item, "title", "") or "").strip()
            process = str(getattr(item, "process_name", "") or "").strip()
            is_fg = bool(getattr(item, "foreground", False))

        label = title or process

        if not label:
            continue

        if is_fg and active is None:
            active = label

        if len(titles) < _VISIBLE_WINDOWS_LIMIT:
            titles.append(label)

    return (titles or None), active


def _resolve_window_target(backend: Any, query: str) -> tuple[str, str]:
    """Match ``query`` against ``backend.windows()`` and return ``(selector, label)``."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return query, query

    try:
        raw_windows = list_fn()
    except Exception:
        return query, query

    needle = query.lower()
    exact_match: Optional[tuple[str, str]] = None
    substring_match: Optional[tuple[str, str]] = None
    suffix_needle = needle.rsplit(" - ", 1)[-1].strip() if " - " in needle else ""
    suffix_matches: list[tuple[str, str]] = []

    for item in raw_windows or ():
        if isinstance(item, Mapping):
            handle = str(item.get("handle") or "").strip()
            title = str(item.get("title") or "").strip()
            process = str(item.get("process_name") or "").strip()
        else:
            handle = str(getattr(item, "handle", "") or "").strip()
            title = str(getattr(item, "title", "") or "").strip()
            process = str(getattr(item, "process_name", "") or "").strip()

        selector = handle or title or process
        label = title or process or handle

        if not selector:
            continue

        if query in (handle, title, process) or (
            title and title.lower() == needle
        ) or (process and process.lower() == needle):
            exact_match = (selector, label)
            break

        if substring_match is None and (
            needle in title.lower() or needle in process.lower()
        ):
            substring_match = (selector, label)

        if suffix_needle and (
            suffix_needle in title.lower() or suffix_needle in process.lower()
        ):
            suffix_matches.append((selector, label))

    if exact_match is not None:
        return exact_match

    if substring_match is not None:
        return substring_match

    if len(suffix_matches) == 1:
        return suffix_matches[0]

    return query, query
