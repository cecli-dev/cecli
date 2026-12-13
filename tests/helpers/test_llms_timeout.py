"""Configured request timeouts must reach every API family."""

from __future__ import annotations

import asyncio

import pytest

from cecli.helpers.llms import runtime
from cecli.helpers.llms.domains import (
    bedrock,
    chat,
    gemini,
    interactions,
    messages,
    responses,
)


class _StopRequest(Exception):
    """Sentinel raised once the HTTP client has been constructed."""


@pytest.mark.parametrize(
    "module, complete",
    [
        (chat, chat.chat_complete),
        (responses, responses.responses_complete),
        (messages, messages.anthropic_complete),
        (gemini, gemini.gemini_complete),
        (interactions, interactions.interactions_complete),
        (bedrock, bedrock.bedrock_complete),
    ],
)
@pytest.mark.parametrize("timeout", [321, "321"])
def test_configured_timeout_reaches_every_family(monkeypatch, module, complete, timeout):
    captured = {}

    def fake_make_client(*args, **kwargs):
        captured["timeout"] = kwargs.get("timeout", args[0] if args else None)
        raise _StopRequest

    monkeypatch.setattr(module, "make_client", fake_make_client)

    if module is bedrock:
        monkeypatch.setattr(module, "_signed_headers", lambda *args, **kwargs: {})

    resolved = {
        "api_base": "https://llm.example.test",
        "model": "test/model",
        "route": "model",
        "api_block": {},
        "extra_body": {},
        "llm_block": {},
        "aws_region": "us-east-1",
    }

    with pytest.raises(_StopRequest):
        asyncio.run(
            complete(
                resolved,
                [{"role": "user", "content": "hi"}],
                None,
                "key",
                {},
                {"timeout": timeout},
            )
        )

    assert captured["timeout"] == 321.0


def test_request_timeout_falls_back_to_default():
    assert runtime.request_timeout({}, 120.0) == 120.0
    assert runtime.request_timeout({"timeout": None}, 120.0) == 120.0
    assert runtime.request_timeout({"timeout": "invalid"}, 120.0) == 120.0
