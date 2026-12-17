"""Tests for the decisions helper: endpoint config, both wire dialects, parsing."""

import json
import os
import tempfile

import pytest
import yaml

from cecli.args import get_parser
from cecli.helpers import config_utils, decisions
from cecli.hooks.helpers import HookHelpers
from cecli.main import convert_yaml_to_json_string

_ENV_NAMES = (
    "DECISIONS_API",
    "DECISIONS_API_BASE",
    "DECISIONS_API_KEY",
    "DECISIONS_MODEL",
    "SYSTEM_ONE_API",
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


@pytest.fixture
def transport(monkeypatch):
    """Capture request payloads and reply with a canned response body."""

    class Stub:
        def __init__(self):
            self.payloads = []
            self.responses = []

        def reply(self, body):
            self.responses.append(body)

        async def _post(self, payload):
            self.payloads.append(payload)

            if self.responses:
                return self.responses.pop(0)

            raise AssertionError("no canned response queued")

    stub = Stub()
    monkeypatch.setattr(decisions.DecisionsClient, "_post", stub._post)

    return stub


def _predicate_body(question_id="q"):
    return {
        "model": "von-1.3.0",
        "answers": {question_id: {"type": "noul", "noul": 0.95}},
        "usage": {"input_tokens": 296, "output_tokens": 20},
    }


def _openai_predicate_body(question_id="judgment"):
    return {
        "model": "gpt-6-luna",
        "answers": [{"name": question_id, "type": "predicate", "probability": 0.95}],
        "usage": {"input_tokens": 296, "output_tokens": 0},
    }


def _choice_body(question_id="decision"):
    return {
        "model": "von-1.3.0",
        "answers": {
            question_id: {
                "type": "choice",
                "choice": "billing",
                "probabilities": {"billing": 0.88, "technical": 0.12},
                "confidence": 0.81,
            }
        },
        "usage": {"input_tokens": 318, "output_tokens": 34},
    }


def _openai_choice_body(question_id="decision"):
    return {
        "model": "gpt-6-luna",
        "answers": [
            {
                "name": question_id,
                "type": "choice",
                "choice": "billing",
                "probabilities": [
                    {"value": "billing", "probability": 0.88},
                    {"value": "technical", "probability": 0.12},
                ],
                "confidence": 0.81,
            }
        ],
        "usage": {"input_tokens": 318, "output_tokens": 0},
    }


def _gemini_body(question_id="judgment"):
    return {
        "answers": {
            question_id: {"type": "noul", "noul": 0.97, "confidence": 0.97},
        },
        "usage": {
            "total_input_tokens": 324,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 324}],
            "total_output_tokens": 0,
            "total_tokens": 324,
        },
    }


def _score_body(question_id="rating"):
    return {
        "model": "von-1.3.0",
        "answers": {
            question_id: {
                "type": "score",
                "score": 1.05,
                "legend": {"0": "Calm", "1": "Frustrated", "2": "Very angry"},
                "probabilities": {"0": 0.0, "1": 0.95, "2": 0.05},
                "confidence": 0.92,
            }
        },
        "usage": {"input_tokens": 304, "output_tokens": 18},
    }


def _openai_score_body(question_id="rating"):
    return {
        "model": "gpt-6-luna",
        "answers": [
            {
                "name": question_id,
                "type": "score",
                "score": 1.05,
                "levels": ["Calm", "Frustrated", "Very angry"],
                "probabilities": [
                    {"value": "0", "probability": 0.0},
                    {"value": "1", "probability": 0.95},
                    {"value": "2", "probability": 0.05},
                ],
                "confidence": 0.92,
            }
        ],
        "usage": {"input_tokens": 304, "output_tokens": 0},
    }


class Coder:
    """Minimal coder stand-in for the hook helper."""


# --------------------------------------------------------------------------
# endpoint configuration


def test_default_endpoint_is_local_system_one():
    config = decisions.DecisionsConfig()

    assert config.api == decisions.SYSTEM_ONE
    assert config.api_base == "http://127.0.0.1:8000"
    assert config.endpoint_url == "http://127.0.0.1:8000/v1/systemone"
    assert config.api_key_env == ["DECISIONS_API_KEY", "SYSTEM_ONE_API_KEY"]


def test_openai_dialect_uses_openai_defaults():
    config = decisions.DecisionsConfig(api="openai")

    assert config.api == decisions.OPENAI
    assert config.endpoint_url == "https://api.openai.com/v1/decisions"
    assert config.model_name == "gpt-6-luna"
    assert config.api_key_env == ["DECISIONS_API_KEY", "OPENAI_API_KEY"]


