"""Shared helpers for computer-use goal-loop planning."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import threading
from typing import Any, Dict, Mapping, Optional

from cecli.prompts.utils.registry import PromptRegistry

_PLANNER_PROMPT_NAME = "computer"


def load_planner_prompts() -> Dict[str, Any]:
    """Load computer-use planner prompts from ``cecli/prompts/computer.yml``."""

    return PromptRegistry.get_prompt(_PLANNER_PROMPT_NAME)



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
    "complete": "done",
    "yield": "done",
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
        first.get("message")
        if isinstance(first, Mapping)
        else getattr(first, "message", None)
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
            call.get("function")
            if isinstance(call, Mapping)
            else getattr(call, "function", None)
        )

        if func is None:
            continue

        name = (
            func.get("name")
            if isinstance(func, Mapping)
            else getattr(func, "name", None)
        )
        raw_args = (
            func.get("arguments")
            if isinstance(func, Mapping)
            else getattr(func, "arguments", None)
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

    if not isinstance(action, dict):
        raise ValueError(f"Planner action must be a JSON object: {action!r}")

    raw_actions = action.get("actions")

    if isinstance(raw_actions, list) and raw_actions:
        normalized_batch = [
            _normalize_single_action(item)
            for item in raw_actions[:5]
        ]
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
        raise ValueError(f"Planner action is missing a type: {action!r}")

    action_type = str(raw_type).strip().lower()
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
    normalized["type"] = action_type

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
            normalized_batch = [
                _normalize_single_action(item)
                for item in raw_actions[:5]
            ]
        except ValueError:
            return None

        batch: Dict[str, Any] = {"type": "batch", "actions": normalized_batch}

        if obj.get("note") is not None:
            batch["note"] = obj["note"]

        return batch

    if obj.get("type") is None and obj.get("action") is None:
        return None

    try:
        return _normalize_single_action(obj)
    except ValueError:
        return None


def _extract_json_object(text: str) -> str:
    code_fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)

    if code_fence:
        return code_fence.group(1)

    start = text.find("{")

    if start < 0:
        raise ValueError(f"Planner response did not contain a JSON object: {text[:200]!r}")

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


def _planner_system_prompt() -> str:
    return str(load_planner_prompts().get("main_system", "")).strip()


def _compact_history_prompt() -> str:
    return str(
        load_planner_prompts().get(
            "compact_history",
            "Summarize the computer-use actions taken so far concisely in bullet points "
            "so you can continue the goal cleanly. Return plain text only.",
        )
    ).strip()




def _retry_nudge_message() -> Dict[str, Any]:
    return {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": str(
                    load_planner_prompts().get(
                        "retry_nudge",
                        "Your previous reply ended without a valid JSON action. "
                        "Please format JSON inline in your response, for example:\n"
                        '{"type":"click","target":"Save button"}\n'
                        '{"type":"key","keys":"{ENTER}"}\n'
                        '{"type":"done","summary":"task completed"}',
                    )
                ).strip(),
            }
        ],
    }


def _run_sync(awaitable: Any) -> Any:
    if not inspect.isawaitable(awaitable):
        return awaitable

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)

    result: dict[str, Any] = {}
    error: dict[str, BaseException] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(awaitable)
        except BaseException as exc:
            error["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)

    thread.start()
    thread.join()

    if error:
        raise error["error"]

    return result.get("value")




def _extract_finish_reason(response: Any) -> Optional[str]:
    choices = getattr(response, "choices", None)

    if choices is None and isinstance(response, Mapping):
        choices = response.get("choices")

    if not choices:
        return None

    first = choices[0]
    reason = (
        first.get("finish_reason")
        if isinstance(first, Mapping)
        else getattr(first, "finish_reason", None)
    )

    return str(reason) if reason else None


def _annotate_cursor_png(png: bytes, cursor_xy: tuple[float, float]) -> bytes:
    """Overlay a non-occluding crosshair at ``cursor_xy`` on a copy of ``png``."""

    import io

    from PIL import Image, ImageDraw

    try:
        image = Image.open(io.BytesIO(png)).convert("RGB")
    except Exception:
        return png

    cx = max(0, min(image.width - 1, int(round(cursor_xy[0]))))
    cy = max(0, min(image.height - 1, int(round(cursor_xy[1]))))
    draw = ImageDraw.Draw(image)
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

    output = io.BytesIO()
    image.save(output, format="PNG")

    return output.getvalue()


def _encode_planner_frame(
    png: bytes,
    cursor_xy: Optional[tuple[float, float]],
    max_side: int = 1280,
) -> str:
    """Return a JPEG data URL of ``png``, cursor-marked and downscaled to ``max_side``."""

    import io

    from PIL import Image

    frame_png = _annotate_cursor_png(png, cursor_xy) if cursor_xy is not None else png

    try:
        image = Image.open(io.BytesIO(frame_png)).convert("RGB")
    except Exception:
        return "data:image/png;base64," + base64.b64encode(frame_png).decode("ascii")

    if max_side > 0 and max(image.width, image.height) > max_side:
        scale = max_side / max(image.width, image.height)
        size = (
            max(1, int(round(image.width * scale))),
            max(1, int(round(image.height * scale))),
        )
        image = image.resize(size, Image.Resampling.LANCZOS)

    output = io.BytesIO()
    image.save(output, format="JPEG", quality=85)

    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
