"""Transformations shared by more than one decision adapter."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional

from cecli.helpers.decisions.types import CHOICE, PREDICATE, SCORE
from cecli.helpers.llms.media import media_ref

from .base import GEMINI, OPENAI, SYSTEM_ONE
from .media import (
    contains_image,
    ensure_images_allowed,
    gemini_image_block,
    image_ref,
    media_placeholder,
    openai_image_part,
)

_CANONICAL_TYPES = {"noul": PREDICATE}

#: Gemini content block types accepted in the ``input`` field.
_GEMINI_BLOCK_TYPES = frozenset({"text", "image", "audio", "video", "document"})

_MESSAGE_ROLES = frozenset({"user", "assistant", "system", "developer", "tool"})

_CONTENT_PART_TYPES = frozenset(
    {
        "text",
        "input_text",
        "output_text",
        "image",
        "input_image",
        "image_url",
        "input_json",
        "input_audio",
        "input_file",
        "file",
        "audio_url",
        "video_url",
        "file_url",
        "refusal",
    }
)

_OPENAI_DECISION_ITEM_TYPES = frozenset(
    {"function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output"}
)


def canonical_type(value: Any) -> str:
    """Return the canonical front-facing name for a question/answer type."""
    question_type = str(value or "")

    return _CANONICAL_TYPES.get(question_type, question_type)


def openai_question(
    question_id: str,
    question: Mapping[str, Any],
    supports_images: bool = True,
) -> Dict[str, Any]:
    """Translate one canonical question to the OpenAI Decisions wire format."""
    question_type = canonical_type(question.get("type"))
    wire: Dict[str, Any] = {"type": question_type, "name": question_id}

    if "instructions" in question:
        wire["instructions"] = _openai_instructions(question["instructions"], supports_images)

    criteria = question.get("criteria")

    if question_type == CHOICE and isinstance(criteria, Mapping):
        wire["choices"] = [
            _openai_choice(value, _openai_description(description))
            for value, description in criteria.items()
        ]
    elif question_type == SCORE:
        wire["levels"] = [_openai_level(item) for item in criteria or []]
    elif question_type == PREDICATE and isinstance(criteria, Mapping):
        # OpenAI predicates have no true/false criteria field, so fold any
        # descriptions into the instructions to keep them visible to the model.
        wire["instructions"] = _predicate_with_criteria(
            wire.get("instructions"), criteria, supports_images
        )

    for key, value in question.items():
        if key in ("type", "instructions", "criteria"):
            continue

        wire[key] = value

    return wire


def openai_input(state: Any, supports_images: bool = True) -> Any:
    """Return *state* in a shape the OpenAI Decisions ``input`` field accepts."""
    ensure_images_allowed(state, supports_images, "OpenAI")

    if isinstance(state, str):
        return state

    if isinstance(state, Mapping):
        if _is_message(state):
            return _openai_message_items(state, supports_images)

        if image_ref(state) is not None or _is_content_part(state):
            return [
                {
                    "type": "message",
                    "role": "user",
                    "content": _openai_content_parts([state], "user", supports_images),
                }
            ]

        _raise_nested_image_error(state, "OpenAI")
        return json.dumps(state, ensure_ascii=False)

    if isinstance(state, list):
        if not state:
            return state

        if all(_is_message(item) for item in state):
            items: List[Dict[str, Any]] = []

            for message in state:
                items.extend(_openai_message_items(message, supports_images))

            return items

        if all(_is_decision_item(item) for item in state):
            return list(state)

        if all(_is_message(item) or _is_decision_item(item) for item in state):
            items = []

            for item in state:
                if _is_message(item):
                    items.extend(_openai_message_items(item, supports_images))
                else:
                    items.append(item)

            return items

        if all(_is_content_part(item) for item in state):
            return [
                {
                    "type": "message",
                    "role": "user",
                    "content": _openai_content_parts(state, "user", supports_images),
                }
            ]

        _raise_nested_image_error(state, "OpenAI")
        return json.dumps(state, ensure_ascii=False)

    return json.dumps(state, ensure_ascii=False)


def gemini_question(
    question_id: str,
    question: Mapping[str, Any],
    supports_images: bool = True,
) -> Dict[str, Any]:
    """Translate one canonical question to the Gemini Decisions wire format."""
    if contains_image(question):
        raise ValueError("Gemini Decisions questions accept text only; pass images in state.")

    question_type = canonical_type(question.get("type"))
    wire_type = "noul" if question_type == PREDICATE else question_type
    wire: Dict[str, Any] = {"type": wire_type}

    if "instructions" in question:
        wire["instructions"] = question["instructions"]

    criteria = question.get("criteria")

    if question_type == PREDICATE and isinstance(criteria, Mapping):
        descriptions = _gemini_predicate_criteria(criteria)

        if descriptions:
            wire["criteria"] = descriptions
    elif question_type == CHOICE and isinstance(criteria, Mapping):
        wire["criteria"] = {
            str(option): _gemini_text(description) for option, description in criteria.items()
        }
    elif question_type == SCORE:
        wire["criteria"] = [_gemini_text(level) for level in criteria or []]

    for key, value in question.items():
        if key in ("type", "instructions", "criteria"):
            continue

        wire[key] = value

    return wire


def gemini_input(state: Any, supports_images: bool = True) -> Any:
    """Return *state* in a shape the Gemini Decisions ``input`` field accepts.

    Strings, content blocks and message lists are translated; other structured
    state is serialized to JSON text, which is how the Gemini docs carry plain
    data.
    """
    ensure_images_allowed(state, supports_images, "Gemini")

    if isinstance(state, str):
        return state

    if isinstance(state, Mapping):
        if _is_message(state):
            return _gemini_input_value(_gemini_message_blocks(state, supports_images))

        if _is_gemini_block(state) or image_ref(state) is not None or _is_content_part(state):
            return _gemini_input_value(_gemini_items([state], supports_images))

        _raise_nested_image_error(state, "Gemini")
        return json.dumps(state, ensure_ascii=False)

    if isinstance(state, list):
        if state and all(_is_gemini_content_item(item) for item in state):
            return _gemini_items(state, supports_images)

        _raise_nested_image_error(state, "Gemini")
        return json.dumps(state, ensure_ascii=False)

    return json.dumps(state, ensure_ascii=False)


def normalize_usage(usage: Mapping[str, Any]) -> Dict[str, Any]:
    """Add canonical token aliases while preserving dialect-specific fields."""
    normalized = dict(usage) if isinstance(usage, Mapping) else {}

    if "input_tokens" not in normalized:
        for key in ("total_input_tokens", "prompt_tokens"):
            if key in normalized:
                normalized["input_tokens"] = normalized[key]
                break

    if "output_tokens" not in normalized:
        for key in ("total_output_tokens", "completion_tokens"):
            if key in normalized:
                normalized["output_tokens"] = normalized[key]
                break

    return normalized


def detect_api(payload: Mapping[str, Any]) -> str:
    """Guess the dialect behind a response body."""
    answers = payload.get("answers")

    if isinstance(answers, list):
        return OPENAI

    usage = payload.get("usage")

    if isinstance(usage, Mapping):
        if "input_tokens_by_modality" in usage or "total_input_tokens" in usage:
            return GEMINI

    return SYSTEM_ONE


def _is_gemini_block(value: Any) -> bool:
    """Return whether *value* looks like one Gemini content block."""
    return isinstance(value, Mapping) and value.get("type") in _GEMINI_BLOCK_TYPES


def _gemini_predicate_criteria(criteria: Mapping[str, Any]) -> Dict[str, Any]:
    """Map canonical yes/no criteria to Gemini's description keys."""
    aliases = {
        "true": "true_description",
        "false": "false_description",
        "true_description": "true_description",
        "false_description": "false_description",
    }
    descriptions: Dict[str, Any] = {}

    for key, value in criteria.items():
        target = aliases.get(str(key))

        if target is None or value is None:
            continue

        descriptions[target] = _gemini_text(value)

    return descriptions


