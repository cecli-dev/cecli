"""Canonical types for decision endpoints.

A decision endpoint answers a small, non-autoregressive protocol: shared
evidence plus typed ``questions`` in, typed ``answers`` out. This module owns
the front-facing vocabulary - question builders, the canonical answer objects,
and dispatch into the dialect adapters that build requests and parse responses.

The front-facing question types are ``predicate`` (a yes/no probability),
``choice`` (pick one option from a described set) and ``score`` (rate against an
ordered rubric). The System One and Gemini dialects spell their yes/no type
``noul``; the OpenAI Decisions dialect spells it ``predicate``. Callers only ever
use ``predicate``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Union

#: Front-facing question types accepted by every dialect.
PREDICATE = "predicate"
CHOICE = "choice"
SCORE = "score"

QUESTION_TYPES = (PREDICATE, CHOICE, SCORE)

#: instructions/criteria accept plain strings or structured objects/arrays.
StructuredValue = Union[str, Dict[str, Any], List[Any]]


def predicate(
    instructions: StructuredValue,
    true: Optional[StructuredValue] = None,
    false: Optional[StructuredValue] = None,
) -> Dict[str, Any]:
    """Build a yes/no question returning the probability the answer is yes.

    The System One and Gemini dialects serialize this as ``type: noul``; the
    OpenAI Decisions dialect serializes it as ``type: predicate``.
    """
    question: Dict[str, Any] = {"type": PREDICATE, "instructions": instructions}

    if true is not None or false is not None:
        criteria: Dict[str, Any] = {}

        if true is not None:
            criteria["true"] = true

        if false is not None:
            criteria["false"] = false

        question["criteria"] = criteria

    return question


def choice(
    instructions: StructuredValue,
    criteria: Union[Mapping[str, Any], Iterable[str], None] = None,
) -> Dict[str, Any]:
    """Build a question that picks one option from ``criteria``.

    ``criteria`` maps each option to a rubric description; a bare iterable of
    option names is accepted and expanded to ``{option: None}``.
    """
    if criteria is None:
        options: Dict[str, Any] = {}
    elif isinstance(criteria, Mapping):
        options = dict(criteria)
    else:
        options = {str(name): None for name in criteria}

    return {"type": CHOICE, "instructions": instructions, "criteria": options}


def score(
    instructions: StructuredValue,
    criteria: Optional[List[StructuredValue]] = None,
) -> Dict[str, Any]:
    """Build a question that rates the state against ordered level rubrics."""
    if criteria is None:
        criteria = []

    return {"type": SCORE, "instructions": instructions, "criteria": list(criteria)}


@dataclass
class PredicateAnswer:
    """A yes/no answer expressed as a probability of yes (0.0 - 1.0)."""

    probability: float
    confidence: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def yes(self) -> bool:
        """Whether the answer favours "yes" at or above even odds."""
        return self.probability >= 0.5

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": PREDICATE,
            "predicate": self.probability,
            "probability": self.probability,
            "confidence": self.confidence,
            "yes": self.yes,
        }


@dataclass
class ChoiceAnswer:
    """The selected option plus the full probability distribution."""

    choice: str
    probabilities: Dict[str, float] = field(default_factory=dict)
    confidence: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": CHOICE,
            "choice": self.choice,
            "probabilities": dict(self.probabilities),
            "confidence": self.confidence,
        }


@dataclass
class ScoreAnswer:
    """A probability-weighted rating that can land between rubric levels."""

    score: float
    legend: Dict[str, str] = field(default_factory=dict)
    probabilities: Dict[str, float] = field(default_factory=dict)
    confidence: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def levels(self) -> List[str]:
        """Rubric descriptions ordered by level index."""
        return [self.legend[key] for key in sorted(self.legend, key=_level_sort_key)]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": SCORE,
            "score": self.score,
            "legend": dict(self.legend),
            "probabilities": dict(self.probabilities),
            "confidence": self.confidence,
        }


@dataclass
class RefusalAnswer:
    """An OpenAI Decisions refusal for one question."""

    reason: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"type": "refusal", "reason": self.reason}


#: Any parsed answer.
Answer = Union[PredicateAnswer, ChoiceAnswer, ScoreAnswer, RefusalAnswer]


@dataclass
class DecisionsResponse:
    """A full evaluation: one answer per question, keyed as provided."""

    answers: Dict[str, Answer] = field(default_factory=dict)
    model: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)

    def __getitem__(self, question_id: str) -> Answer:
        return self.answers[question_id]

    def __contains__(self, question_id: object) -> bool:
        return question_id in self.answers

    def get(self, question_id: str, default: Any = None) -> Any:
        return self.answers.get(question_id, default)

    def to_dict(self) -> Dict[str, Any]:
        """Return the response as plain nested dicts (JSON-safe)."""
        return {
            "model": self.model,
            "answers": {key: answer.to_dict() for key, answer in self.answers.items()},
            "usage": dict(self.usage),
        }


def build_payload(
    state: Any,
    questions: Mapping[str, Dict[str, Any]],
    model: Optional[str] = None,
    default_model: Optional[str] = None,
    api: Optional[str] = None,
    supports_images: bool = True,
) -> Dict[str, Any]:
    """Assemble the request body for the selected dialect."""
    from cecli.helpers.decisions.adapters import get_adapter

    adapter = get_adapter(api)
    model_name = model or default_model or adapter.default_model_name

    return adapter.build_payload(state, questions, model_name, supports_images=supports_images)


def parse_response(payload: Mapping[str, Any], api: Optional[str] = None) -> DecisionsResponse:
    """Convert a decoded JSON response body into a :class:`DecisionsResponse`."""
    from cecli.helpers.decisions.adapters import detect_adapter, get_adapter

    adapter = get_adapter(api) if api else detect_adapter(payload)

    return adapter.parse_response(payload)


def parse_response_body(payload: Mapping[str, Any]) -> DecisionsResponse:
    """Parse a response body using the canonical map/array answer rules."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"Decisions response must be an object, got {type(payload).__name__}")

    payload = _unwrap_envelope(payload)
    raw_answers = payload.get("answers") or {}

    if isinstance(raw_answers, list):
        answers = _parse_answer_list(raw_answers)
    else:
        answers = {str(key): parse_answer(value) for key, value in raw_answers.items()}

    return DecisionsResponse(
        answers=answers,
        model=str(payload.get("model") or ""),
        usage=_as_usage(payload.get("usage")),
        raw=dict(payload),
    )