def test_from_env_reads_system_one_vars(monkeypatch):
    monkeypatch.setenv("SYSTEM_ONE_API_BASE", "http://decide.internal:9000")
    monkeypatch.setenv("SYSTEM_ONE_MODEL", "von-1.3.0")
    monkeypatch.setenv("VON_BASE_URL", "http://should-be-ignored:1")

    config = decisions.DecisionsConfig.from_env()

    assert config.api == decisions.SYSTEM_ONE
    assert config.api_base == "http://decide.internal:9000"
    assert config.model_name == "von-1.3.0"


def test_from_env_selects_openai_dialect(monkeypatch):
    monkeypatch.setenv("DECISIONS_API", "openai")
    monkeypatch.setenv("OPENAI_API_BASE", "https://gateway.test/v1")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-custom")

    config = decisions.DecisionsConfig.from_env()

    assert config.api == decisions.OPENAI
    assert config.api_base == "https://gateway.test/v1"
    assert config.endpoint_url == "https://gateway.test/v1/decisions"
    assert config.model_name == "gpt-custom"


def test_from_dict_reads_documented_keys():
    config = decisions.DecisionsConfig.from_dict(
        {
            "api": "system_one",
            "api_base": "http://127.0.0.1:8000/",
            "api_key_env": ["LITELLM_API_KEY"],
            "model_name": "von-latest",
            "extra_headers": {"optional": "a", "optional2": "b"},
        }
    )

    assert config.api_base == "http://127.0.0.1:8000"
    assert config.api_key_env == ["LITELLM_API_KEY"]
    assert config.model_name == "von-latest"
    assert config.extra_headers == {"optional": "a", "optional2": "b"}


def test_from_dict_accepts_key_spelling_variants():
    config = decisions.DecisionsConfig.from_dict(
        {"api": "jev", "api-base": "http://h:1/v1", "model": "m-1", "headers": {"x-a": "1"}}
    )

    assert config.api == decisions.SYSTEM_ONE
    assert config.endpoint_url == "http://h:1/v1/systemone"
    assert config.model_name == "m-1"
    assert config.extra_headers == {"x-a": "1"}


def test_from_dict_accepts_openai_api_names():
    for name in ("openai", "openai-decisions", "decisions"):
        config = decisions.DecisionsConfig.from_dict(
            {"api": name, "api_base": "https://api.openai.com/v1"}
        )

        assert config.api == decisions.OPENAI
        assert config.endpoint_url == "https://api.openai.com/v1/decisions"


def test_unknown_api_is_rejected():
    with pytest.raises(ValueError, match="Unknown decisions api"):
        decisions.DecisionsConfig.from_dict({"api": "wizard"})


def test_string_api_key_env_is_promoted_to_list():
    config = decisions.DecisionsConfig.from_dict({"api_key_env": "MY_KEY"})

    assert config.api_key_env == ["MY_KEY"]


def test_api_key_and_headers_are_assembled(monkeypatch):
    config = decisions.DecisionsConfig.from_dict({"extra_headers": {"x-trace": "1"}})

    assert "Authorization" not in config.build_headers()
    assert config.build_headers()["x-trace"] == "1"

    monkeypatch.setenv("SYSTEM_ONE_API_KEY", "secret")

    assert config.build_headers()["Authorization"] == "Bearer secret"


def test_configured_key_env_names_are_the_only_ones_probed(monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "lit")
    monkeypatch.setenv("SYSTEM_ONE_API_KEY", "one")

    config = decisions.DecisionsConfig.from_dict({"api_key_env": ["LITELLM_API_KEY"]})

    assert config.resolve_api_key() == "lit"
    assert decisions.DecisionsConfig.from_env().resolve_api_key() == "one"


def test_configure_installs_and_reset_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("SYSTEM_ONE_API_BASE", "http://env-host:8000")

    assert not decisions.is_configured()
    assert decisions.get_config().api_base == "http://env-host:8000"

    assert decisions.configure({"api_base": "http://cli-host:8000"}) is not None
    assert decisions.get_config().api_base == "http://cli-host:8000"

    # An empty payload (the {} a config-file merge can leave behind) is a no-op.
    assert decisions.configure({}) is None
    assert decisions.get_config().api_base == "http://cli-host:8000"

    decisions.reset()

    assert decisions.get_config().api_base == "http://env-host:8000"


# --------------------------------------------------------------------------
# wire format: questions


def test_predicate_question_shape():
    assert decisions.predicate("Is this urgent?") == {
        "type": "predicate",
        "instructions": "Is this urgent?",
    }


def test_predicate_question_with_criteria():
    question = decisions.predicate("Is this urgent?", true="Time sensitive", false="No urgency")

    assert question["criteria"] == {"true": "Time sensitive", "false": "No urgency"}


def test_choice_question_from_map_and_from_names():
    from_map = decisions.choice("Who owns this?", {"billing": "Payments", "infra": "Bugs"})

    assert from_map["type"] == "choice"
    assert from_map["criteria"] == {"billing": "Payments", "infra": "Bugs"}

    from_names = decisions.choice("Who owns this?", ["billing", "infra"])

    assert from_names["criteria"] == {"billing": None, "infra": None}