def _gemini_text(value: Any) -> str:
    """Return a Gemini criteria description as text."""
    if isinstance(value, str):
        return value

    if value is None:
        return ""

    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)

    return str(value)


def _openai_choice(value: Any, description: Any) -> Dict[str, Any]:
    """Build one OpenAI choice entry."""
    choice: Dict[str, Any] = {"value": value}

    if description is not None:
        choice["description"] = description

    return choice


def _openai_level(item: Any) -> Dict[str, Any]:
    """Build one OpenAI score level entry."""
    if isinstance(item, Mapping):
        wire = dict(item)

        for key in ("label", "description"):
            if key in wire:
                wire[key] = _openai_description(wire[key])

        return wire

    return {"label": _openai_description(item)}


def _predicate_with_criteria(
    instructions: Any,
    criteria: Mapping[str, Any],
    supports_images: bool = True,
) -> Any:
    """Fold predicate criteria into OpenAI instructions."""
    if not criteria:
        return instructions

    if isinstance(instructions, str) and not contains_image(criteria):
        details = "; ".join(f"{key}: {value}" for key, value in criteria.items() if value)

        return f"{instructions}\n{details}" if details else instructions

    parts = _openai_instruction_parts(instructions, supports_images)

    for key, value in criteria.items():
        if not value:
            continue

        parts.append({"type": "input_text", "text": f"\n{key}: "})
        parts.extend(_openai_instruction_parts(value, supports_images))

    return parts


