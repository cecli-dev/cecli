"""Tests for the Groq provider adapter.

Groq's chat-completions endpoint rejects unknown body properties, including the
``prompt_cache_key`` the shared OpenAI-compatible payload builder forwards. The
adapter must drop it for both streaming and non-streaming requests.
"""

from cecli.helpers.llms.providers import ProviderAdapter, get_provider_adapter
from cecli.helpers.llms.providers.groq import GroqProvider

MESSAGES = [{"role": "user", "content": "hi"}]
RESOLVED = {
    "route": "openai/gpt-oss-120b",
    "api_block": {},
    "_echo_reasoning_content": True,
}


def test_groq_is_registered():
    adapter = get_provider_adapter("groq")

    assert isinstance(adapter, GroqProvider)
    assert isinstance(adapter, ProviderAdapter)


def test_payload_omits_prompt_cache_key():
    payload = GroqProvider().chat_payload(
        RESOLVED,
        MESSAGES,
        None,
        False,
        {"prompt_cache_key": "session-1", "temperature": 0.2},
    )

    assert "prompt_cache_key" not in payload
    assert payload["temperature"] == 0.2
    assert payload["model"] == "openai/gpt-oss-120b"
    assert payload["messages"] == MESSAGES
    assert payload["stream"] is False


def test_stream_payload_omits_prompt_cache_key():
    payload = GroqProvider().chat_payload(
        RESOLVED,
        MESSAGES,
        None,
        True,
        {"prompt_cache_key": "session-1"},
    )

    assert "prompt_cache_key" not in payload
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}


def test_payload_omits_prompt_cache_key_from_extra_body():
    payload = GroqProvider().chat_payload(
        RESOLVED,
        MESSAGES,
        None,
        False,
        {"extra_body": {"prompt_cache_key": "session-1"}},
    )

    assert "prompt_cache_key" not in payload


class _FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {
            "id": "x",
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
            "usage": {},
        }


class _FakeClient:
    def __init__(self):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return _FakeResponse()


def test_pipeline_groq_request_body_omits_prompt_cache_key(monkeypatch):
    import asyncio

    import cecli.helpers.llms.domains.chat as chat_domain
    from cecli.helpers.llms import pipeline

    client = _FakeClient()
    monkeypatch.setattr(chat_domain, "make_client", lambda *a, **k: client)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")

    asyncio.run(
        pipeline.acompletion(
            model="groq/openai/gpt-oss-120b",
            messages=MESSAGES,
            prompt_cache_key="session-1",
        )
    )

    body = client.calls[0]["json"]

    assert "prompt_cache_key" not in body
    assert body["model"] == "openai/gpt-oss-120b"
    assert client.calls[0]["url"] == "https://api.groq.com/openai/v1/chat/completions"


def test_transform_strips_unsupported_message_fields():
    provider = GroqProvider()
    messages = [
        {
            "role": "system",
            "content": "sys",
            "provider_specific_fields": {"anthropic": []},
        },
        {
            "role": "user",
            "content": "hi",
            "reasoning_content": "",
        },
        {
            "role": "assistant",
            "content": "hello",
            "reasoning_content": "thinking",
            "provider_specific_fields": {},
            "reasoning_redacted": True,
            "refusal": None,
            "audio": None,
            "thinking": None,
            "reasoning_details": [],
            "logprobs": None,
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "{}",
            "provider_specific_fields": {},
        },
    ]

    cleaned = provider.transform_messages(messages)

    for msg in cleaned:
        assert "reasoning_content" not in msg
        assert "provider_specific_fields" not in msg
        assert "reasoning_redacted" not in msg
        assert "refusal" not in msg
        assert "audio" not in msg
        assert "thinking" not in msg
        assert "reasoning_details" not in msg
        assert "logprobs" not in msg

    assert cleaned[2]["content"] == "hello"
    assert cleaned[3]["tool_call_id"] == "call_1"


def test_transform_drops_null_tool_calls_and_function_call():
    provider = GroqProvider()
    messages = [
        {
            "role": "assistant",
            "content": "hello",
            "tool_calls": None,
            "function_call": None,
        }
    ]

    cleaned = provider.transform_messages(messages)

    assert "tool_calls" not in cleaned[0]
    assert "function_call" not in cleaned[0]
    assert cleaned[0]["content"] == "hello"


def test_transform_strips_extra_tool_call_properties():
    provider = GroqProvider()
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "index": 0,
                    "provider_specific_fields": {},
                    "function": {
                        "name": "get",
                        "arguments": "{}",
                        "provider_specific_fields": {},
                    },
                }
            ],
        }
    ]

    cleaned = provider.transform_messages(messages)
    tool_call = cleaned[0]["tool_calls"][0]

    assert tool_call == {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get", "arguments": "{}"},
    }


def test_groq_does_not_echo_reasoning_content():
    assert GroqProvider().echoes_reasoning_content is False


def test_pipeline_groq_second_turn_strips_replayed_fields(monkeypatch):
    import asyncio

    import cecli.helpers.llms.domains.chat as chat_domain
    from cecli.helpers.llms import pipeline

    client = _FakeClient()
    monkeypatch.setattr(chat_domain, "make_client", lambda *a, **k: client)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")

    original_resolve = pipeline.resolve_model_config

    def resolve_with_reasoning(model):
        resolved = original_resolve(model)
        resolved["api_block"] = {"reasoning_effort": "high"}
        return resolved

    monkeypatch.setattr(pipeline, "resolve_model_config", resolve_with_reasoning)

    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "hello",
            "reasoning_content": "thinking",
            "provider_specific_fields": {},
            "tool_calls": None,
            "function_call": None,
        },
        {"role": "user", "content": "again"},
    ]

    asyncio.run(
        pipeline.acompletion(
            model="groq/openai/gpt-oss-120b",
            messages=messages,
        )
    )

    sent = client.calls[0]["json"]["messages"]
    assistant = sent[1]

    assert "reasoning_content" not in assistant
    assert "provider_specific_fields" not in assistant
    assert "tool_calls" not in assistant
    assert "function_call" not in assistant
    assert assistant["content"] == "hello"


def test_http_400_is_non_retryable_bad_request():
    from cecli.exceptions import LiteLLMExceptions
    from cecli.helpers.llms.litellm_compat import BadRequestError, _translate_http_error
    from cecli.http import httpx

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(
        400,
        request=request,
        json={
            "error": {
                "message": "property 'reasoning_content' is unsupported",
                "type": "invalid_request_error",
            }
        },
    )
    err = httpx.HTTPStatusError("bad request", request=request, response=response)

    translated = _translate_http_error(err)

    assert isinstance(translated, BadRequestError)
    assert translated.status_code == 400
    assert LiteLLMExceptions().get_ex_info(translated).retry is False


def test_http_400_context_error_remains_context_window():
    from cecli.helpers.llms.litellm_compat import (
        ContextWindowExceededError,
        _translate_http_error,
    )
    from cecli.http import httpx

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(
        400,
        request=request,
        json={"error": {"message": "maximum context length exceeded"}},
    )
    err = httpx.HTTPStatusError("bad request", request=request, response=response)

    assert isinstance(_translate_http_error(err), ContextWindowExceededError)
