"""Background manager for asynchronous computer-use goal loops."""

from __future__ import annotations

import atexit
import collections
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from cecli.helpers.computer_use.config import ComputerUseSettings
from cecli.helpers.computer_use.types import GoalRequest

ACTIVE_STATUSES = frozenset({"queued", "running", "cancelling"})
_LIVE_MANAGERS: weakref.WeakSet[ComputerGoalManager] = weakref.WeakSet()
_ATEXIT_REGISTERED = False


class GoalAlreadyRunning(RuntimeError):
    """Raised when a goal is dispatched while another loop is active."""


@dataclass
class ManagedGoal:
    """Mutable state for one dispatched goal loop."""

    goal_id: str
    request: GoalRequest
    cancel_event: threading.Event = field(default_factory=threading.Event)
    status: str = "queued"
    phase: str = "queued"
    step: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    last_action: Optional[dict[str, Any]] = None
    summary: Optional[str] = None
    error: Optional[str] = None
    final_frame_path: Optional[str] = None
    usage: dict[str, int] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    debug: bool = False
    steering: collections.deque[str] = field(default_factory=collections.deque)

    def snapshot(self) -> dict[str, Any]:
        """Return a compact JSON-serializable status snapshot."""

        return {
            "goal_id": self.goal_id,
            "status": self.status,
            "phase": self.phase,
            "goal": self.request.goal,
            "success_criteria": self.request.success_criteria,
            "app": self.request.app,
            "step": self.step,
            "max_steps": self.request.max_steps,
            "step_count": len(self.steps),
            "steps": list(self.steps) if self.debug else list(self.steps[-3:]),
            "last_action": self.last_action,
            "summary": self.summary,
            "error": self.error,
            "steering": list(self.steering),
            "usage": dict(self.usage),
            "final_frame_path": self.final_frame_path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ComputerGoalManager:
    """Single-worker background dispatcher for one coder's goal loops."""

    def __init__(
        self,
        coder: Any = None,
        settings: Optional[ComputerUseSettings] = None,
        loop_factory: Optional[
            Callable[[ManagedGoal, Callable[[str, dict[str, Any]], None]], Any]
        ] = None,
    ) -> None:
        """Store the coder/settings and start an idle worker thread."""

        self.coder = coder
        self.settings = settings
        self._loop_factory = loop_factory
        self._condition = threading.Condition()
        self._pending: collections.deque[ManagedGoal] = collections.deque()
        self._active: Optional[ManagedGoal] = None
        self._locator: Any = None
        self._computer_planner: Any = None
        self._computer_coder: Any = None
        self._planner_key: Any = None
        self._reset_requested = False
        self._worker: Optional[threading.Thread] = None
        self._stopped = False
        _register_manager(self)

    def start_goal(
        self,
        goal: str,
        *,
        success_criteria: str = "",
        max_steps: Optional[int] = None,
        app: Optional[str] = None,
        inputs: Any = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Queue a goal loop and return immediately with its status snapshot."""

        goal = str(goal or "").strip()

        if not goal:
            raise ValueError("goal must be a non-empty string")

        if self.settings is None:
            raise ValueError("computer-use settings are not resolved")

        steps = max_steps if max_steps is not None else self.settings.max_steps
        record = ManagedGoal(
            goal_id=f"goal-{uuid.uuid4().hex[:8]}",
            request=GoalRequest(
                goal=goal,
                success_criteria=str(success_criteria or ""),
                app=app,
                inputs=inputs,
                max_steps=max(1, int(steps)),
                timeout_s=self.settings.timeout_s,
            ),
            debug=self.settings.debug,
        )

        with self._condition:
            active = self._active
            active_running = active is not None and active.status in ACTIVE_STATUSES

            if active_running and not replace:
                raise GoalAlreadyRunning(
                    f"Goal loop {active.goal_id} is already {active.status}; use "
                    "Computer with action='replace' to replace it."
                )

            if active_running and replace:
                active.cancel_event.set()
                active.status = "cancelling"
                active.phase = "cancelling"
                active.updated_at = time.time()
                self._pending.clear()

            if replace:
                self._pending.clear()
            self._pending.append(record)
            self._ensure_worker_locked()
            self._condition.notify_all()
            active_snapshot = active.snapshot() if active is not None else None

        return {
            "dispatched": record.snapshot(),
            "active": active_snapshot,
        }

    def steer(
        self,
        message: Optional[str] = None,
        *,
        goal_id: Optional[str] = None,
        command: Optional[str] = None,
    ) -> dict[str, Any]:
        """Queue a steering command for the active goal loop."""

        message = str(message or command or "").strip()

        if not message:
            raise ValueError("steering message must be a non-empty string")

        with self._condition:
            active = self._active

            if active is None or active.status not in ACTIVE_STATUSES:
                raise ValueError("No active goal loop to steer")

            if goal_id is not None and active.goal_id != str(goal_id):
                raise ValueError(f"Active goal is {active.goal_id}, not {goal_id}")

            active.steering.append(message)
            active.updated_at = time.time()
            self._condition.notify_all()
            snapshot = active.snapshot()

        return {
            "steered": True,
            "goal_id": active.goal_id,
            "message": message,
            "active": snapshot,
        }

    def status(self) -> dict[str, Any]:
        """Return the active/latest goal status plus any queued replacement."""

        with self._condition:
            return self._status_locked()

    def cancel(self, goal_id: Optional[str] = None) -> dict[str, Any]:
        """Cancel the active goal or a queued goal matching *goal_id*."""

        with self._condition:
            active = self._active

            if active is not None and (goal_id is None or active.goal_id == goal_id):
                if active.status in ACTIVE_STATUSES:
                    active.cancel_event.set()
                    active.status = "cancelling"
                    active.phase = "cancelling"
                    active.updated_at = time.time()

                self._condition.notify_all()

                return self._status_locked()

            for pending in list(self._pending):
                if goal_id is None or pending.goal_id == goal_id:
                    self._pending.remove(pending)
                    pending.status = "cancelled"
                    pending.phase = "cancelled"
                    pending.summary = "Cancelled before start"
                    pending.updated_at = time.time()
                    return self._status_locked()

            return self._status_locked()

    def close(self) -> None:
        """Cancel active work and stop the worker thread."""

        with self._condition:
            self._stopped = True

            if self._active is not None:
                self._active.cancel_event.set()

            self._condition.notify_all()
            worker = self._worker

        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)

        self._release_planner()
        self._locator = None

    def reset_session(self) -> dict[str, Any]:
        """Cancel active work and clear the persisted planner/coder session."""

        with self._condition:
            active = self._active
            active_running = active is not None and active.status in ACTIVE_STATUSES

            if active_running:
                active.cancel_event.set()
                active.status = "cancelling"
                active.phase = "cancelling"
                active.updated_at = time.time()

            self._pending.clear()

            if active_running:
                self._reset_requested = True

            self._condition.notify_all()

        if not active_running:
            self._reset_requested = False
            self._release_planner()
            self._locator = None

        return self.status()

    def _status_locked(self) -> dict[str, Any]:
        return {
            "active": self._active.snapshot() if self._active is not None else None,
            "pending": [record.snapshot() for record in self._pending],
        }

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return

        self._stopped = False
        self._worker = threading.Thread(
            target=self._worker_main,
            name="cecli-computer-goal",
            daemon=True,
        )
        self._worker.start()

    def _worker_main(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._stopped:
                    self._condition.wait()

                if self._stopped and not self._pending:
                    return

                record = self._pending.popleft()
                self._active = record
                record.status = "running"
                record.phase = "starting"
                record.updated_at = time.time()
                self._condition.notify_all()

            self._run_goal(record)

    def _run_goal(self, record: ManagedGoal) -> None:
        cleanup: Optional[Callable[[], Any]] = None

        try:
            built = self._build_loop(record, self._observer(record))

            if isinstance(built, tuple):
                loop, cleanup = built
            else:
                loop = built

            result = loop.run(record.request, cancel_event=record.cancel_event)
            self._append_transcript(
                record,
                "goal_summary",
                {
                    "status": str(result.status),
                    "summary": result.summary,
                    "step_count": len(result.steps),
                    "usage": dict(getattr(result, "usage", {}) or {}),
                },
            )
            frame_path = self._save_final_frame(record, getattr(result, "final_frame", None))

            with self._condition:
                record.status = str(result.status)
                record.phase = "finished"
                record.summary = result.summary
                record.step = max(record.step, len(result.steps))
                record.steps = [step.to_dict() for step in result.steps]
                record.final_frame_path = frame_path
                record.usage = dict(getattr(result, "usage", {}) or {})
                record.updated_at = time.time()
                self._condition.notify_all()
        except Exception as exc:
            with self._condition:
                record.status = "failed"
                record.phase = "finished"
                record.error = f"{type(exc).__name__}: {exc}"
                record.summary = record.error
                record.updated_at = time.time()
                self._condition.notify_all()
        finally:
            if cleanup is not None:
                try:
                    cleanup()
                except Exception:
                    pass

            should_reset = False

            with self._condition:
                if self._reset_requested:
                    self._reset_requested = False
                    should_reset = True

            if should_reset:
                self._release_planner()
                self._locator = None

    def _observer(self, record: ManagedGoal) -> Callable[[str, dict[str, Any]], None]:
        last_logged_critic: list[Any] = [None]

        def observe(event: str, fields: Optional[dict[str, Any]] = None, **extra: Any) -> None:
            merged = dict(fields or {})
            merged.update(extra)
            with self._condition:
                record.phase = event
                record.updated_at = time.time()

                if event == "action_selected":
                    record.last_action = merged.get("payload")
                    record.step = int(merged.get("step") or record.step)
                elif event == "step_finished":
                    step_result = merged.get("result")

                    if isinstance(step_result, Mapping):
                        record.steps.append(dict(step_result))
                        record.step = int(merged.get("step") or record.step)

                self._condition.notify_all()

            payload = dict(merged)

            if event == "action_selected" and self._computer_planner is not None:
                last_resp = getattr(self._computer_planner, "last_response", None)

                if last_resp:
                    payload["planner_response"] = last_resp

                reasoning = getattr(self._computer_planner, "last_reasoning", None)

                if reasoning:
                    payload["planner_reasoning"] = reasoning

                stats = getattr(self._computer_planner, "stream_stats", None)

                critic_feedback = getattr(self._computer_planner, "last_critic", None)

                if critic_feedback is not None and critic_feedback is not last_logged_critic[0]:
                    last_logged_critic[0] = critic_feedback

                    if hasattr(critic_feedback, "to_dict"):
                        payload["critic_feedback"] = critic_feedback.to_dict()
                    elif isinstance(critic_feedback, Mapping):
                        payload["critic_feedback"] = dict(critic_feedback)

                if isinstance(stats, Mapping):
                    payload["planner_stream_stats"] = dict(stats)

            self._append_transcript(record, event, payload)

        return observe

    def _build_loop(
        self,
        record: ManagedGoal,
        observer: Callable[[str, dict[str, Any]], None],
    ) -> Any:
        if self._loop_factory is not None:
            return self._loop_factory(record, observer)

        from cecli.helpers.app_harness.computer import create_goal_loop
        from cecli.helpers.computer_use.grounding.direct_vlm import DirectVlmLocator

        if self.settings is None:
            raise ValueError("computer-use settings are not resolved")

        if self._locator is None:
            self._locator = DirectVlmLocator(
                model=self.settings.grounding_model or self.settings.planner_model,
                decision_client=None,
                reasoning_effort=getattr(self.settings, "reasoning_effort", "none"),
            )

        planner = self._get_planner()
        app_client = _create_app_client()
        loop = create_goal_loop(
            client=app_client,
            planner=planner,
            locator=self._locator,
            owner=self.settings.owner,
            task_id=record.goal_id,
            lease_ttl_ms=self.settings.lease_ttl_ms,
            timeout_s=self.settings.timeout_s,
            post_action_delay_ms=self.settings.post_action_delay_ms,
            stuck_repeat_limit=self.settings.stuck_repeat_limit,
            debug=self.settings.debug,
            observer=observer,
            steering_fn=self._steering_reader(record),
            ask_fn=self._ask_callback(record),
            capture_max_side=getattr(self.settings, "capture_max_side", None),
            capture_quality=getattr(self.settings, "capture_quality", None),
            click_refine=getattr(self.settings, "click_refine", True),
            click_refine_window=getattr(self.settings, "click_refine_window", 10),
            single_vlm=True,
        )

        return loop, app_client.close_transport

    def _get_planner(self) -> Any:
        """Return the persistent ComputerCoder planner."""

        if self.settings is None:
            raise ValueError("computer-use settings are not resolved")

        key = self._planner_key_value()

        if self._computer_planner is not None and self._planner_key == key:
            reset = getattr(self._computer_planner, "reset", None)

            if callable(reset):
                reset()

            return self._computer_planner

        if self._computer_planner is not None:
            self._release_planner()

        from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner

        if not self._can_build_computer_coder():
            raise RuntimeError("Computer use requires a Coder-backed planner")

        try:
            coder = self._build_computer_coder()
            self._computer_coder = coder
            self._computer_planner = ComputerCoderPlanner(
                coder,
                critic_fn=self._build_critic_fn(coder),
                single_vlm=True,
                enable_background_critic=False,
                reasoning_effort=getattr(self.settings, "reasoning_effort", "none"),
                use_streaming=True,
                lookahead_after_first_action=True,
                enable_slot_b_race=bool(getattr(self.settings, "enable_slot_b_race", False)),
                screen_change_threshold=float(
                    getattr(self.settings, "screen_change_threshold", 18.0)
                ),
            )
            self._planner_key = key

            return self._computer_planner
        except Exception as exc:
            self._release_planner()
            raise RuntimeError(f"Failed to build computer-use planner: {exc}") from exc

    def _planner_key_value(self) -> Any:
        model_name = getattr(self.settings, "planner_model_name", None) or getattr(
            getattr(self.settings, "planner_model", None), "name", None
        )

        return (
            getattr(self.coder, "uuid", None),
            model_name,
            getattr(self.settings, "planner_role", None),
            getattr(self.settings, "reasoning_effort", None),
            getattr(self.settings, "thinking_tokens", None),
            getattr(self.settings, "enable_slot_b_race", False),
            getattr(self.settings, "screen_change_threshold", 18.0),
        )

    def _build_critic_fn(self, coder: Any) -> Optional[Any]:
        """Build a lightweight background critic callable backed by *coder*'s model."""

        if getattr(coder, "main_model", None) is None:
            return None

        from cecli.helpers.computer_use.planner.critic import build_critic_messages
        from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync
        from cecli.hooks.helpers import HookHelpers

        def _critic(state: Any) -> Any:
            planner = self._computer_planner
            ctx = (
                planner.critic_context(state)
                if planner is not None and hasattr(planner, "critic_context")
                else {}
            )
            messages = build_critic_messages(
                state,
                clear_countdown=ctx.get("clear_countdown"),
                window_state=ctx.get("window_state"),
                input_tokens=ctx.get("input_tokens"),
                steps_since_clear=ctx.get("steps_since_clear"),
                clear_threshold=ctx.get("clear_threshold"),
                grader_note=ctx.get("grader_note"),
                recent_actions=ctx.get("recent_actions"),
                challenges=ctx.get("challenges"),
                is_done_review=bool(ctx.get("grader_note")),
            )
            content, _response = run_awaitable_sync(
                HookHelpers.call(
                    coder,
                    messages=messages,
                    return_response=True,
                )
            )
            return str(content or "").strip()

        return _critic

    def _can_build_computer_coder(self) -> bool:
        from cecli.coders.base_coder import Coder

        return isinstance(self.coder, Coder)

    def _build_computer_coder(self) -> Any:
        import asyncio

        from cecli.coders import Coder

        if self.settings is None:
            raise ValueError("computer-use settings are not resolved")

        parent = self.coder
        new_uuid = uuid.uuid4().hex
        kwargs = dict(
            main_model=self.settings.planner_model,
            edit_format="computer",
            from_coder=parent,
            fnames=[],
            read_only_fnames=[],
            read_only_stubs_fnames=[],
            rules_fnames=[],
            map_tokens=0,
            auto_memory=False,
            auto_lint=False,
            auto_test=False,
            use_git=False,
            repo=None,
            file_watcher=None,
            mcp_manager=None,
            cur_messages=[],
            done_messages=[],
            uuid=new_uuid,
            parent_uuid=str(getattr(parent, "uuid", "")),
            registered_tools={"included": set(), "excluded": set()},
            registered_servers={"included": set(), "excluded": set()},
            init_metadata={"agent_config": {}},
        )

        async def create_coder():
            return await Coder.create(**kwargs)

        coder = asyncio.run(create_coder())
        coder.tui = None

        return coder

    def _release_planner(self) -> None:
        planner = self._computer_planner
        coder = self._computer_coder
        self._computer_planner = None
        self._computer_coder = None
        self._planner_key = None

        if planner is not None:
            coder = getattr(planner, "coder", coder)

            reset = getattr(planner, "reset", None)

            if callable(reset):
                try:
                    reset()
                except Exception:
                    pass

        if coder is None:
            return

        close = getattr(coder, "close_resources", None)

        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _steering_reader(self, record: ManagedGoal) -> Callable[[], list[str]]:
        def drain() -> list[str]:
            with self._condition:
                if not record.steering:
                    return []

                messages = list(record.steering)
                record.steering.clear()
                record.updated_at = time.time()
                return messages

        return drain

    def _ask_callback(self, record: ManagedGoal) -> Callable[[str], str]:
        def ask(question: str) -> str:
            return self._ask_primary(record, question)

        return ask

    def _ask_primary(self, record: ManagedGoal, question: str) -> str:
        """Queue a goal loop question into the primary agent's message queue."""

        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.conversation import (
            ConversationService,
            MessageTag,
            wrap_context,
        )

        coder = self.coder

        if coder is None:
            return "unavailable"

        message = wrap_context(
            "message",
            (
                f"Computer goal loop {record.goal_id} message:\n{question}\n\n"
                "[Reply with the `Computer` tool action='steer' to send guidance "
                "to the goal loop]"
            ),
            from_source=f"computer goal loop ({record.goal_id})",
        )

        try:
            return AgentService.get_instance(coder).wake_primary(coder, message)
        except Exception:
            try:
                ConversationService.get_manager(coder).queue_message(
                    message_dict={"role": "user", "content": message},
                    tag=MessageTag.CUR,
                    hash_key=(
                        "computer_ask",
                        str(getattr(coder, "uuid", "")),
                        str(time.monotonic_ns()),
                    ),
                )
                return "queued"
            except Exception:
                return "unavailable"

    def _artifact_path(self, record: ManagedGoal, filename: str) -> Path:
        relative = f"computer_use/{record.goal_id}/{filename}"

        if self.coder is not None and hasattr(self.coder, "local_agent_folder"):
            return Path(self.coder.abs_root_path(self.coder.local_agent_folder(relative)))

        return Path.cwd() / ".cecli" / "temp" / relative

    def _should_save_transcript(self) -> bool:
        if self.settings is None:
            return bool(getattr(getattr(self.coder, "args", None), "debug", False))

        return bool(
            getattr(self.settings, "save_transcript", False)
            or getattr(self.settings, "debug", False)
            or getattr(getattr(self.coder, "args", None), "debug", False)
        )

    def _append_transcript(
        self, record: ManagedGoal, event: str, fields: Mapping[str, Any]
    ) -> None:
        if not self._should_save_transcript():
            return

        import json

        try:
            path = self._artifact_path(record, "transcript.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = {"ts": time.time(), "event": event, **dict(fields)}

            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _save_final_frame(self, record: ManagedGoal, frame: Any) -> Optional[str]:
        if frame is None or not getattr(frame, "png", None):
            return None

        try:
            data = frame.png
            ext = "jpg" if data.startswith(b"\xff\xd8\xff") else "png"
            path = self._artifact_path(record, f"final.{ext}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return str(path)
        except Exception:
            return None


def get_goal_manager(
    coder: Any, settings: Optional[ComputerUseSettings] = None
) -> ComputerGoalManager:
    """Return (and lazily create) the goal manager attached to *coder*."""

    manager = getattr(coder, "_computer_goal_manager", None)

    if manager is None:
        manager = ComputerGoalManager(coder, settings)
        try:
            coder._computer_goal_manager = manager
        except Exception:
            pass

        return manager

    if settings is not None and manager.settings != settings:
        previous = manager.settings
        manager.settings = settings

        if (
            previous is None
            or previous.decisions_config != settings.decisions_config
            or previous.grounding_model != settings.grounding_model
        ):
            manager._locator = None

    return manager


def _register_manager(manager: ComputerGoalManager) -> None:
    global _ATEXIT_REGISTERED

    _LIVE_MANAGERS.add(manager)

    if not _ATEXIT_REGISTERED:
        atexit.register(_close_live_managers)
        _ATEXIT_REGISTERED = True


def _close_live_managers() -> None:
    for manager in list(_LIVE_MANAGERS):
        try:
            manager.close()
        except Exception:
            pass


def _create_app_client() -> Any:
    """Create an ``AppClient``, preferring a live Windows bridge on WSL.

    Whole-screen capture over WSLg's local X11 bridge fails with ``GetImage``
    errors, whereas a Windows-side ``ce-underscore`` bridge works cleanly via
    ``AppClient``'s built-in WSL-to-Windows relay. Explicit ``CECLI_BRIDGE_FILE``
    overrides are always respected, and an unreachable Windows bridge falls back
    to the default discovery order.
    """

    import os

    from cecli.helpers.app_harness import interop
    from cecli.helpers.app_harness.client import (
        AppClient,
        AppHarnessError,
        BridgeUnavailable,
        VersionMismatch,
        _is_windows_bridge,
        discover_bridge_file,
        load_bridge_file,
    )

    if os.environ.get("CECLI_BRIDGE_FILE") or not interop.is_wsl():
        return AppClient()

    bridge_path = discover_bridge_file(prefer_windows=True)

    if bridge_path is not None:
        client: Optional[AppClient] = None

        try:
            bridge = load_bridge_file(bridge_path)

            if _is_windows_bridge(bridge):
                client = AppClient(bridge=bridge)
                client.state()
                return client
        except (AppHarnessError, BridgeUnavailable, VersionMismatch):
            if client is not None:
                client.close_transport()

    return AppClient()
