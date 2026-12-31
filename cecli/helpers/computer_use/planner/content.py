"""Planner prompt loading and step-conversation content helpers."""

from __future__ import annotations

import base64
import io
from typing import Any, Dict, Mapping, Optional

from cecli.helpers.computer_use.planner.parsing import compact_json as _compact_json
from cecli.helpers.computer_use.types import GoalState
from cecli.prompts.utils.registry import PromptRegistry

_PLANNER_PROMPT_NAME = "computer"


def load_planner_prompts() -> Dict[str, Any]:
    """Load computer-use planner prompts from ``cecli/prompts/computer.yml``."""

    return PromptRegistry.get_prompt(_PLANNER_PROMPT_NAME)


def _planner_system_prompt() -> str:
    return str(load_planner_prompts().get("main_system", "")).strip()


def _single_vlm_system_extra() -> str:
    return str(
        load_planner_prompts().get(
            "single_vlm_system_extra",
            "Single-VLM fast mode is active. There is no separate locator, critic, "
            "or decisions model. Every coordinate-bearing action MUST include explicit "
            "normalized 0..1000 x and y coordinates; act directly on those coordinates.",
        )
    ).strip()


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
                "text": (
                    str(
                        load_planner_prompts().get(
                            "retry_nudge",
                            "Your previous reply ended without a valid JSON action. "
                            "Please format JSON inline in your response, for example:\n"
                            '{"type":"click","target":"Save button"}\n'
                            '{"type":"key","keys":"{ENTER}"}\n'
                            '{"type":"done","summary":"task completed"}',
                        )
                    ).strip()
                ),
            }
        ],
    }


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

    from cecli.helpers.computer_use.utils.image_utils import (
        decode_rgb_image,
        draw_cursor_on_image,
    )

    try:
        image = decode_rgb_image(png)
    except Exception:
        return png

    annotated = draw_cursor_on_image(image, cursor_xy)
    output = io.BytesIO()
    annotated.save(output, format="PNG")

    return output.getvalue()


