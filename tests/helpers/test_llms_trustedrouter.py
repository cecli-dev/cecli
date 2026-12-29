"""TrustedRouter provider: routing, headers, key handling and model list. No network."""

import asyncio

import pytest

import cecli.helpers.llms.domains.chat as chat_domain
import cecli.helpers.llms.pipeline as pipeline
from cecli.helpers.llms.config import resolve_model_config
from cecli.helpers.llms.providers import get_provider_adapter
from cecli.helpers.model_providers import PROVIDER_CONFIGS
from cecli.helpers.onboarding.providers import iter_providers
from cecli.models import Model

BASE = "https://api.trustedrouter.com/v1"


@pytest.mark.parametrize(
    "route", ["anthropic/claude-sonnet-5", "deepseek/deepseek-v4-flash", "trustedrouter/auto"]
)
def test_routes_to_trustedrouter(route):
    resolved = resolve_model_config(f"trustedrouter/{route}")

    assert resolved["provider"] == "trustedrouter"
    assert resolved["route"] == route
    assert resolved["family"] == "chat"
    assert resolved["api_base"] == BASE
    assert resolved["api_key_env"] == "TRUSTEDROUTER_API_KEY"


def test_only_trustedrouter_gets_the_app_title():
    headers = get_provider_adapter("trustedrouter").build_headers({}, "sk-tr-k", "chat", {})

    assert headers["Authorization"] == "Bearer sk-tr-k"
    assert headers["X-Title"] == "cecli"

    for provider in ("openrouter", "openai", "deepseek"):
        headers = get_provider_adapter(provider).build_headers({}, "k", "chat", {})
        assert "X-Title" not in headers


def test_model_list_is_the_public_text_list():
    config = PROVIDER_CONFIGS["trustedrouter"]

    assert config["models_url"] == f"{BASE}/models?output_modalities=text&view=compact"
    assert config["models_url_public"] is True
    assert "trustedrouter" in [entry["slug"] for entry in iter_providers()]


def test_openai_api_base_does_not_redirect_the_key(monkeypatch):
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "x", "choices": [{"message": {"role": "assistant", "content": "hi"}}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, **kwargs):
            calls.append((url, kwargs["headers"]))
            return FakeResponse()

    monkeypatch.setattr(chat_domain, "make_client", lambda *args, **kwargs: FakeClient())
    monkeypatch.setenv("OPENAI_API_BASE", "https://other.example.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-other")
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "sk-tr-k")

    asyncio.run(
        pipeline.acompletion(
            "trustedrouter/deepseek/deepseek-v4-flash", [{"role": "user", "content": "hi"}]
        )
    )

    url, headers = calls[0]
    assert url == f"{BASE}/chat/completions"
    assert headers["Authorization"] == "Bearer sk-tr-k"
    assert headers["X-Title"] == "cecli"


@pytest.mark.parametrize("route", ["anthropic/claude-sonnet-5", "deepseek/deepseek-v4-flash"])
def test_reasoning_effort_is_accepted_and_sent_as_a_flat_field(route):
    model = Model(f"trustedrouter/{route}")
    assert "reasoning_effort" in model.accepts_settings

    model.set_reasoning_effort("high")
    params = model.extra_params
    assert "high" in (
        params.get("reasoning_effort"),
        (params.get("extra_body") or {}).get("reasoning_effort"),
    )
    assert "reasoning" not in (params.get("extra_body") or {})
