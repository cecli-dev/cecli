"""Computer tool - dispatches and steers asynchronous computer-use goal loops."""

from __future__ import annotations

import json

from cecli.helpers.computer_use.config import (
    ComputerUseConfigError,
    parse_computer_use_config,
    resolve_computer_use_settings,
)
from cecli.helpers.computer_use.manager import (
    GoalAlreadyRunning,
    get_goal_manager,
)
from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.responses import ToolResponse

ACTIONS = ("dispatch", "status", "cancel", "replace", "steer")


class Tool(BaseTool):
    NORM_NAME = "computer"
    AGENT_CONFIG_FLAG = "computer_use"
    TRACK_INVOCATIONS = False
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "Computer",
            "description": (
                "Dispatch and steer an asynchronous whole-screen computer-use goal loop. "
                "action='dispatch' starts a natural-language goal and returns immediately; "
                "'status' inspects active and queued goals; 'cancel' stops a goal; "
                "'replace' cancels the current goal and queues a new one; 'steer' sends a "
                "mid-run command to the active goal loop."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": list(ACTIONS),
                        "description": (
                            "Operation to perform: dispatch starts a new goal, status "
                            "inspects progress, cancel stops a goal, replace swaps the "
                            "active goal for a new one, steer sends a mid-run command to "
                            "the active goal."
                        ),
                    },
                    "goal": {
                        "type": "string",
                        "description": (
                            "Concise, concrete natural-language goal or steering command (1-2 sentences). "
                            "State only the requested outcome; avoid speculative 'if X happens' "
                            "branches, low-level UI instructions, or unrequested formatting/save steps. "
                            "Required for action='dispatch', 'replace', and 'steer'."
                        ),
                    },
                    "goal_id": {
                        "type": "string",
                        "description": (
                            "Optional goal id for targeted cancellation or steering. "
                            "Used with action='cancel' or 'steer'."
                        ),
                    },
                    "success_criteria": {
                        "type": "string",
                        "description": (
                            "Short, observable completion check (no unrequested polish, "
                            "file saves, or extra verification). Used with action='dispatch' "
                            "and 'replace'."
                        ),
                    },
                },
                "required": ["action"],
            },
        },
    }

    @classmethod
    async def execute(
        cls,
        coder,
        action=None,
        goal=None,
        goal_id=None,
        success_criteria=None,
        **kwargs,
    ):
        """Validate config, dispatch, steer, or inspect/cancel/replace active loops."""

        response = ToolResponse(cls.NORM_NAME)
        parsed = parse_computer_use_config(getattr(coder, "agent_config", None) or {})

        if not parsed["enabled"]:
            response.append_error(
                "Computer use is disabled; set computer_use: true in agent config to use "
                "the Computer tool."
            )
            return response

        action_name = str(action or ("dispatch" if goal else "status")).strip().lower()
        manager = getattr(coder, "_computer_goal_manager", None)

        try:
            result, handled = cls._dispatch_action(
                coder,
                action_name,
                goal,
                goal_id,
                success_criteria,
                manager,
                response,
            )

            if not handled:
                return response
        except GoalAlreadyRunning as exc:
            status = manager.status() if manager is not None else {}
            response.append_error(str(exc))
            response.append_detail(json.dumps(status, ensure_ascii=False))
            return response
        except ComputerUseConfigError as exc:
            response.append_error(str(exc))
            return response
        except Exception as exc:
            response.append_error(f"{type(exc).__name__}: {exc}")
            return response

        if action_name in ("dispatch", "replace") and isinstance(result, dict):
            result = _compact_dispatch_result(result)

        response.append_result(json.dumps(result, ensure_ascii=False))
        return response

    @classmethod
    def _start_goal(
        cls,
        coder,
        goal,
        *,
        replace,
        success_criteria=None,
    ):
        settings = resolve_computer_use_settings(coder)
        manager = get_goal_manager(coder, settings)

        return manager.start_goal(
            goal,
            success_criteria=success_criteria or "",
            replace=replace,
        )

    @classmethod
    def _dispatch_action(
        cls,
        coder,
        action_name,
        goal,
        goal_id,
        success_criteria,
        manager,
        response,
    ):
        """Run one requested action, returning ``(result, handled)``."""

        if action_name == "dispatch":
            if not str(goal or "").strip():
                response.append_error("action='dispatch' requires a non-empty goal.")
                return None, False

            return (
                cls._start_goal(
                    coder,
                    goal,
                    replace=False,
                    success_criteria=success_criteria,
                ),
                True,
            )

        if action_name == "status":
            return _status_result(manager), True

        if action_name == "cancel":
            return _cancel_result(manager, goal_id), True

        if action_name == "replace":
            if not str(goal or "").strip():
                response.append_error("action='replace' requires a non-empty goal.")
                return None, False

            return (
                cls._start_goal(
                    coder,
                    goal,
                    replace=True,
                    success_criteria=success_criteria,
                ),
                True,
            )

        if action_name == "steer":
            if not str(goal or "").strip():
                response.append_error("action='steer' requires a non-empty goal.")
                return None, False

            if manager is None:
                response.append_error("No active goal loop to steer.")
                return None, False

            return manager.steer(goal, goal_id=goal_id), True

        response.append_error(f"Unknown action '{action_name}'. Use one of: {', '.join(ACTIONS)}.")
        return None, False


def _compact_dispatch_result(result):
    """Strip internal/previous-goal fields from dispatch and replace tool replies."""

    dispatched = result.get("dispatched") or {}
    payload = {
        "dispatched": {
            key: dispatched[key]
            for key in ("goal_id", "status", "goal", "success_criteria", "app")
            if dispatched.get(key) not in (None, "")
        }
    }
    active = result.get("active")

    if isinstance(active, dict) and active.get("goal_id"):
        payload["replacing"] = {
            "goal_id": active["goal_id"],
            "status": active.get("status"),
        }

    return payload


def _status_result(manager):
    if manager is not None:
        return manager.status()

    return {"active": None, "pending": []}


def _cancel_result(manager, goal_id):
    if manager is not None:
        return manager.cancel(goal_id=goal_id)

    return {"active": None, "pending": []}
