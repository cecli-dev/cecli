"""Tests for the per-dialect decision adapters."""

import json

import pytest

from cecli.helpers import decisions
from cecli.helpers.decisions.adapters import (
    GEMINI,
    OPENAI,
    SYSTEM_ONE,
    GeminiAdapter,
    OpenAIAdapter,
    SystemOneAdapter,
    detect_adapter,
    get_adapter,
)
from cecli.helpers.decisions.adapters.common import normalize_usage

_ENV_NAMES = (
    "DECISIONS_API",
    "DECISIONS_API_BASE",
    "DECISIONS_API_KEY",
    "DECISIONS_MODEL",
    "SYSTEM_ONE_API_BASE",
    "SYSTEM_ONE_API_KEY",
    "SYSTEM_ONE_MODEL",
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "GEMINI_API_BASE",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "GOOGLE_API_KEY",
    "GOOGLE_GENAI_API_BASE",
)


@pytest.fixture(autouse=True)
def clean_config(monkeypatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    decisions.reset()
    yield
    decisions.reset()


def _gemini_body():
    return {
        "answers": {
            "is_damage": {"type": "noul", "noul": 0.97, "confidence": 0.97},
            "team": {
                "type": "choice",
                "choice": "billing",
                "probabilities": {"billing": 0.9, "other": 0.1},
                "confidence": 0.9,
            },
            "severity": {
                "type": "score",
                "score": 1.12,
                "legend": {"0": "Low", "1": "Medium", "2": "High"},
                "probabilities": {"0": 0.03, "1": 0.83, "2": 0.14},
                "confidence": 0.83,
            },
        },
        "usage": {
            "total_input_tokens": 324,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 324}],
            "total_output_tokens": 0,
            "total_tokens": 324,
        },
    }


def test_get_adapter_resolves_aliases():
    assert isinstance(get_adapter("jev"), SystemOneAdapter)
    assert isinstance(get_adapter("openai"), OpenAIAdapter)
    assert isinstance(get_adapter("google"), GeminiAdapter)
    assert isinstance(get_adapter(None), SystemOneAdapter)


def test_system_one_adapter_builds_state_and_noul_map():
    payload = get_adapter(SYSTEM_ONE).build_payload(
        "state", {"a": decisions.predicate("q?")}, "von-latest"
    )

    assert payload == {
        "state": "state",
        "model": "von-latest",
        "questions": {"a": {"type": "noul", "instructions": "q?"}},
    }


def test_openai_adapter_builds_input_and_questions_array():
    payload = get_adapter(OPENAI).build_payload(
        "state",
        {
            "a": decisions.predicate("q?"),
            "b": decisions.choice("pick", {"x": "X"}),
        },
        "gpt-6-luna",
    )

    assert payload["input"] == "state"
    assert payload["questions"] == [
        {"type": "predicate", "name": "a", "instructions": "q?"},
        {
            "type": "choice",
            "name": "b",
            "instructions": "pick",
            "choices": [{"value": "x", "description": "X"}],
        },
    ]


def test_gemini_adapter_builds_input_and_named_question_map():
    payload = get_adapter(GEMINI).build_payload(
        "state",
        {
            "a": decisions.predicate("q?", true="yes", false="no"),
            "b": decisions.choice("pick", {"x": "X", "y": None}),
            "c": decisions.score("rate", ["Low", "High"]),
        },
        "gemini-decision-1",
    )

    assert payload["input"] == "state"
    assert payload["questions"] == {
        "a": {
            "type": "noul",
            "instructions": "q?",
            "criteria": {"true_description": "yes", "false_description": "no"},
        },
        "b": {
            "type": "choice",
            "instructions": "pick",
            "criteria": {"x": "X", "y": ""},
        },
        "c": {
            "type": "score",
            "instructions": "rate",
            "criteria": ["Low", "High"],
        },
    }


def test_gemini_adapter_serializes_structured_state_as_json_text():
    payload = get_adapter(GEMINI).build_payload(
        {"ticket": "INC-1"}, {"a": decisions.predicate("q?")}, "gemini-decision-1"
    )

    assert json.loads(payload["input"]) == {"ticket": "INC-1"}


def test_gemini_adapter_passes_content_blocks_through():
    blocks = [
        {"type": "text", "text": "hello"},
        {"type": "image", "uri": "https://example.test/a.png", "mime_type": "image/png"},
    ]

    payload = get_adapter(GEMINI).build_payload(
        blocks, {"a": decisions.predicate("q?")}, "gemini-decision-1"
    )

    assert payload["input"] == blocks


def test_gemini_adapter_uses_x_goog_api_key_header():
    headers = get_adapter(GEMINI).build_headers("secret", {"x-trace": "1"})

    assert headers["x-goog-api-key"] == "secret"
    assert "Authorization" not in headers
    assert headers["x-trace"] == "1"