def _raise_nested_image_error(value: Any, dialect: str) -> None:
    """Raise when images sit inside state a dialect serializes as JSON text."""
    if contains_image(value):
        raise ValueError(
            f"{dialect} Decisions only accept images at the top level of state "
            "or inside root messages."
        )


def _is_message(value: Any) -> bool:
    """Return whether *value* looks like a chat message dictionary."""
    return (
        isinstance(value, Mapping)
        and value.get("role") in _MESSAGE_ROLES
        and ("content" in value or "tool_calls" in value)
    )


def _is_decision_item(value: Any) -> bool:
    """Return whether *value* is an OpenAI Decisions tool item."""
    return isinstance(value, Mapping) and value.get("type") in _OPENAI_DECISION_ITEM_TYPES


def _is_content_part(value: Any) -> bool:
    """Return whether *value* looks like one content part."""
    if not isinstance(value, Mapping):
        return False

    if value.get("type") in _CONTENT_PART_TYPES:
        return True

    return any(key in value for key in ("image_url", "audio_url", "video_url", "file_url"))


def _openai_description(value: Any) -> Any:
    """Return *value*, replacing any media with text placeholders."""
    if not contains_image(value):
        return value

    converted = _text_with_media_placeholders(value)

    if isinstance(converted, str):
        return converted

    return json.dumps(converted, ensure_ascii=False)


def _text_with_media_placeholders(value: Any) -> Any:
    """Recursively replace media parts in *value* with text placeholders."""
    ref = image_ref(value)

    if ref is not None:
        return media_placeholder(value, ref)

    if isinstance(value, Mapping):
        media = media_ref(value)

        if media is not None:
            return media_placeholder(value, media)

        return {key: _text_with_media_placeholders(item) for key, item in value.items()}

    if isinstance(value, list):
        return [_text_with_media_placeholders(item) for item in value]

    return value


def _openai_instructions(
    value: Any,
    supports_images: bool,
) -> Any:
    """Translate canonical question instructions to OpenAI's wire shape."""
    ensure_images_allowed(value, supports_images, "OpenAI")

    if isinstance(value, Mapping) and _is_content_part(value):
        return _openai_question_parts([value], supports_images)

    if isinstance(value, list) and value and all(_is_content_part(item) for item in value):
        return _openai_question_parts(value, supports_images)

    _raise_nested_image_error(value, "OpenAI")
    return value


def _openai_question_parts(parts: List[Any], supports_images: bool) -> List[Dict[str, Any]]:
    """Translate question content parts to OpenAI Decisions parts."""
    out: List[Dict[str, Any]] = []

    for part in parts:
        if isinstance(part, str):
            out.append({"type": "input_text", "text": part})
            continue

        if not isinstance(part, Mapping):
            out.append({"type": "input_text", "text": json.dumps(part, ensure_ascii=False)})
            continue

        ref = image_ref(part)

        if ref is not None:
            ensure_images_allowed(part, supports_images, "OpenAI")
            image = openai_image_part(ref) if supports_images else None

            if image is not None:
                out.append(image)
            else:
                out.append({"type": "input_text", "text": media_placeholder(part, ref)})

            continue

        media = media_ref(part)

        if media is not None:
            out.append({"type": "input_text", "text": media_placeholder(part, media)})
            continue

        part_type = part.get("type")

        if part_type in ("text", "input_text") and isinstance(part.get("text"), str):
            out.append({"type": "input_text", "text": part["text"]})
            continue

        if part_type == "input_json" and "data" in part:
            out.append({"type": "input_json", "data": part["data"]})
            continue

        out.append({"type": "input_text", "text": json.dumps(part, ensure_ascii=False)})

    return out