def test_score_question_keeps_level_order():
    question = decisions.score("How frustrated?", ["Calm", "Frustrated", "Very angry"])

    assert question == {
        "type": "score",
        "instructions": "How frustrated?",
        "criteria": ["Calm", "Frustrated", "Very angry"],
    }


def test_instructions_may_be_structured():
    instructions = {
        "potential_duplicate": {"name": "John Smith"},
        "question": "Is the resume for the same person as `potential_duplicate`?",
    }
    question = decisions.predicate(instructions)

    assert question["instructions"] == instructions


def test_build_payload_system_one_carries_state_model_and_questions():
    payload = decisions.build_payload(
        {"ticket": "INC-1"},
        {"a": decisions.predicate("urgent?")},
        default_model="von-1.3.0",
        api=decisions.SYSTEM_ONE,
    )

    assert payload["state"] == {"ticket": "INC-1"}
    assert payload["model"] == "von-1.3.0"
    assert payload["questions"] == {"a": {"type": "noul", "instructions": "urgent?"}}


def test_build_payload_openai_uses_input_and_question_list():
    payload = decisions.build_payload(
        "state text",
        {
            "a": decisions.predicate("urgent?"),
            "b": decisions.choice("pick", {"x": "X"}),
            "c": decisions.score("rate", ["Low", "High"]),
        },
        default_model="gpt-6-luna",
        api=decisions.OPENAI,
    )

    assert payload["input"] == "state text"
    assert payload["model"] == "gpt-6-luna"
    assert payload["questions"] == [
        {"type": "predicate", "name": "a", "instructions": "urgent?"},
        {
            "type": "choice",
            "name": "b",
            "instructions": "pick",
            "choices": [{"value": "x", "description": "X"}],
        },
        {
            "type": "score",
            "name": "c",
            "instructions": "rate",
            "levels": [{"label": "Low"}, {"label": "High"}],
        },
    ]


def test_openai_input_serializes_structured_state():
    payload = decisions.build_payload(
        {"ticket": "INC-1"}, {"a": decisions.predicate("urgent?")}, api="openai"
    )

    assert json.loads(payload["input"]) == {"ticket": "INC-1"}


def test_openai_normalizes_a_raw_noul_question():
    payload = decisions.build_payload(
        "state", {"a": {"type": "noul", "instructions": "q?"}}, api="openai"
    )

    assert payload["questions"][0]["type"] == "predicate"


def test_openai_predicate_folds_criteria_into_instructions():
    payload = decisions.build_payload(
        "state",
        {"a": decisions.predicate("urgent?", true="now", false="later")},
        api="openai",
    )

    instructions = payload["questions"][0]["instructions"]

    assert instructions.startswith("urgent?")
    assert "true: now" in instructions
    assert "false: later" in instructions


# --------------------------------------------------------------------------
# wire format: answers


def test_parse_predicate_answer():
    response = decisions.parse_response(_predicate_body())
    answer = response.answers["q"]

    assert isinstance(answer, decisions.PredicateAnswer)
    assert answer.probability == 0.95
    assert answer.yes is True
    assert answer.to_dict() == {
        "type": "predicate",
        "predicate": 0.95,
        "probability": 0.95,
        "confidence": 0.0,
        "yes": True,
    }
    assert response.model == "von-1.3.0"
    assert response.usage == {"input_tokens": 296, "output_tokens": 20}


def test_parse_openai_predicate_answer():
    response = decisions.parse_response(_openai_predicate_body())

    assert response.model == "gpt-6-luna"
    assert isinstance(response.answers["judgment"], decisions.PredicateAnswer)
    assert response.answers["judgment"].probability == 0.95


def test_parse_choice_answer():
    answer = decisions.parse_response(_choice_body()).answers["decision"]

    assert isinstance(answer, decisions.ChoiceAnswer)
    assert answer.choice == "billing"
    assert answer.probabilities == {"billing": 0.88, "technical": 0.12}
    assert answer.confidence == 0.81
    assert set(answer.to_dict()) == {"type", "choice", "probabilities", "confidence"}


def test_parse_openai_choice_answer_probability_list():
    answer = decisions.parse_response(_openai_choice_body()).answers["decision"]

    assert answer.choice == "billing"
    assert answer.probabilities == {"billing": 0.88, "technical": 0.12}
    assert answer.confidence == 0.81


def test_parse_score_answer_and_levels():
    answer = decisions.parse_response(_score_body()).answers["rating"]

    assert isinstance(answer, decisions.ScoreAnswer)
    assert answer.score == 1.05
    assert answer.levels == ["Calm", "Frustrated", "Very angry"]
    assert answer.probabilities == {"0": 0.0, "1": 0.95, "2": 0.05}
    assert answer.to_dict()["legend"]["2"] == "Very angry"


