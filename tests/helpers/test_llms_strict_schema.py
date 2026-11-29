"""Tests for the ProviderAdapter strict chat-schema sanitizer."""

from cecli.helpers.llms.providers import ProviderAdapter
from cecli.helpers.llms.providers.groq import GroqProvider
from cecli.helpers.llms.providers.mistral import MistralProvider


class _StrictProvider(ProviderAdapter):
    provider = "strict-test"
    strict_schema = True


class _CompatStrictProvider(_StrictProvider):
    unsupported_message_fields = ("refusal", "audio")


def test_strips_messages_to_openai_chat_schema():
    messages = [
        {"role": "system", "content": "sys", "cache_control": {"type": "ephemeral"}},
        {"role": "developer", "content": "dev", "extra": 1},
        {"role": "user", "content": "hi", "reasoning_content": ""},
        {
            "role": "assistant",
            "content": "hello",
            "name": "assistant-name",
            "refusal": None,
            "audio": None,
            "reasoning_content": "thinking",
            "provider_specific_fields": {"x": 1},
            "reasoning": "why",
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
            "function_call": None,
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "{}", "name": "tool"},
        {"role": "function", "name": "legacy", "content": "{}", "extra": 1},
    ]

    cleaned = _StrictProvider().transform_messages(messages)

    assert cleaned[0] == {"role": "system", "content": "sys"}
    assert cleaned[1] == {"role": "developer", "content": "dev"}
    assert cleaned[2] == {"role": "user", "content": "hi"}
    assert cleaned[3] == {
        "role": "assistant",
        "content": "hello",
        "name": "assistant-name",
        "refusal": None,
        "audio": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get", "arguments": "{}"},
            }
        ],
    }
    assert cleaned[4] == {"role": "tool", "tool_call_id": "call_1", "content": "{}"}
    assert cleaned[5] == {"role": "function", "name": "legacy", "content": "{}"}


def test_provider_extra_unsupported_fields_are_dropped():
    messages = [
        {
            "role": "assistant",
            "content": "hello",
            "refusal": "no",
            "audio": {"id": "audio_1"},
            "name": "kept",
        }
    ]

    cleaned = _CompatStrictProvider().transform_messages(messages)

    assert cleaned[0] == {"role": "assistant", "content": "hello", "name": "kept"}


def test_strict_schema_is_chat_family_only():
    provider = _StrictProvider()
    messages = [{"role": "assistant", "content": "hi", "reasoning_content": "x"}]

    for family in ("responses", "messages", "gemini", "bedrock", "interactions"):
        assert provider.transform_messages(messages, family) is messages

    assert provider.transform_messages(messages, "chat") is not messages


def test_strict_schema_does_not_mutate_input():
    provider = _StrictProvider()
    messages = [{"role": "assistant", "content": "hi", "reasoning_content": "x"}]

    cleaned = provider.transform_messages(messages)

    assert cleaned is not messages
    assert messages[0]["reasoning_content"] == "x"


def test_custom_tool_call_is_kept_to_schema():
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "custom",
                    "custom": {"name": "shell", "input": "ls", "extra": 1},
                }
            ],
        }
    ]

    cleaned = _StrictProvider().transform_messages(messages)

    assert cleaned[0]["tool_calls"] == [
        {
            "id": "call_1",
            "type": "custom",
            "custom": {"name": "shell", "input": "ls"},
        }
    ]


def test_groq_and_mistral_opt_into_strict_schema():
    assert GroqProvider.strict_schema is True
    assert GroqProvider.unsupported_message_fields == ("refusal", "audio")
    assert MistralProvider.strict_schema is True
    assert MistralProvider.unsupported_message_fields == ("function_call",)
    assert ProviderAdapter.strict_schema is False