def _encode_planner_frame(
    png: bytes,
    cursor_xy: Optional[tuple[float, float]],
    max_side: int = 1280,
) -> str:
    """Return a JPEG data URL of ``png``, downscaled to ``max_side``."""

    from cecli.helpers.computer_use.utils.image_utils import (
        decode_rgb_image,
        png_bytes_data_url,
        resize_image_to_max_side,
    )

    frame_png = png

    try:
        image = decode_rgb_image(frame_png)
    except Exception:
        return png_bytes_data_url(frame_png)

    image = resize_image_to_max_side(image, max_side)
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=85)

    return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def _build_step_content(
    state: GoalState,
    *,
    include_header: bool = True,
    prior_summary: Optional[str] = None,
    clear_reminder: Optional[str] = None,
    critic_note: Optional[str] = None,
) -> list[dict[str, Any]]:
    from cecli.helpers.computer_use.utils.image_utils import png_bytes_data_url

    sections: list[str] = []

    if include_header:
        sections.extend(
            [
                f"Goal: {state.goal}",
                f"Success criteria: {state.success_criteria or '(infer from goal)'}",
                f"Step: {state.step}/{state.max_steps}",
            ]
        )

        if state.app:
            sections.append(f"App: {state.app}")

        if state.inputs is not None:
            sections.append(f"Inputs: {_compact_json(state.inputs)}")

        if prior_summary:
            sections.append(f"Prior progress summary:\n{prior_summary}")
        elif state.scratchpad:
            sections.append("Running action log:\n" + "\n".join(state.scratchpad))
    else:
        sections.append(f"Step: {state.step}/{state.max_steps}")
        sections.append(f"Goal reminder: {state.goal}")

        if state.success_criteria:
            sections.append(f"Success criteria: {state.success_criteria}")

        if prior_summary:
            sections.append(f"Prior progress summary:\n{prior_summary}")

    if state.steering:
        sections.append(
            "Operator steering (follow these commands over prior instructions):\n"
            + "\n".join(f"- {item}" for item in state.steering)
        )

    if state.elapsed_since_last_action_ms is not None:
        sections.append(f"Time since last action: {state.elapsed_since_last_action_ms} ms")

    if state.last_action:
        sections.append(f"Last action: {_compact_json(state.last_action)}")

        if state.last_action.get("screen_unchanged"):
            sections.append(
                "Note: the screen has not changed since the last action; consider a short wait instead of repeating it."
            )

    if clear_reminder:
        sections.append(clear_reminder)

    if critic_note:
        sections.append(critic_note)

    if state.clipboard_preview:
        sections.append(f"Clipboard: {state.clipboard_preview}")

    if state.cursor_xy is not None:
        if state.frame is not None and state.frame.width > 0 and state.frame.height > 0:
            nx = int(
                round(
                    max(
                        0.0,
                        min(
                            1000.0,
                            (state.cursor_xy[0] / float(state.frame.width)) * 1000.0,
                        ),
                    )
                )
            )
            ny = int(
                round(
                    max(
                        0.0,
                        min(
                            1000.0,
                            (state.cursor_xy[1] / float(state.frame.height)) * 1000.0,
                        ),
                    )
                )
            )
            sections.append(f"Current cursor: [{nx}, {ny}] (normalized 0..1000)")
        else:
            sections.append(
                f"Current cursor: ({int(round(state.cursor_xy[0]))}, "
                f"{int(round(state.cursor_xy[1]))})"
            )

    if state.active_window:
        sections.append(f"Active window: {state.active_window}")

    if state.windows:
        sections.append(f"Visible windows: {', '.join(state.windows)}")

    if state.frame is not None:
        sections.append(
            f"Current screenshot: normalized 0..1000 coordinates "
            f"frame_id={state.frame.frame_id}"
        )

    content: list[dict[str, Any]] = [{"type": "text", "text": "\n".join(sections)}]

    if state.frame is not None and state.frame.png:
        data_url = _encode_planner_frame(state.frame.png, state.cursor_xy)
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": data_url, "detail": "high"},
            }
        )

    if state.inspect_frame is not None and state.inspect_frame.png:
        inspect_label = state.inspect_label or (
            f"Zoomed inspection crop ({state.inspect_frame.width}x{state.inspect_frame.height})"
        )
        inspect_png = state.inspect_frame.png

        inspect_url = png_bytes_data_url(inspect_png)
        content.append({"type": "text", "text": inspect_label})
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": inspect_url, "detail": "high"},
            }
        )

    return content


def _text_only_content(content: Any) -> str:
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []

        for item in content:
            if isinstance(item, Mapping):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image_url":
                    parts.append("[screenshot omitted]")
                else:
                    parts.append(_compact_json(item))
            else:
                parts.append(str(item))

        return "\n".join(part for part in parts if part)

    return str(content or "")


def _text_only_message(message: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": message.get("role", "user"),
        "content": _text_only_content(message.get("content", "")),
    }


def _fallback_summary(text_messages: list[dict[str, Any]]) -> str:
    lines = []

    for message in text_messages[-8:]:
        content = str(message.get("content", "")).strip()

        if len(content) > 180:
            content = content[:177] + "..."

        if content:
            lines.append(f"- {message.get('role', 'user')}: {content}")

    return "\n".join(lines) if lines else "- Previous steps completed."


planner_system_prompt = _planner_system_prompt
compact_history_prompt = _compact_history_prompt
retry_nudge_message = _retry_nudge_message
single_vlm_system_extra = _single_vlm_system_extra
extract_finish_reason = _extract_finish_reason
annotate_cursor_png = _annotate_cursor_png
encode_planner_frame = _encode_planner_frame
build_step_content = _build_step_content
text_only_content = _text_only_content
text_only_message = _text_only_message
fallback_summary = _fallback_summary