def test_gemini_config_defaults_and_endpoint():
    config = decisions.DecisionsConfig(api="gemini")

    assert config.api == GEMINI
    assert config.api_base == "https://generativelanguage.googleapis.com"
    assert config.endpoint_url == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert config.model_name == "gemini-decision-1"
    assert config.api_key_env == ["DECISIONS_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"]


def test_from_env_selects_gemini(monkeypatch):
    monkeypatch.setenv("DECISIONS_API", "gemini")
    monkeypatch.setenv("GEMINI_API_BASE", "https://gemini.test/v1beta")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-custom")

    config = decisions.DecisionsConfig.from_env()

    assert config.api == GEMINI
    assert config.endpoint_url == "https://gemini.test/v1beta/decisions"
    assert config.model_name == "gemini-custom"


def test_gemini_config_accepts_versioned_base():
    config = decisions.DecisionsConfig.from_dict(
        {"api": "gemini", "api_base": "https://generativelanguage.googleapis.com/v1beta"}
    )

    assert config.endpoint_url == "https://generativelanguage.googleapis.com/v1beta/decisions"


def test_gemini_response_parsing_and_usage_aliases():
    response = decisions.parse_response(_gemini_body(), api=GEMINI)
    damage = response["is_damage"]

    assert isinstance(damage, decisions.PredicateAnswer)
    assert damage.probability == 0.97
    assert damage.confidence == 0.97
    assert response["team"].choice == "billing"
    assert response["severity"].score == 1.12
    assert response.usage["input_tokens"] == 324
    assert response.usage["output_tokens"] == 0
    assert response.usage["total_input_tokens"] == 324


def test_response_dialect_autodetection():
    assert isinstance(detect_adapter(_gemini_body()), GeminiAdapter)
    assert isinstance(
        detect_adapter({"answers": [{"name": "a", "type": "predicate", "probability": 0.7}]}),
        OpenAIAdapter,
    )
    assert isinstance(
        detect_adapter({"answers": {"a": {"type": "noul", "noul": 0.7}}}),
        SystemOneAdapter,
    )


def test_openai_score_legend_is_recovered_from_probability_labels():
    body = {
        "answers": [
            {
                "name": "severity",
                "type": "score",
                "score": 0.01,
                "probabilities": [
                    {"value": 0, "label": "Cosmetic only", "probability": 0.99},
                    {"value": 1, "label": "Workaround available", "probability": 0.01},
                    {"value": 2, "label": "Fully blocked", "probability": 0.0},
                ],
                "confidence": 0.99,
            }
        ]
    }

    answer = decisions.parse_response(body)["severity"]

    assert answer.legend == {
        "0": "Cosmetic only",
        "1": "Workaround available",
        "2": "Fully blocked",
    }
    assert answer.levels == ["Cosmetic only", "Workaround available", "Fully blocked"]


def test_normalize_usage_keeps_existing_keys():
    usage = normalize_usage({"input_tokens": 1, "output_tokens": 2})

    assert usage == {"input_tokens": 1, "output_tokens": 2}


_IMAGE_DATA_URL = "data:image/png;base64,AAAA"
_JPEG_DATA_URL = "data:image/jpeg;base64,BBBB"
_REMOTE_IMAGE_URL = "https://example.test/photo.png"
_IMAGE_PART = {"type": "image_url", "image_url": {"url": _IMAGE_DATA_URL, "detail": "high"}}


def test_openai_adapter_translates_message_images():
    payload = get_adapter(OPENAI).build_payload(
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": "look"}, _IMAGE_PART],
                "media_file": "x.png",
                "media_kind": "image",
            }
        ],
        {"a": decisions.predicate("q?")},
        "gpt-6-luna",
    )

    assert payload["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "look"},
                {"type": "input_image", "image_url": _IMAGE_DATA_URL, "detail": "high"},
            ],
        }
    ]


def test_openai_adapter_translates_question_instruction_images():
    payload = get_adapter(OPENAI).build_payload(
        "state",
        {"a": decisions.predicate([{"type": "text", "text": "inspect"}, _IMAGE_PART])},
        "gpt-6-luna",
    )

    assert payload["questions"][0]["instructions"] == [
        {"type": "input_text", "text": "inspect"},
        {"type": "input_image", "image_url": _IMAGE_DATA_URL, "detail": "high"},
    ]


def test_openai_adapter_replaces_images_in_choice_descriptions():
    payload = get_adapter(OPENAI).build_payload(
        "state",
        {"a": decisions.choice("pick", {"x": [{"type": "text", "text": "see"}, _IMAGE_PART]})},
        "gpt-6-luna",
    )

    description = payload["questions"][0]["choices"][0]["description"]

    assert "[Unsupported image input: image/png data]" in description
    assert "AAAA" not in description


def test_openai_adapter_rejects_images_nested_in_structured_state():
    state = {"ticket": "INC-1", "attachment": _IMAGE_PART}

    with pytest.raises(ValueError, match="top level of state"):
        get_adapter(OPENAI).build_payload(state, {"a": decisions.predicate("q?")}, "gpt-6-luna")