def test_parse_openai_score_answer_levels():
    answer = decisions.parse_response(_openai_score_body()).answers["rating"]

    assert answer.score == 1.05
    assert answer.legend == {"0": "Calm", "1": "Frustrated", "2": "Very angry"}
    assert answer.probabilities == {"0": 0.0, "1": 0.95, "2": 0.05}


def test_parse_refusal_answer():
    answer = decisions.parse_answer({"type": "refusal", "reason": "policy"})

    assert isinstance(answer, decisions.RefusalAnswer)
    assert answer.to_dict() == {"type": "refusal", "reason": "policy"}


def test_missing_numeric_fields_default_to_zero():
    answer = decisions.parse_answer({"type": "choice", "choice": "billing"})

    assert answer.choice == "billing"
    assert answer.probabilities == {}
    assert answer.confidence == 0.0


def test_non_numeric_values_do_not_crash_parsing():
    answer = decisions.parse_answer({"type": "noul", "noul": "0.7"})

    assert answer.probability == 0.7


def test_unknown_answer_type_is_rejected():
    with pytest.raises(ValueError, match="Unknown decisions answer type"):
        decisions.parse_answer({"type": "wizard", "wizard": 1})


def test_non_object_answer_is_rejected():
    with pytest.raises(ValueError, match="must be an object"):
        decisions.parse_answer("predicate")


def test_response_is_lookup_friendly():
    response = decisions.parse_response(_predicate_body("urgent"))

    assert "urgent" in response
    assert response["urgent"].probability == 0.95
    assert response.get("missing") is None
    assert response.to_dict()["answers"]["urgent"]["type"] == "predicate"


def test_gateway_result_envelope_is_unwrapped():
    response = decisions.parse_response({"data": {"result": _predicate_body("q")}})

    assert response["q"].probability == 0.95


# --------------------------------------------------------------------------
# application api: decide / judge / rate / ask / evaluate


async def test_decide_sends_choice_question_and_parses(transport):
    transport.reply(_choice_body())

    answer = await decisions.decide(
        state="Disk volume /var/log at 98%.",
        choices={"sre": "Infrastructure", "app": "Application code"},
        instructions="Who owns this?",
    )

    question = transport.payloads[0]["questions"]["decision"]

    assert question["type"] == "choice"
    assert question["criteria"] == {"sre": "Infrastructure", "app": "Application code"}
    assert answer.choice == "billing"
    assert transport.payloads[0]["model"] == decisions.get_config().model_name


async def test_decide_sends_openai_choice_schema(transport):
    decisions.configure(
        {"api": "openai", "api_base": "https://api.openai.com", "model_name": "gpt-6-luna"}
    )
    transport.reply(_openai_choice_body())

    answer = await decisions.decide(
        state="Disk volume /var/log at 98%.",
        choices={"sre": "Infrastructure", "app": "Application code"},
        instructions="Who owns this?",
    )

    payload = transport.payloads[0]
    question = payload["questions"][0]

    assert payload["input"] == "Disk volume /var/log at 98%."
    assert "state" not in payload
    assert question["name"] == "decision"
    assert question["type"] == "choice"
    assert question["choices"] == [
        {"value": "sre", "description": "Infrastructure"},
        {"value": "app", "description": "Application code"},
    ]
    assert answer.choice == "billing"


async def test_judge_sends_predicate_question_with_criteria(transport):
    transport.reply(_predicate_body("judgment"))

    answer = await decisions.judge(
        state="Connection pool exhausted.",
        instructions="Is this blocking customers?",
        criteria={"true": "Requests fail", "false": "Internal only"},
    )

    question = transport.payloads[0]["questions"]["judgment"]

    assert question["type"] == "noul"
    assert question["criteria"] == {"true": "Requests fail", "false": "Internal only"}
    assert answer.probability == 0.95


async def test_judge_sends_openai_predicate_question(transport):
    decisions.configure({"api": "openai", "api_base": "https://api.openai.com"})
    transport.reply(_openai_predicate_body("judgment"))

    answer = await decisions.judge(
        state="x", instructions="Blocking?", criteria={"true": "requests fail"}
    )

    question = transport.payloads[0]["questions"][0]

    assert question["name"] == "judgment"
    assert question["type"] == "predicate"
    assert "requests fail" in question["instructions"]
    assert "criteria" not in question
    assert answer.probability == 0.95


async def test_judge_ignores_unrecognized_criteria_keys(transport):
    transport.reply(_predicate_body("judgment"))

    await decisions.judge(state="x", instructions="y?", criteria={"true": "a", "extra": 1})

    assert transport.payloads[0]["questions"]["judgment"]["criteria"] == {"true": "a"}