def _openai_instruction_parts(value: Any, supports_images: bool) -> List[Dict[str, Any]]:
    """Translate one instruction or criteria value into OpenAI parts."""
    if isinstance(value, str):
        return [{"type": "input_text", "text": value}]

    if isinstance(value, Mapping) and _is_content_part(value):
        return _openai_question_parts([value], supports_images)

    if isinstance(value, list):
        return _openai_question_parts(value, supports_images)

    return [{"type": "input_text", "text": json.dumps(value, ensure_ascii=False)}]


def _openai_content(content: Any, role: str, supports_images: bool) -> Any:
    """Translate one message content value for OpenAI Decisions."""
    if content is None:
        return ""

    if isinstance(content, str):
        return content

    if isinstance(content, Mapping):
        content = [content]

    if isinstance(content, list):
        return _openai_content_parts(content, role, supports_images)

    return json.dumps(content, ensure_ascii=False)


def _openai_content_parts(
    parts: List[Any],
    role: str,
    supports_images: bool,
) -> List[Dict[str, Any]]:
    """Translate message content parts for an OpenAI Decisions message role."""
    out: List[Dict[str, Any]] = []

    for part in parts:
        if isinstance(part, str):
            out.append(_openai_text_part(role, part))
            continue

        if not isinstance(part, Mapping):
            out.append(_openai_text_part(role, json.dumps(part, ensure_ascii=False)))
            continue

        ref = image_ref(part)

        if ref is not None:
            ensure_images_allowed(part, supports_images, "OpenAI")

            if role in ("user", "tool"):
                image = openai_image_part(ref) if supports_images else None

                if image is not None:
                    out.append(image)
                    continue

            out.append(_openai_text_part(role, media_placeholder(part, ref)))
            continue

        media = media_ref(part)

        if media is not None:
            out.append(_openai_text_part(role, media_placeholder(part, media)))
            continue

        part_type = part.get("type")

        if part_type in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
            out.append(_openai_text_part(role, part["text"]))
            continue

        if part_type == "input_json" and "data" in part:
            if role == "user":
                out.append({"type": "input_json", "data": part["data"]})
            else:
                out.append(_openai_text_part(role, json.dumps(part["data"], ensure_ascii=False)))

            continue

        if role == "assistant" and part_type == "refusal" and isinstance(part.get("refusal"), str):
            out.append({"type": "refusal", "refusal": part["refusal"]})
            continue

        out.append(_openai_text_part(role, json.dumps(part, ensure_ascii=False)))

    return out


def _openai_text_part(role: str, text: str) -> Dict[str, Any]:
    """Build one text part matching the OpenAI Decisions message role."""
    part_type = "output_text" if role == "assistant" else "input_text"

    return {"type": part_type, "text": text}


def _openai_message_items(
    message: Mapping[str, Any], supports_images: bool
) -> List[Dict[str, Any]]:
    """Translate one canonical message into OpenAI Decisions input items."""
    role = str(message.get("role") or "user").lower()
    content = message.get("content")

    if role == "tool":
        call_id = message.get("tool_call_id")

        if not call_id:
            role = "user"
        else:
            output = _openai_content(content, "tool", supports_images)

            return [
                {
                    "type": "function_call_output",
                    "call_id": str(call_id),
                    "output": output,
                }
            ]

    if role not in ("user", "developer", "system", "assistant"):
        role = "user"

    items: List[Dict[str, Any]] = []
    tool_calls = message.get("tool_calls") or []
    content_out = _openai_content(content, role, supports_images)

    if role == "assistant":
        if content_out not in (None, "", []) or not tool_calls:
            items.append(
                {
                    "type": "message",
                    "role": role,
                    "content": content_out if content_out is not None else "",
                }
            )

        for call in tool_calls:
            call_item = _openai_function_call(call)

            if call_item is not None:
                items.append(call_item)

        return items

    items.append(
        {
            "type": "message",
            "role": role,
            "content": content_out if content_out is not None else "",
        }
    )

    return items