def test_openai_adapter_rejects_images_when_disabled():
    with pytest.raises(ValueError, match="supports_images: true"):
        get_adapter(OPENAI).build_payload(
            "state",
            {"a": decisions.predicate([_IMAGE_PART])},
            "gpt-6-luna",
            supports_images=False,
        )


def test_gemini_adapter_translates_message_images():
    payload = get_adapter(GEMINI).build_payload(
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": "look"}, _IMAGE_PART],
            }
        ],
        {"a": decisions.predicate("q?")},
        "gemini-decision-1",
    )

    assert payload["input"] == [
        {"type": "text", "text": "user: look"},
        {"type": "image", "mime_type": "image/png", "data": "AAAA"},
    ]


def test_gemini_adapter_emits_remote_image_block():
    part = {
        "type": "image_url",
        "image_url": {"url": _REMOTE_IMAGE_URL, "mime_type": "image/png"},
    }
    payload = get_adapter(GEMINI).build_payload(
        part, {"a": decisions.predicate("q?")}, "gemini-decision-1"
    )

    assert payload["input"] == {
        "type": "image",
        "uri": _REMOTE_IMAGE_URL,
        "mime_type": "image/png",
    }


def test_gemini_adapter_rejects_images_nested_in_structured_state():
    state = {"ticket": "INC-1", "attachment": _IMAGE_PART}

    with pytest.raises(ValueError, match="top level of state"):
        get_adapter(GEMINI).build_payload(
            state, {"a": decisions.predicate("q?")}, "gemini-decision-1"
        )


def test_gemini_adapter_rejects_images_in_questions():
    with pytest.raises(ValueError, match="accept text only"):
        get_adapter(GEMINI).build_payload(
            "state",
            {"a": decisions.predicate([_IMAGE_PART])},
            "gemini-decision-1",
        )


def test_gemini_adapter_rejects_images_when_disabled():
    with pytest.raises(ValueError, match="supports_images: true"):
        get_adapter(GEMINI).build_payload(
            [_IMAGE_PART],
            {"a": decisions.predicate("q?")},
            "gemini-decision-1",
            supports_images=False,
        )


def test_system_one_adapter_collects_image_assets_and_headers():
    message = {
        "role": "user",
        "content": [{"type": "text", "text": "look"}, _IMAGE_PART],
        "image_file": "x.png",
    }
    question = decisions.predicate(
        "inspect",
        true=[
            {"type": "text", "text": "yes"},
            {"type": "image_url", "image_url": {"url": _JPEG_DATA_URL}},
        ],
    )

    payload = get_adapter(SYSTEM_ONE).build_payload([message], {"a": question}, "von-latest")

    ref = payload["state"][0]["content"][1]
    criteria_ref = payload["questions"]["a"]["criteria"]["true"][1]

    assert payload["assets"] == {
        ref: {"type": "image", "format": "png", "data_base64": "AAAA"},
        criteria_ref: {"type": "image", "format": "jpeg", "data_base64": "BBBB"},
    }
    assert payload["state"][0]["content"][0] == {"type": "text", "text": "look"}
    assert payload["state"][0]["image_file"] == "x.png"

    headers = get_adapter(SYSTEM_ONE).build_headers("secret", {}, payload)

    assert headers["TypeSafe-Danger-Zone-Images"] == "true"


def test_system_one_adapter_omits_empty_assets_and_header():
    payload = get_adapter(SYSTEM_ONE).build_payload(
        "state", {"a": decisions.predicate("q?")}, "von-latest"
    )

    assert "assets" not in payload
    assert "TypeSafe-Danger-Zone-Images" not in get_adapter(SYSTEM_ONE).build_headers(
        "secret", {}, payload
    )


def test_system_one_adapter_falls_back_for_unusable_images():
    state = [
        {"type": "image_url", "image_url": {"url": _REMOTE_IMAGE_URL}},
        {"type": "image_url", "image_url": {"url": "data:image/gif;base64,CCCC"}},
    ]
    payload = get_adapter(SYSTEM_ONE).build_payload(
        state, {"a": decisions.predicate("q?")}, "von-latest"
    )

    assert payload["state"] == [
        f"[Unsupported image input: {_REMOTE_IMAGE_URL}]",
        "[Unsupported image input: image/gif data]",
    ]
    assert "assets" not in payload


def test_system_one_adapter_rejects_images_when_disabled():
    with pytest.raises(ValueError, match="supports_images: true"):
        get_adapter(SYSTEM_ONE).build_payload(
            [_IMAGE_PART],
            {"a": decisions.predicate("q?")},
            "von-latest",
            supports_images=False,
        )


def test_supports_images_config_defaults_and_aliases():
    assert decisions.DecisionsConfig().supports_images is True
    assert decisions.DecisionsConfig(supports_images="no").supports_images is False
    assert decisions.DecisionsConfig.from_dict({"supports_images": False}).supports_images is False
    assert decisions.DecisionsConfig.from_dict({"supports_vision": "1"}).supports_images is True
    assert decisions.DecisionsConfig.from_dict({"supports-images": "0"}).supports_images is False