def parse_answer(raw: Any) -> Answer:
    """Parse a single answer object by its ``type`` discriminator."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"Decisions answer must be an object, got {type(raw).__name__}")

    question_type = str(raw.get("type") or "")

    if question_type in (PREDICATE, "noul"):
        return PredicateAnswer(
            probability=_predicate_probability(raw),
            confidence=_as_float(raw.get("confidence")),
            raw=dict(raw),
        )

    if question_type == CHOICE:
        return ChoiceAnswer(
            choice=str(raw.get("choice") or ""),
            probabilities=_probabilities(raw.get("probabilities")),
            confidence=_as_float(raw.get("confidence")),
            raw=dict(raw),
        )

    if question_type == SCORE:
        return ScoreAnswer(
            score=_as_float(raw.get("score")),
            legend=_legend(raw),
            probabilities=_probabilities(raw.get("probabilities")),
            confidence=_as_float(raw.get("confidence")),
            raw=dict(raw),
        )

    if question_type == "refusal":
        return RefusalAnswer(reason=str(raw.get("reason") or ""), raw=dict(raw))

    raise ValueError(f"Unknown decisions answer type: {question_type!r}")


def _parse_answer_list(raw_answers: List[Any]) -> Dict[str, Answer]:
    """Parse the OpenAI Decisions ``answers`` array into an id-keyed map."""
    answers: Dict[str, Answer] = {}

    for index, raw_answer in enumerate(raw_answers):
        if not isinstance(raw_answer, Mapping):
            raise ValueError(f"Decisions answer must be an object, got {type(raw_answer).__name__}")

        question_id = raw_answer.get("name")

        if question_id is None:
            question_id = str(index)

        answers[str(question_id)] = parse_answer(raw_answer)

    return answers


def _unwrap_envelope(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Unwrap a ``data.result`` envelope used by some gateways."""
    if "answers" in payload:
        return payload

    data = payload.get("data")

    if isinstance(data, Mapping):
        result = data.get("result")

        if isinstance(result, Mapping):
            return result

        return data

    return payload


def _predicate_probability(raw: Mapping[str, Any]) -> float:
    """Read the yes probability from any dialect's predicate answer."""
    for key in ("probability", "predicate", "noul"):
        value = raw.get(key)

        if value is not None:
            return _as_float(value)

    return 0.0


def _legend(raw: Mapping[str, Any]) -> Dict[str, str]:
    """Recover a score legend from whichever field the dialect populated."""
    legend = raw.get("legend") or raw.get("levels") or {}

    if isinstance(legend, Mapping) and legend:
        return {str(key): str(value) for key, value in legend.items()}

    if isinstance(legend, list):
        return {str(index): str(item) for index, item in enumerate(legend)}

    probabilities = raw.get("probabilities")

    if isinstance(probabilities, list):
        recovered: Dict[str, str] = {}

        for index, item in enumerate(probabilities):
            if not isinstance(item, Mapping):
                continue

            label = item.get("label", item.get("description"))

            if label is None:
                continue

            key = item.get("value", index)
            recovered[str(key)] = str(label)

        return recovered

    return {}


def _probabilities(value: Any) -> Dict[str, float]:
    """Normalize a probability distribution given as a map or an entry list."""
    if isinstance(value, Mapping):
        return {str(key): _as_float(item) for key, item in value.items()}

    if not isinstance(value, list):
        return {}

    probabilities: Dict[str, float] = {}

    for item in value:
        if not isinstance(item, Mapping):
            continue

        key = item.get("value", item.get("label", item.get("name")))

        if key is None:
            continue

        probability = item.get("probability", item.get("prob"))

        probabilities[str(key)] = _as_float(probability)

    return probabilities


def _as_usage(value: Any) -> Dict[str, Any]:
    """Normalize a usage object, preserving nested details and float costs."""
    if not isinstance(value, Mapping):
        return {}

    usage: Dict[str, Any] = {}

    for key, item in value.items():
        if isinstance(item, Mapping):
            usage[str(key)] = dict(item)
        elif isinstance(item, list):
            usage[str(key)] = item
        elif isinstance(item, bool):
            usage[str(key)] = int(item)
        elif isinstance(item, (int, float)):
            usage[str(key)] = item
        else:
            try:
                usage[str(key)] = int(item or 0)
            except (TypeError, ValueError):
                usage[str(key)] = item

    return usage


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _level_sort_key(key: str) -> Any:
    try:
        return (0, int(key))
    except (TypeError, ValueError):
        return (1, key)
