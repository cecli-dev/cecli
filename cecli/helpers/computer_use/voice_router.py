"""Fast voice auto-submit routing directly to the computer-use goal agent."""

from __future__ import annotations

from typing import Any, Optional

DEFAULT_VOICE_ROUTE_THRESHOLD = 0.6


async def maybe_route_voice_to_computer(
    coder: Any,
    text: str,
    *,
    decision_client: Any = None,
    threshold: float = DEFAULT_VOICE_ROUTE_THRESHOLD,
) -> Optional[dict[str, Any]]:
    """Classify a voice auto-submit transcript and dispatch/steer directly if GUI-related.

    Returns a routing metadata dict (``{"mode": "dispatch"|"steer", "goal_id": ..., "result": ...}``)
    when handled directly by the computer goal manager, or ``None`` to fall back to the primary agent.
    """

    from cecli.helpers.computer_use.config import (
        parse_computer_use_config,
        resolve_computer_use_settings,
    )
    from cecli.helpers.computer_use.manager import ACTIVE_STATUSES, get_goal_manager

    prompt = str(text or "").strip()

    if not prompt or prompt.startswith("/") or coder is None:
        return None

    agent_config = getattr(coder, "agent_config", None) or {}
    parsed = parse_computer_use_config(agent_config)

    if not parsed.get("enabled"):
        return None

    active_goal = _active_goal_info(coder, ACTIVE_STATUSES)
    is_gui = await _is_computer_use_request(
        prompt,
        active_goal=active_goal,
        decisions_config=parsed.get("decisions_config"),
        decision_client=decision_client,
        threshold=threshold,
    )

    if not is_gui:
        return None

    try:
        settings = resolve_computer_use_settings(coder)
        manager = get_goal_manager(coder, settings)
    except Exception:
        return None

    if active_goal is not None:
        goal_id = active_goal.get("goal_id")

        try:
            result = manager.steer(prompt, goal_id=goal_id)
        except Exception:
            return None

        return {"mode": "steer", "goal_id": goal_id, "result": result}

    try:
        result = manager.start_goal(prompt, replace=False)
    except Exception:
        return None

    dispatched = result.get("dispatched") if isinstance(result, dict) else None
    goal_id = dispatched.get("goal_id") if isinstance(dispatched, dict) else None
    return {"mode": "dispatch", "goal_id": goal_id, "result": result}


def _active_goal_info(coder: Any, active_statuses: frozenset[str]) -> Optional[dict[str, Any]]:
    manager = getattr(coder, "_computer_goal_manager", None)

    if manager is None or not callable(getattr(manager, "status", None)):
        return None

    try:
        snapshot = manager.status()
    except Exception:
        return None

    active = snapshot.get("active") if isinstance(snapshot, dict) else None

    if isinstance(active, dict) and active.get("status") in active_statuses:
        return active

    return None


async def _is_computer_use_request(
    prompt: str,
    *,
    active_goal: Optional[dict[str, Any]],
    decisions_config: Any,
    decision_client: Any,
    threshold: float,
) -> bool:
    from cecli.helpers import decisions
    from cecli.helpers.computer_use.utils.decisions import answer_probability
    from cecli.helpers.decisions import DecisionsClient

    client = decision_client

    if client is None:
        if decisions_config is None:
            return False

        try:
            client = DecisionsClient(decisions_config)
        except Exception:
            return False

    state: dict[str, Any] = {"voice_transcript": prompt}

    if active_goal is not None:
        state["active_computer_goal"] = active_goal.get("goal") or ""
        state["active_computer_status"] = active_goal.get("status") or ""

    question = decisions.predicate(
        "Is this spoken request specifically asking to operate or check the desktop GUI "
        "(apps, windows, browser tabs, clicks, typing, scrolling) or reply to/steer the "
        "active computer-use goal loop?",
        true=(
            "The user wants to interact with desktop UI/apps/browser or steer the active "
            "computer goal loop."
        ),
        false=(
            "The user is asking about code, files, terminal commands, architecture, or "
            "general conversation for the primary coding agent."
        ),
    )

    try:
        response = await client.evaluate(state, {"computer_use": question})
        prob = answer_probability(response["computer_use"])
        return prob >= threshold
    except Exception:
        return False
