"""Transformations shared by more than one decision adapter."""

from __future__ import annotations

import json
from typing import Any, Dict, Mapping

from cecli.helpers.decisions.types import CHOICE, PREDICATE, SCORE

from .base import GEMINI, OPENAI, SYSTEM_ONE

_CANONICAL_TYPES = {"noul": PREDICATE}

#: Gemini content block types accepted in the ``input`` field.
_GEMINI_BLOCK_TYPES = frozenset({"text", "image", "audio", "video", "document"})


def canonical_type(value: Any) -> str:
    """Return the canonical front-facing name for a question/answer type."""
    question_type = str(value or "")

    return _CANONICAL_TYPES.get(question_type, question_type)


def openai_question(question_id: str, question: Mapping[str, Any]) -> Dict[str, Any]:
    """Translate one canonical question to the OpenAI Decisions wire format."""
    question_type = canonical_type(question.get("type"))
    wire: Dict[str, Any] = {"type": question_type, "name": question_id}

    if "instructions" in question:
        wire["instructions"] = question["instructions"]

    criteria = question.get("criteria")

    if question_type == CHOICE and isinstance(criteria, Mapping):
        wire["choices"] = [
            _openai_choice(value, description) for value, description in criteria.items()
        ]
    elif question_type == SCORE:
        wire["levels"] = [_openai_level(item) for item in criteria or []]
    elif question_type == PREDICATE and isinstance(criteria, Mapping):
        # OpenAI predicates have no true/false criteria field, so fold any
        # descriptions into the instructions to keep them visible to the model.
        wire["instructions"] = _predicate_with_criteria(wire.get("instructions"), criteria)

    for key, value in question.items():
        if key in ("type", "instructions", "criteria"):
            continue

        wire[key] = value

    return wire


def openai_input(state: Any) -> Any:
    """Return *state* in a shape the OpenAI Decisions ``input`` field accepts."""
    if isinstance(state, (str, list)):
        return state

    return json.dumps(state, ensure_ascii=False)


def gemini_question(question_id: str, question: Mapping[str, Any]) -> Dict[str, Any]:
    """Translate one canonical question to the Gemini Decisions wire format."""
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


def gemini_input(state: Any) -> Any:
    """Return *state* in a shape the Gemini Decisions ``input`` field accepts.

    Strings and content blocks pass through; structured state is serialized to
    JSON text, which is how the Gemini docs carry plain data.
    """
    if isinstance(state, str):
        return state

    if _is_gemini_block(state):
        return state

    if isinstance(state, list) and state and all(_is_gemini_block(item) for item in state):
        return state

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
        return dict(item)

    return {"label": item}


def _predicate_with_criteria(instructions: Any, criteria: Mapping[str, Any]) -> Any:
    """Fold predicate criteria into OpenAI instructions."""
    if not criteria:
        return instructions

    if isinstance(instructions, str):
        details = "; ".join(f"{key}: {value}" for key, value in criteria.items() if value)

        return f"{instructions}\n{details}" if details else instructions

    return instructions
