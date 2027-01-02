"""Planner response parsing and action normalization helpers."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Mapping, Optional

_ACTION_ALIASES = {
    "tap": "click",
    "click_target": "click",
    "click_point": "click",
    "type": "type_text",
    "press": "key",
    "zoom": "inspect",
    "hover": "move",
    "sleep": "wait",
    "finish": "done",
    "launch": "launch_app",
    "focus": "focus_window",
    "text": "type_text",
    "press_key": "key",
    "get_screenshot": "inspect",
    "screenshot": "inspect",
    "complete": "done",
    "yield": "done",
    "compact": "clear",
    "clear_history": "clear",
}
_MOVE_THEN_ALIASES = {
    "double": "double_click",
    "double_click": "double_click",
    "dbl_click": "double_click",
    "dblclick": "double_click",
    "triple": "triple_click",
    "triple_click": "triple_click",
    "right": "right_click",
    "right_click": "right_click",
    "context_click": "right_click",
    "middle": "middle_click",
    "middle_click": "middle_click",
    "left": "click",
    "left_click": "click",
    "leftclick": "click",
    "single_click": "click",
    "none": "none",
    "hover": "none",
}


def parse_planner_response(content: Any, response: Any = None) -> Dict[str, Any]:
    """Extract a computer-use action from native chat-completion tool_calls or JSON text."""

    tool_action = _extract_tool_call_action(response)

    if tool_action is not None:
        return tool_action

    return parse_planner_action(content)


def _extract_tool_call_action(response: Any) -> Optional[Dict[str, Any]]:
    if response is None:
        return None

    choices = (
        response.get("choices")
        if isinstance(response, Mapping)
        else getattr(response, "choices", None)
    )

    if not choices:
        return None

    first = choices[0]
    message = (
        first.get("message") if isinstance(first, Mapping) else getattr(first, "message", None)
    )

    if message is None:
        return None

    tool_calls = (
        message.get("tool_calls")
        if isinstance(message, Mapping)
        else getattr(message, "tool_calls", None)
    )

    if not tool_calls:
        return None

    actions: list[Dict[str, Any]] = []

    for call in list(tool_calls)[:5]:
        func = (
            call.get("function") if isinstance(call, Mapping) else getattr(call, "function", None)
        )

        if func is None:
            continue

        name = func.get("name") if isinstance(func, Mapping) else getattr(func, "name", None)
        raw_args = (
            func.get("arguments") if isinstance(func, Mapping) else getattr(func, "arguments", None)
        )

        if not name:
            continue

        if isinstance(raw_args, Mapping):
            args: Dict[str, Any] = dict(raw_args)
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Tool call {name!r} had invalid JSON arguments: {exc}") from exc

            if not isinstance(parsed_args, dict):
                raise ValueError(f"Tool call {name!r} arguments must be a JSON object")

            args = parsed_args
        else:
            args = {}

        raw_nested = args.get("actions")

        if isinstance(raw_nested, list) and raw_nested:
            for nested_item in raw_nested[:5]:
                actions.append(_normalize_single_action(nested_item))
        else:
            args["type"] = name
            actions.append(_normalize_single_action(args))

    if not actions:
        return None

    if len(actions) == 1:
        return actions[0]

    return {"type": "batch", "actions": actions}


def parse_planner_action(content: Any) -> Dict[str, Any]:
    """Extract and normalize one action mapping from planner output."""

    text = str(content or "").strip()

    if not text:
        raise ValueError("Planner returned an empty response")

    candidate = _extract_json_object(text)
    action = json.loads(candidate)

    if isinstance(action, list) and action:
        normalized_batch = [_normalize_single_action(item) for item in action[:5]]
        return (
            normalized_batch[0]
            if len(normalized_batch) == 1
            else {"type": "batch", "actions": normalized_batch}
        )

    if not isinstance(action, dict):
        raise ValueError(f"Planner action must be a JSON object: {action!r}")

    raw_actions = action.get("actions")

    if isinstance(raw_actions, list) and raw_actions:
        normalized_batch = [_normalize_single_action(item) for item in raw_actions[:5]]
        batch: Dict[str, Any] = {"type": "batch", "actions": normalized_batch}

        if action.get("note") is not None:
            batch["note"] = action["note"]

        return batch

    return _normalize_single_action(action)


def _normalize_single_action(action: Any) -> Dict[str, Any]:
    if not isinstance(action, dict):
        raise ValueError(f"Planner action must be a JSON object: {action!r}")

    raw_type = action.get("type", action.get("action"))

    if isinstance(raw_type, Mapping):
        return _normalize_single_action(dict(raw_type))

    if raw_type is None:
        expanded = _expand_shorthand_action(action)

        if expanded is None:
            raise ValueError(f"Planner action is missing a type: {action!r}")

        action = expanded
        raw_type = action.get("type")

    action_type = _normalize_token(raw_type)

    if (
        len(action) == 1
        and "type" in action
        and isinstance(raw_type, str)
        and any(ch.isspace() for ch in raw_type)
        and action_type not in _ACTION_ALIASES
        and action_type not in _MOVE_THEN_ALIASES
    ):
        return {"type": "type_text", "text": raw_type}
    inferred_then = _MOVE_THEN_ALIASES.get(action_type)

    if inferred_then is not None and action_type != "hover":
        action_type = "move"
    else:
        action_type = _ACTION_ALIASES.get(action_type, action_type)

    if action_type == "done":
        summary = (
            action.get("summary")
            or action.get("message")
            or action.get("result")
            or "Goal completed"
        )
        return {"type": "done", "summary": str(summary)}

    normalized = dict(action)
    if action_type == "scroll":
        action_type = "move"
        normalized.setdefault("then", "scroll")

    normalized["type"] = action_type

    for coord_key in ("xy", "pos"):
        coords = normalized.pop(coord_key, None)

        if isinstance(coords, (list, tuple)) and len(coords) == 2:
            normalized.setdefault("x", coords[0])
            normalized.setdefault("y", coords[1])

    for coord_key in ("xy2", "end_xy", "pos2"):
        coords2 = normalized.pop(coord_key, None)

        if isinstance(coords2, (list, tuple)) and len(coords2) == 2:
            normalized.setdefault("end_x", coords2[0])
            normalized.setdefault("end_y", coords2[1])

    end_spec = normalized.get("end")

    if isinstance(end_spec, Mapping):
        end_copy = dict(end_spec)

        for coord_key in ("xy", "pos"):
            end_coords = end_copy.pop(coord_key, None)

            if isinstance(end_coords, (list, tuple)) and len(end_coords) == 2:
                end_copy.setdefault("x", end_coords[0])
                end_copy.setdefault("y", end_coords[1])

        normalized["end"] = end_copy

    if action_type == "move":
        raw_then = normalized.get("then")

        if raw_then is not None:
            then_key = _normalize_token(raw_then)
            if then_key == "drag":
                normalized["type"] = "drag"
                normalized.pop("then", None)

                if "start" not in normalized:
                    if normalized.get("x") is not None and normalized.get("y") is not None:
                        start_dict = {"x": normalized["x"], "y": normalized["y"]}

                        if "target" in normalized:
                            start_dict["target"] = normalized.pop("target")

                        normalized["start"] = start_dict
                    elif "target" in normalized:
                        normalized["start"] = normalized.pop("target")
            else:
                normalized["then"] = _MOVE_THEN_ALIASES.get(then_key, then_key)
        elif inferred_then is not None and inferred_then != "none":
            normalized["then"] = inferred_then

    return normalized


def _normalize_action_object(obj: Any) -> Optional[Dict[str, Any]]:
    """Normalize a decoded JSON object into a planner action dict, or None."""

    if not isinstance(obj, dict):
        return None

    raw_steps = obj.get("steps")

    if isinstance(raw_steps, list) and raw_steps:
        steps = [str(item).strip() for item in raw_steps if str(item).strip()]

        if steps:
            raw_targets = obj.get("targets")
            targets = (
                [str(item).strip() for item in raw_targets if str(item).strip()]
                if isinstance(raw_targets, list)
                else []
            )
            plan_action: Dict[str, Any] = {
                "type": "plan",
                "steps": steps,
                "targets": targets,
            }

            if isinstance(obj.get("values"), Mapping):
                plan_action["values"] = dict(obj["values"])

            return plan_action

    raw_actions = obj.get("actions")

    if isinstance(raw_actions, list) and raw_actions:
        try:
            normalized_batch = [_normalize_single_action(item) for item in raw_actions[:5]]
        except ValueError:
            return None

        batch: Dict[str, Any] = {"type": "batch", "actions": normalized_batch}

        if obj.get("note") is not None:
            batch["note"] = obj["note"]

        return batch

    if (
        obj.get("type") is None
        and obj.get("action") is None
        and _expand_shorthand_action(obj) is None
    ):
        return None

    try:
        return _normalize_single_action(obj)
    except ValueError:
        return None


def _extract_json_object(text: str) -> str:
    code_fence = re.search(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", text, re.DOTALL | re.IGNORECASE)

    if code_fence:
        return code_fence.group(1)

    obj_start = text.find("{")
    arr_start = text.find("[")
    candidates = [pos for pos in (obj_start, arr_start) if pos >= 0]

    if not candidates:
        raise ValueError(f"Planner response did not contain a JSON object: {text[:200]!r}")

    start = min(candidates)

    decoder = json.JSONDecoder()
    try:
        _obj, end = decoder.raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ValueError(f"Planner response was not valid JSON: {exc}") from exc

    return text[start : start + end]


def _compact_json(value: Any, limit: int = 6000) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        rendered = repr(value)

    if len(rendered) > limit:
        return rendered[:limit] + "... (truncated)"

    return rendered


extract_tool_call_action = _extract_tool_call_action
normalize_single_action = _normalize_single_action
normalize_action_object = _normalize_action_object
extract_json_object = _extract_json_object
compact_json = _compact_json


def _normalize_token(value: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


_SHORTHAND_MOVE_THEN = {
    "click": "click",
    "double": "double_click",
    "triple": "triple_click",
    "right": "right_click",
    "middle": "middle_click",
    "hover": "none",
}


def _expand_shorthand_action(action: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Expand compact single-verb JSON objects into canonical action dicts."""

    for key, then_val in _SHORTHAND_MOVE_THEN.items():
        if key in action:
            expanded = dict(action)
            target = expanded.pop(key)
            expanded["type"] = "move"

            if isinstance(target, Mapping):
                for key_name, value in target.items():
                    expanded.setdefault(key_name, value)
            elif isinstance(target, (list, tuple)) and len(target) == 2:
                expanded.setdefault("x", target[0])
                expanded.setdefault("y", target[1])
            elif target is not None and str(target).strip():
                expanded.setdefault("target", target)
            expanded.setdefault("then", then_val)
            return expanded

    if "select" in action:
        expanded = dict(action)
        sel_value = expanded.pop("select")
        expanded["type"] = "select"

        if isinstance(sel_value, Mapping):
            for key_name, value in sel_value.items():
                expanded.setdefault(key_name, value)
        elif isinstance(sel_value, (list, tuple)) and len(sel_value) == 4:
            expanded.setdefault("box", list(sel_value))
        elif sel_value is not None and str(sel_value).strip():
            expanded.setdefault("target", sel_value)

        return expanded

    if "move" in action:
        expanded = dict(action)
        target = expanded.pop("move")
        expanded["type"] = "move"

        if isinstance(target, Mapping):
            for key_name, value in target.items():
                expanded.setdefault(key_name, value)
        elif isinstance(target, (list, tuple)) and len(target) == 2:
            expanded.setdefault("x", target[0])
            expanded.setdefault("y", target[1])
        elif target is not None and str(target).strip():
            expanded.setdefault("target", target)

        return expanded

    if "key" in action:
        expanded = dict(action)
        keys = expanded.pop("key")
        expanded["type"] = "key"
        expanded["keys"] = keys
        return expanded

    if "text" in action:
        expanded = dict(action)
        text_val = expanded.pop("text")
        expanded["type"] = "type_text"
        expanded["text"] = text_val
        return expanded

    if "wait" in action:
        expanded = dict(action)
        duration = expanded.pop("wait")
        expanded["type"] = "wait"
        expanded["duration_ms"] = duration
        return expanded

    if "focus" in action:
        expanded = dict(action)
        window = expanded.pop("focus")
        expanded["type"] = "focus_window"
        expanded["window"] = window
        return expanded

    if "launch" in action:
        expanded = dict(action)
        app = expanded.pop("launch")
        expanded["type"] = "launch_app"
        expanded["app"] = app
        return expanded

    if "scroll" in action:
        expanded = dict(action)
        scroll_val = expanded.pop("scroll")
        expanded["type"] = "move"
        expanded.setdefault("then", "scroll")

        if isinstance(scroll_val, Mapping):
            for k, v in scroll_val.items():
                expanded.setdefault(k, v)
        elif isinstance(scroll_val, (int, float)) and not isinstance(scroll_val, bool):
            expanded.setdefault("amount", scroll_val)
        elif isinstance(scroll_val, (list, tuple)) and len(scroll_val) >= 2:
            if not (scroll_val[0] == 0 and scroll_val[1] == 0):
                expanded.setdefault("x", scroll_val[0])
                expanded.setdefault("y", scroll_val[1])

            if len(scroll_val) >= 3 and isinstance(scroll_val[2], str) and scroll_val[2].strip():
                expanded.setdefault("direction", scroll_val[2])

            if (
                len(scroll_val) >= 4
                and isinstance(scroll_val[3], (int, float))
                and not isinstance(scroll_val[3], bool)
            ):
                expanded.setdefault("amount", scroll_val[3])
        elif isinstance(scroll_val, str) and scroll_val.strip():
            expanded.setdefault("direction", scroll_val)

        return expanded

    if "then" in action:
        expanded = dict(action)
        expanded["type"] = "move"
        return expanded

    if "drag" in action:
        expanded = dict(action)
        spec = expanded.pop("drag")
        expanded["type"] = "drag"

        if isinstance(spec, (list, tuple)) and len(spec) >= 2:
            expanded.setdefault("start", spec[0])
            expanded.setdefault("end", spec[1])
        elif isinstance(spec, Mapping):
            for k, v in spec.items():
                expanded.setdefault(k, v)

        return expanded

    if "note" in action:
        expanded = dict(action)
        text_val = expanded.pop("note")
        expanded["type"] = "note"
        expanded["text"] = text_val
        return expanded

    if "msg" in action or "message" in action:
        expanded = dict(action)
        text_val = expanded.pop("msg", expanded.pop("message", ""))
        expanded["type"] = "message"
        expanded["text"] = text_val
        return expanded

    if "done" in action:
        expanded = dict(action)
        summary = expanded.pop("done")
        expanded["type"] = "done"
        expanded["summary"] = summary
        return expanded

    return None
