"""Action parsing and goal-step result formatting helpers."""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Optional

from cecli.helpers.computer_use.grounding.direct_vlm import LocatedPoint
from cecli.helpers.computer_use.types import (
    BackendResult,
    GoalStepResult,
    Point,
    ScreenFrame,
)

_SCRATCH_TEXT_LIMIT = 160
_COPY_SHORTCUTS = frozenset({"^c", "^x", "~c", "~x"})
_CLICK_LIKE_THEN = frozenset({"click", "double_click", "triple_click", "right_click", "select"})


def _needs_fresh_subframe(sub_type: str, sub_action: Mapping[str, Any]) -> bool:
    if sub_type in {"type_text", "click", "key"}:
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

    if prev_sub_type == "move":
        prev_then = (
            str((prev_sub_action or {}).get("then") or "")
            .strip()
            .lower()
            .replace("-", "_")
            .replace(" ", "_")
        )

        if prev_then in _CLICK_LIKE_THEN:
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


def _action_type(action: Mapping[str, Any]) -> Optional[str]:
    value = action.get("type", action.get("action"))

    if value is None:
        return None

    action_type = str(value).strip().lower()

    return {
        "click_target": "click",
        "click_point": "click",
        "hover": "move",
        "compact": "clear",
        "clear_history": "clear",
    }.get(action_type, action_type)


def _is_cancelled(cancel_event: Optional[Any]) -> bool:
    if cancel_event is None:
        return False

    if hasattr(cancel_event, "is_set"):
        return bool(cancel_event.is_set())

    return bool(cancel_event)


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

    if action_type in (
        "done",
        "ask",
        "message",
        "note",
        "clear",
        "plan",
        "wait",
        "inspect",
        "focus_window",
        "click",
        "launch_app",
    ):
        return True

    if (
        action_type == "scroll"
        or (
            action_type == "move"
            and str(action.get("then") or "").strip().lower().replace("-", "_").replace(" ", "_")
            == "scroll"
        )
    ) and bool(action.get("until")):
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
        return bool(getattr(result, "delivered")) and not bool(getattr(result, "uncertain", False))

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
    point = step_result.resolved_point.to_dict() if step_result.resolved_point is not None else None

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

    text: Optional[str] = None
    saw_error = False

    for delay in (0.015, 0.025, 0.04):
        sleep(delay)

        try:
            text = reader()
        except Exception:
            saw_error = True
            text = None
            break

        if text and (previous_clipboard is None or text != previous_clipboard):
            break

    if saw_error:
        _append_step_message(step_result, "clipboard: unavailable")
        return previous_clipboard

    if text is None:
        _append_step_message(step_result, "clipboard: unavailable")
        return previous_clipboard

    if not text:
        _append_step_message(step_result, "clipboard: EMPTY (nothing copied)")
        return ""

    preview = _clipboard_head_tail_preview(text.strip(), edge=80)

    if previous_clipboard is not None and text == previous_clipboard:
        _append_step_message(
            step_result, f"clipboard: UNCHANGED (still {len(text)} chars: {preview})"
        )
        return text

    _append_step_message(step_result, f"clipboard: {len(text)} chars ({preview})")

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
    comparable = {key: value for key, value in action.items() if str(key).lower() not in ignored}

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


def _clipboard_head_tail_preview(text: str, edge: int = 80) -> str:
    """Return a single-line preview showing the first and last ``edge`` chars."""

    escaped = (
        text.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    )

    if len(escaped) <= edge * 2:
        return escaped

    return f"{escaped[:edge]} ... {escaped[-edge:]}"
