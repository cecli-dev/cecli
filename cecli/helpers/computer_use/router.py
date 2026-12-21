"""Fast decision-model state-machine router for multi-step computer-use plans."""

from __future__ import annotations

import asyncio
import inspect
import io
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from PIL import Image

from cecli.helpers.computer_use.types import GoalState, ScreenFrame

DEFAULT_MAX_ACTIONS_PER_STEP = 5
DEFAULT_MIN_ROUTE_CONFIDENCE = 0.35

_ROUTE_CHOICES: dict[str, str] = {
    "click": "Click the relevant target from the targets list to advance the current step.",
    "move": "Hover the pointer over the relevant target without clicking.",
    "scroll_down": "Scroll down to reveal the needed target or content for the current step.",
    "scroll_up": "Scroll up to reveal the needed target or content for the current step.",
    "wait": "The UI is still loading, opening, or animating; wait briefly before acting.",
    "next_step": "The current step is already visibly complete on screen; advance to the next step.",
    "done": "All steps in the plan and the overall goal are visibly complete.",
    "replan": (
        "The screen is unexpected, a target is missing/ambiguous, text/keyboard input is needed, "
        "or the planner should re-evaluate."
    ),
}


@dataclass
class ActivePlan:
    """Mutable runtime state for a planner-emitted multi-step plan."""

    steps: list[str]
    targets: list[str] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)
    step_index: int = 0
    actions_on_step: int = 0
    total_routed_steps: int = 0
    history: list[str] = field(default_factory=list)

    @property
    def current_step(self) -> str:
        if 0 <= self.step_index < len(self.steps):
            return self.steps[self.step_index]

        return ""

    @property
    def finished(self) -> bool:
        return self.step_index >= len(self.steps)

    def advance(self) -> bool:
        """Advance to the next step; returns True if more steps remain."""

        self.step_index += 1
        self.actions_on_step = 0
        return not self.finished

    def record_action(self, description: str) -> None:
        self.actions_on_step += 1
        self.total_routed_steps += 1
        self.history.append(description)

        if len(self.history) > 12:
            del self.history[:-12]

    @classmethod
    def from_action(cls, action: Mapping[str, Any]) -> "ActivePlan":
        raw_steps = action.get("steps") or []
        steps = [str(item).strip() for item in raw_steps if str(item).strip()]
        raw_targets = action.get("targets") or []
        targets = [str(item).strip() for item in raw_targets if str(item).strip()]
        raw_values = action.get("values")
        values = dict(raw_values) if isinstance(raw_values, Mapping) else {}
        return cls(steps=steps, targets=targets, values=values)


@dataclass(frozen=True)
class RouteDecision:
    """One fast decision-model routing choice over an active plan."""

    route: str
    target: Optional[str] = None
    confidence: Optional[float] = None
    input_tokens: int = 0
    output_tokens: int = 0

    def to_action(self, plan: ActivePlan) -> Optional[dict[str, Any]]:
        """Translate a concrete route into a GoalLoop action dict, or None for control flow."""

        if self.route in ("click", "move"):
            if not self.target:
                return None

            return {"type": self.route, "target": self.target}

        if self.route == "scroll_down":
            return {"type": "scroll", "direction": "down", "amount": 5}

        if self.route == "scroll_up":
            return {"type": "scroll", "direction": "up", "amount": 5}

        if self.route == "wait":
            return {"type": "wait", "duration_ms": 400, "until_changed": True}

        if self.route == "done":
            summary = f"Completed plan ({len(plan.steps)} steps)"
            return {"type": "done", "summary": summary}

        return None