async def test_judge_accepts_a_true_false_pair(transport):
    transport.reply(_predicate_body("judgment"))

    await decisions.judge(state="x", instructions="y?", criteria=["blocking", "internal only"])

    assert transport.payloads[0]["questions"]["judgment"]["criteria"] == {
        "true": "blocking",
        "false": "internal only",
    }


async def test_judge_without_criteria_omits_the_field(transport):
    transport.reply(_predicate_body("judgment"))

    await decisions.judge(state="x", instructions="Is this true?")

    assert "criteria" not in transport.payloads[0]["questions"]["judgment"]


async def test_rate_sends_score_question(transport):
    transport.reply(_score_body())

    answer = await decisions.rate(
        state="Memory at 98%.",
        levels=["Nominal", "Degraded", "Critical"],
        instructions="Assess degradation.",
    )

    assert transport.payloads[0]["questions"]["rating"]["criteria"] == [
        "Nominal",
        "Degraded",
        "Critical",
    ]
    assert answer.score == 1.05


async def test_evaluate_sends_several_questions_in_one_request(transport):
    transport.reply(
        {
            "model": "von-1.3.0",
            "answers": {
                "intent": {"type": "choice", "choice": "payment_failure", "probabilities": {}},
                "is_urgent": {"type": "noul", "noul": 0.9},
            },
            "usage": {"input_tokens": 300, "output_tokens": 20},
        }
    )

    response = await decisions.evaluate(
        state={"ticket": "INC-4091", "message": "Gateway timeouts."},
        questions={
            "intent": decisions.choice(
                "Nature of the ticket?", {"payment_failure": "Charges fail"}
            ),
            "is_urgent": decisions.predicate("Needs immediate intervention?"),
        },
    )

    assert len(transport.payloads) == 1
    assert sorted(transport.payloads[0]["questions"]) == ["intent", "is_urgent"]
    assert response["intent"].choice == "payment_failure"
    assert response["is_urgent"].probability == 0.9


async def test_ask_call_matches_evaluate(transport):
    transport.reply(_predicate_body("is_urgent"))

    response = await decisions.ask(
        state="Payouts failing.",
        questions={"is_urgent": decisions.predicate("Urgent?")},
    )

    assert response["is_urgent"].probability == 0.95
    assert response.model == "von-1.3.0"


async def test_model_override_reaches_the_payload(transport):
    transport.reply(_predicate_body("judgment"))

    await decisions.judge(state="x", instructions="y?", model="custom-model")

    assert transport.payloads[0]["model"] == "custom-model"


async def test_request_uses_configured_endpoint_and_headers(monkeypatch):
    from cecli.http import httpx

    monkeypatch.setenv("SYSTEM_ONE_API_KEY", "secret")
    decisions.configure(
        {
            "api": "system_one",
            "api_base": "http://decide.test:8000",
            "model_name": "von-1.3.0",
            "extra_headers": {"x-a": "b"},
        }
    )

    seen = {}
    _fake_httpx_client(monkeypatch, seen, [httpx.Response(200, json=_predicate_body("judgment"))])

    answer = await decisions.judge(state="x", instructions="blocking?")

    assert seen["url"] == "http://decide.test:8000/v1/systemone"
    assert seen["headers"]["Authorization"] == "Bearer secret"
    assert seen["headers"]["x-a"] == "b"
    assert seen["json"]["model"] == "von-1.3.0"
    assert answer.probability == 0.95


async def test_openai_request_uses_decisions_endpoint(monkeypatch):
    from cecli.http import httpx

    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    decisions.configure(
        {
            "api": "openai",
            "api_base": "https://api.openai.com",
            "model_name": "gpt-6-luna",
        }
    )

    seen = {}
    _fake_httpx_client(
        monkeypatch, seen, [httpx.Response(200, json=_openai_predicate_body("judgment"))]
    )

    answer = await decisions.judge(state="x", instructions="blocking?")

    assert seen["url"] == "https://api.openai.com/v1/decisions"
    assert seen["headers"]["Authorization"] == "Bearer secret"
    assert seen["json"]["input"] == "x"
    assert seen["json"]["questions"][0]["type"] == "predicate"
    assert answer.probability == 0.95


async def test_gemini_request_uses_decisions_endpoint(monkeypatch):
    from cecli.http import httpx

    monkeypatch.setenv("GEMINI_API_KEY", "secret")
    decisions.configure(
        {
            "api": "gemini",
            "api_base": "https://generativelanguage.googleapis.com",
            "model_name": "gemini-decision-1",
        }
    )

    seen = {}
    _fake_httpx_client(monkeypatch, seen, [httpx.Response(200, json=_gemini_body("judgment"))])

    answer = await decisions.judge(
        state="x", instructions="blocking?", criteria={"true": "requests fail"}
    )

    assert seen["url"] == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert seen["headers"]["x-goog-api-key"] == "secret"
    assert "Authorization" not in seen["headers"]
    assert seen["json"]["input"] == "x"
    question = seen["json"]["questions"]["judgment"]
    assert question["type"] == "noul"
    assert question["criteria"] == {"true_description": "requests fail"}
    assert answer.probability == 0.97
    assert answer.confidence == 0.97