def _openai_function_call(call: Any) -> Optional[Dict[str, Any]]:
    """Translate one assistant tool call into an OpenAI Decisions function call."""
    if not isinstance(call, Mapping):
        return None

    call_id = call.get("id") or call.get("call_id")
    function = call.get("function")

    if not isinstance(function, Mapping):
        function = {}

    name = function.get("name") or call.get("name")
    arguments = function.get("arguments")

    if arguments is None:
        arguments = call.get("arguments", "")

    if isinstance(arguments, (dict, list)):
        arguments = json.dumps(arguments, ensure_ascii=False)

    if not call_id or not name:
        return None

    return {
        "type": "function_call",
        "call_id": str(call_id),
        "name": str(name),
        "arguments": str(arguments),
    }


def _gemini_input_value(blocks: List[Dict[str, Any]]) -> Any:
    """Return a single block or a block list accepted by Gemini ``input``."""
    if len(blocks) == 1:
        return blocks[0]

    return blocks


def _is_gemini_content_item(value: Any) -> bool:
    """Return whether *value* can appear in a Gemini Decisions root state list."""
    if isinstance(value, str):
        return True

    if _is_message(value) or _is_gemini_block(value):
        return True

    return isinstance(value, Mapping) and (image_ref(value) is not None or _is_content_part(value))


def _gemini_items(items: List[Any], supports_images: bool) -> List[Dict[str, Any]]:
    """Translate a root state list into Gemini content blocks."""
    blocks: List[Dict[str, Any]] = []

    for item in items:
        blocks.extend(_gemini_item(item, supports_images))

    return blocks


def _gemini_item(item: Any, supports_images: bool) -> List[Dict[str, Any]]:
    """Translate one root state item into Gemini content blocks."""
    if isinstance(item, str):
        return [{"type": "text", "text": item}]

    if isinstance(item, Mapping) and _is_message(item):
        return _gemini_message_blocks(item, supports_images)

    if isinstance(item, Mapping) and _is_gemini_block(item):
        if item.get("type") == "image":
            ensure_images_allowed(item, supports_images, "Gemini")

        return [item]

    if isinstance(item, Mapping):
        ref = image_ref(item)

        if ref is not None:
            ensure_images_allowed(item, supports_images, "Gemini")
            block = gemini_image_block(ref) if supports_images else None

            if block is not None:
                return [block]

            return [{"type": "text", "text": media_placeholder(item, ref)}]

        media = media_ref(item)

        if media is not None:
            return [{"type": "text", "text": media_placeholder(item, media)}]

        part_type = item.get("type")

        if part_type in ("text", "input_text") and isinstance(item.get("text"), str):
            return [{"type": "text", "text": item["text"]}]

        _raise_nested_image_error(item, "Gemini")
        return [{"type": "text", "text": json.dumps(item, ensure_ascii=False)}]

    return [{"type": "text", "text": json.dumps(item, ensure_ascii=False)}]


def _gemini_message_blocks(
    message: Mapping[str, Any],
    supports_images: bool,
) -> List[Dict[str, Any]]:
    """Flatten one chat message into role-prefixed Gemini content blocks."""
    role = str(message.get("role") or "user")
    content = message.get("content")

    if isinstance(content, str):
        return [{"type": "text", "text": f"{role}: {content}"}]

    if isinstance(content, list):
        blocks: List[Dict[str, Any]] = []
        first_text = True

        for part in content:
            if isinstance(part, str):
                text = f"{role}: {part}" if first_text else part
                first_text = False
                blocks.append({"type": "text", "text": text})
                continue

            if (
                isinstance(part, Mapping)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text = f"{role}: {part['text']}" if first_text else part["text"]
                first_text = False
                blocks.append({"type": "text", "text": text})
                continue

            blocks.extend(_gemini_item(part, supports_images))

        return blocks

    if message.get("tool_calls"):
        return [
            {
                "type": "text",
                "text": f"{role}: {json.dumps(message['tool_calls'], ensure_ascii=False)}",
            }
        ]

    return []