class PlanRouter:
    """Routes frames through an ``ActivePlan`` using the fast Decisions API."""

    def __init__(
        self,
        route_fn: Optional[Callable[[GoalState, ActivePlan], Any]] = None,
        *,
        max_actions_per_step: int = DEFAULT_MAX_ACTIONS_PER_STEP,
        min_confidence: float = DEFAULT_MIN_ROUTE_CONFIDENCE,
    ) -> None:
        self._route_fn = route_fn
        self.max_actions_per_step = max(1, int(max_actions_per_step))
        self.min_confidence = max(0.0, float(min_confidence))

    def can_route(self, locator: Any) -> bool:
        """Return True when either a test ``route_fn`` or a live DecisionsClient is available."""

        if self._route_fn is not None:
            return True

        lalc = getattr(locator, "_lalc", None)
        return getattr(lalc, "client", None) is not None

    def route(
        self,
        state: GoalState,
        plan: ActivePlan,
        *,
        locator: Any = None,
    ) -> RouteDecision:
        """Choose the next route/target for ``plan`` against ``state``."""

        if plan.finished:
            return RouteDecision(route="replan")

        if plan.actions_on_step >= self.max_actions_per_step:
            return RouteDecision(route="replan")

        if self._route_fn is not None:
            raw = self._route_fn(state, plan)

            if inspect.isawaitable(raw):
                raw = _run_sync(raw)

            return _normalize_route_decision(raw)

        lalc = getattr(locator, "_lalc", None)
        client = getattr(lalc, "client", None)

        if client is None or state.frame is None:
            return RouteDecision(route="replan")

        return self._evaluate_with_decisions(client, lalc, state, plan)

    def _evaluate_with_decisions(
        self,
        client: Any,
        lalc: Any,
        state: GoalState,
        plan: ActivePlan,
    ) -> RouteDecision:
        from cecli.helpers import decisions
        from cecli.helpers.computer_use.lalc import _extract_usage, _image_state

        frame = state.frame
        assert frame is not None
        image = _decode_and_resize_frame(frame, max_side=1280)
        prompt = _build_router_prompt(state, plan)
        decision_state = _image_state(image, prompt, "router_frame.png")

        questions: dict[str, Any] = {
            "route": decisions.choice(
                "Choose the single best action to advance the current step based on the screenshot.",
                _ROUTE_CHOICES,
            )
        }

        if plan.targets:
            target_choices = {
                f"t{idx}": target
                for idx, target in enumerate(plan.targets)
            }
            target_choices["none"] = "None of these targets are visible or appropriate right now."
            questions["target"] = decisions.choice(
                "Which target from the list should be used for click/move?",
                target_choices,
            )

        try:
            response = _run_sync(client.evaluate(decision_state, questions))
        except Exception:
            return RouteDecision(route="replan")

        route_answer = response.answers.get("route")
        route_name = str(getattr(route_answer, "choice", "replan") or "replan")
        confidence = getattr(route_answer, "confidence", None)
        inp, out = _extract_usage(getattr(response, "usage", None))

        if confidence is not None and float(confidence) < self.min_confidence:
            return RouteDecision(
                route="replan",
                confidence=float(confidence),
                input_tokens=inp,
                output_tokens=out,
            )

        selected_target: Optional[str] = None

        if route_name in ("click", "move") and plan.targets:
            target_answer = response.answers.get("target")
            target_key = str(getattr(target_answer, "choice", "none") or "none")

            if target_key.startswith("t"):
                try:
                    idx = int(target_key[1:])
                except ValueError:
                    idx = -1

                if 0 <= idx < len(plan.targets):
                    selected_target = plan.targets[idx]

            if selected_target is None:
                return RouteDecision(
                    route="replan",
                    confidence=float(confidence) if confidence is not None else None,
                    input_tokens=inp,
                    output_tokens=out,
                )

        return RouteDecision(
            route=route_name,
            target=selected_target,
            confidence=float(confidence) if confidence is not None else None,
            input_tokens=inp,
            output_tokens=out,
        )


def _build_router_prompt(state: GoalState, plan: ActivePlan) -> str:
    lines = [
        f"Goal: {state.goal}",
        f"Success criteria: {state.success_criteria or '(infer from goal)'}",
        f"Current step ({plan.step_index + 1}/{len(plan.steps)}): {plan.current_step}",
    ]

    if plan.targets:
        lines.append("Available targets: " + ", ".join(plan.targets))

    if plan.values:
        lines.append(f"Values: {plan.values}")

    if plan.history:
        lines.append("Recent routed actions: " + " -> ".join(plan.history[-5:]))

    return "\n".join(lines)


def _normalize_route_decision(raw: Any) -> RouteDecision:
    if isinstance(raw, RouteDecision):
        return raw

    if isinstance(raw, Mapping):
        return RouteDecision(
            route=str(raw.get("route", "replan")).strip().lower(),
            target=str(raw["target"]).strip() if raw.get("target") else None,
            confidence=float(raw["confidence"]) if raw.get("confidence") is not None else None,
            input_tokens=int(raw.get("input_tokens") or 0),
            output_tokens=int(raw.get("output_tokens") or 0),
        )

    if isinstance(raw, str):
        return RouteDecision(route=raw.strip().lower())

    return RouteDecision(route="replan")


def _decode_and_resize_frame(frame: ScreenFrame, max_side: int = 1280) -> Image.Image:
    image = Image.open(io.BytesIO(frame.png)).convert("RGB")

    if max_side > 0 and max(image.width, image.height) > max_side:
        scale = max_side / max(image.width, image.height)
        image = image.resize(
            (max(1, int(round(image.width * scale))), max(1, int(round(image.height * scale)))),
            Image.Resampling.LANCZOS,
        )

    return image


def _run_sync(awaitable: Any) -> Any:
    if not inspect.isawaitable(awaitable):
        return awaitable

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)

    result: dict[str, Any] = {}
    error: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result["value"] = asyncio.run(awaitable)
        except BaseException as exc:
            error["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()

    if error:
        raise error["error"]

    return result.get("value")