async def test_system_one_image_request_sends_assets_and_danger_header(monkeypatch):
    from cecli.http import httpx

    data_url = "data:image/png;base64,AAAA"
    monkeypatch.setenv("SYSTEM_ONE_API_KEY", "secret")
    decisions.configure(
        {
            "api": "system_one",
            "api_base": "http://decide.test:8000",
            "model_name": "von-1.3.0",
        }
    )

    seen = {}
    _fake_httpx_client(monkeypatch, seen, [httpx.Response(200, json=_predicate_body("judgment"))])

    await decisions.judge(
        state=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
                ],
                "image_file": "x.png",
            }
        ],
        instructions="blocking?",
    )

    ref = seen["json"]["state"][0]["content"][1]

    assert seen["json"]["assets"] == {
        ref: {"type": "image", "format": "png", "data_base64": "AAAA"}
    }
    assert seen["headers"]["TypeSafe-Danger-Zone-Images"] == "true"


async def test_openai_image_request_reaches_decisions_input(monkeypatch):
    from cecli.http import httpx

    data_url = "data:image/png;base64,AAAA"
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    decisions.configure(
        {
            "api": "openai",
            "api_base": "https://api.openai.com",
            "model_name": "gpt-6-luna",
        }
    )

    seen = {}
    _fake_httpx_client(
        monkeypatch, seen, [httpx.Response(200, json=_openai_predicate_body("judgment"))]
    )

    await decisions.judge(
        state=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        instructions="blocking?",
    )

    assert seen["json"]["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "inspect"},
                {"type": "input_image", "image_url": data_url},
            ],
        }
    ]
    assert "TypeSafe-Danger-Zone-Images" not in seen["headers"]


async def test_disabled_image_input_raises_before_the_request():
    decisions.configure(
        {
            "api": "openai",
            "api_base": "https://api.openai.com",
            "supports_images": False,
        }
    )

    with pytest.raises(ValueError, match="supports_images: true"):
        await decisions.judge(
            state=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AAAA"},
                        }
                    ],
                }
            ],
            instructions="blocking?",
        )


async def test_rate_limited_responses_are_retried(monkeypatch):
    import asyncio

    from cecli.http import httpx

    async def _no_sleep(*args, **kwargs):
        return None

    decisions.configure({"api_base": "http://decide.test:8000", "max_retries": 2})
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    seen = {"count": 0}
    responses = [
        httpx.Response(429, text="slow down"),
        httpx.Response(529, text="overloaded"),
        httpx.Response(200, json=_predicate_body("judgment")),
    ]

    _fake_httpx_client(monkeypatch, seen, responses)

    answer = await decisions.judge(state="x", instructions="blocking?")

    assert answer.probability == 0.95
    assert seen["count"] == 3


async def test_missing_api_key_is_named_in_auth_errors(monkeypatch):
    from cecli.http import httpx

    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    decisions.configure(
        {
            "api_base": "http://decide.test:8000",
            "api_key_env": ["SYSTEM_ONE_API_KEY", "LITELLM_API_KEY"],
            "max_retries": 0,
        }
    )

    _fake_httpx_client(
        monkeypatch,
        {"count": 0},
        [httpx.Response(403, json={"detail": "Must supply an API key"})],
    )

    with pytest.raises(decisions.DecisionsError) as excinfo:
        await decisions.judge(state="x", instructions="y?")

    message = str(excinfo.value)

    assert "SYSTEM_ONE_API_KEY, LITELLM_API_KEY" in message
    assert "No API key was sent" in message


async def test_error_status_raises_decisions_error(monkeypatch):
    from cecli.http import httpx

    decisions.configure({"api_base": "http://decide.test:8000", "max_retries": 0})

    _fake_httpx_client(
        monkeypatch,
        {"count": 0},
        [httpx.Response(422, json={"detail": "missing field: questions"})],
    )

    with pytest.raises(decisions.DecisionsError) as excinfo:
        await decisions.judge(state="x", instructions="y?")

    assert excinfo.value.status_code == 422
    assert "missing field" in str(excinfo.value)


def _fake_httpx_client(monkeypatch, seen, responses):
    """Replace the client's AsyncClient with one that replays *responses* in order."""

    from cecli.http import httpx as client_httpx

    class FakeClient:
        def __init__(self, *args, **kwargs):
            seen.setdefault("init", kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            seen["url"] = url
            seen["json"] = json
            seen["headers"] = headers
            seen["count"] = seen.get("count", 0) + 1

            return responses.pop(0)

    monkeypatch.setattr(client_httpx, "AsyncClient", FakeClient)

    return FakeClient


# --------------------------------------------------------------------------
# hook helper


async def test_hook_helper_questions_form_returns_dicts(transport):
    transport.reply(_predicate_body("is_urgent"))

    result = await HookHelpers.decisions(
        Coder(),
        state="Help! My payouts have been failing for 3 days.",
        questions={"is_urgent": "Does this convey urgency?"},
    )

    assert result == {
        "model": "von-1.3.0",
        "usage": {"input_tokens": 296, "output_tokens": 20},
        "answers": {
            "is_urgent": {
                "type": "predicate",
                "predicate": 0.95,
                "probability": 0.95,
                "confidence": 0.0,
                "yes": True,
            }
        },
    }


async def test_hook_helper_decide_form(transport):
    transport.reply(_choice_body())

    result = await HookHelpers.decisions(
        Coder(),
        state="Database replication lag exceeded 45 seconds.",
        decide={
            "choices": {"infrastructure": "Hardware or network", "billing": "Invoices"},
            "instructions": "Classify the root cause domain.",
        },
    )

    decision = result["answers"]["decision"]

    assert decision["type"] == "choice"
    assert decision["choice"] == "billing"
    assert decision["confidence"] == 0.81
    assert transport.payloads[0]["questions"]["decision"]["type"] == "choice"


async def test_hook_helper_judge_and_rate_forms(transport):
    transport.reply(_predicate_body("judgment"))
    transport.reply(_score_body())

    judged = await HookHelpers.decisions(
        Coder(),
        state="x",
        judge={"instructions": "Blocking?", "criteria": {"true": "yes means blocking"}},
    )
    rated = await HookHelpers.decisions(
        Coder(), state="x", rate={"levels": ["Low", "High"], "instructions": "Severity?"}
    )

    assert judged["answers"]["judgment"]["type"] == "predicate"
    assert rated["answers"]["rating"]["type"] == "score"
    assert rated["answers"]["rating"]["score"] == 1.05
    assert transport.payloads[1]["questions"]["rating"]["criteria"] == ["Low", "High"]


async def test_hook_helper_rate_accepts_a_bare_level_list(transport):
    transport.reply(_score_body())

    await HookHelpers.decisions(Coder(), state="x", rate=["Nominal", "Degraded", "Critical"])

    assert transport.payloads[0]["questions"]["rating"]["criteria"] == [
        "Nominal",
        "Degraded",
        "Critical",
    ]


async def test_hook_helper_defaults_state_to_the_conversation(transport, monkeypatch):
    transport.reply(_predicate_body("judgment"))

    messages = [{"role": "user", "content": "payouts are failing"}]
    monkeypatch.setattr(HookHelpers, "get_messages", staticmethod(lambda coder, last_n: messages))

    await HookHelpers.decisions(Coder(), judge="Urgent?")

    assert transport.payloads[0]["state"] == messages


async def test_hook_helper_requires_exactly_one_form(transport):
    with pytest.raises(ValueError, match="exactly one of"):
        await HookHelpers.decisions(Coder(), state="x")

    with pytest.raises(ValueError, match="exactly one of"):
        await HookHelpers.decisions(Coder(), state="x", judge="a?", decide={"choices": ["a"]})


async def test_hook_helper_rejects_a_bad_question_value(transport):
    with pytest.raises(TypeError, match="must be a dict or instructions string"):
        await HookHelpers.decisions(Coder(), state="x", questions={"bad": 17})


# --------------------------------------------------------------------------
# integrations: the shorthand vocabulary subsystems call through


def test_build_questions_maps_each_form_to_the_canonical_format():
    from cecli.helpers.decisions import integrations

    assert integrations.build_questions(questions={"a": decisions.predicate("q?")}) == {
        "a": {"type": "predicate", "instructions": "q?"}
    }
    assert integrations.build_questions(decide={"choices": {"x": "X"}}) == {
        "decision": {
            "type": "choice",
            "instructions": integrations.DEFAULT_DECIDE_INSTRUCTIONS,
            "criteria": {"x": "X"},
        }
    }
    assert integrations.build_questions(judge="blocking?") == {
        "judgment": {"type": "predicate", "instructions": "blocking?"}
    }
    assert integrations.build_questions(rate=["Low", "High"]) == {
        "rating": {
            "type": "score",
            "instructions": integrations.DEFAULT_RATE_INSTRUCTIONS,
            "criteria": ["Low", "High"],
        }
    }


def test_build_questions_expands_string_shorthands():
    from cecli.helpers.decisions import integrations

    built = integrations.build_questions(questions={"is_urgent": "Urgent?"})

    assert built == {"is_urgent": {"type": "predicate", "instructions": "Urgent?"}}


def test_build_questions_normalizes_legacy_noul_type():
    from cecli.helpers.decisions import integrations

    built = integrations.build_questions(questions={"a": {"type": "noul", "instructions": "q?"}})

    assert built["a"]["type"] == "predicate"


def test_build_questions_drops_unrecognized_judge_criteria():
    from cecli.helpers.decisions import integrations

    built = integrations.build_questions(
        judge={"instructions": "y?", "criteria": {"true": "a", "maybe": "b"}}
    )

    assert built["judgment"]["criteria"] == {"true": "a"}


def test_build_questions_requires_exactly_one_form():
    from cecli.helpers.decisions import integrations

    with pytest.raises(ValueError, match="exactly one of"):
        integrations.build_questions()

    with pytest.raises(ValueError, match="exactly one of"):
        integrations.build_questions(judge="a?", decide=["a", "b"])


def test_build_questions_rejects_a_bad_question_value():
    from cecli.helpers.decisions import integrations

    with pytest.raises(TypeError, match="must be a dict or instructions string"):
        integrations.build_questions(questions={"bad": 17})


async def test_evaluate_returns_plain_dicts(transport):
    from cecli.helpers.decisions import integrations

    transport.reply(_choice_body())

    result = await integrations.evaluate("some state", decide={"choices": ["a", "b"]})

    assert isinstance(result, dict)
    assert set(result) == {"model", "usage", "answers"}
    assert result["answers"]["decision"]["type"] == "choice"
    assert isinstance(result["answers"]["decision"]["probabilities"], dict)


# --------------------------------------------------------------------------
# --decisions / config-file plumbing


def _resolve_decisions_arg(tmp_path, file_config, cli_json):
    """Replicate the config-file -> parser -> deep-merge path main_async uses."""
    conf = tmp_path / ".cecli.conf.yml"
    conf.write_text("decisions: |\n  " + json.dumps(file_config) + "\n")
    paths = [str(conf)]
    merged_config = config_utils.read_and_merge_all_configs(paths, [], paths)

    fd, tmp = tempfile.mkstemp(suffix=".yml", prefix="cecli_merged_")
    os.close(fd)
    with open(tmp, "w") as handle:
        yaml.dump(merged_config, handle)

    try:
        parser = get_parser([tmp], None)
        argv = [f"--decisions={cli_json}"] if cli_json else []
        args, _ = parser.parse_known_args(argv)
    finally:
        os.unlink(tmp)

    return convert_yaml_to_json_string(args.decisions, merged_config.get("decisions"))


def test_config_file_supplies_the_endpoint(tmp_path):
    resolved = _resolve_decisions_arg(
        tmp_path,
        {"api": "system_one", "api_base": "http://file-host:8000", "model_name": "von-1.3.0"},
        None,
    )

    assert decisions.configure(json.loads(resolved)) is not None
    config = decisions.get_config()

    assert config.api == decisions.SYSTEM_ONE
    assert config.api_base == "http://file-host:8000"
    assert config.model_name == "von-1.3.0"


def test_config_file_selects_the_openai_dialect(tmp_path):
    resolved = _resolve_decisions_arg(
        tmp_path,
        {"api": "openai", "api_base": "https://api.openai.com", "model_name": "gpt-6-luna"},
        None,
    )

    assert decisions.configure(json.loads(resolved)) is not None
    config = decisions.get_config()

    assert config.api == decisions.OPENAI
    assert config.endpoint_url == "https://api.openai.com/v1/decisions"
    assert config.model_name == "gpt-6-luna"


def test_cli_decisions_deep_merges_over_the_config_file(tmp_path):
    resolved = _resolve_decisions_arg(
        tmp_path,
        {"api_base": "http://file-host:8000", "api_key_env": ["FILE_KEY"]},
        json.dumps({"api_base": "http://cli-host:9000"}),
    )

    assert decisions.configure(json.loads(resolved)) is not None
    config = decisions.get_config()

    assert config.api_base == "http://cli-host:9000"  # CLI wins per key
    assert config.api_key_env == ["FILE_KEY"]  # file-only key preserved


def test_legacy_system_one_cli_flag_still_populates_decisions():
    parser = get_parser([], None)

    args, _ = parser.parse_known_args(['--system-one={"api_base": "http://legacy:8000"}'])

    assert args.decisions == '{"api_base": "http://legacy:8000"}'


def test_extra_headers_survive_the_config_round_trip(tmp_path):
    resolved = _resolve_decisions_arg(
        tmp_path,
        {"api_base": "http://h:1", "extra_headers": {"optional": "a"}},
        json.dumps({"extra_headers": {"optional2": "b"}}),
    )

    decisions.configure(json.loads(resolved))

    assert decisions.get_config().extra_headers == {"optional": "a", "optional2": "b"}
