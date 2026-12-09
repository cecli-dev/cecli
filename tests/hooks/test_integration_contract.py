"""Contract tests for pre_tool and post_tool hook metadata normalization."""

import json

import pytest

from cecli.hooks import BaseHook, HookIntegration, HookService, HookType
from cecli.hooks.integration import coerce_tool_args


class _CaptureHook(BaseHook):
    def __init__(self, hook_type: HookType, captured: list):
        self.type = hook_type
        self.captured = captured
        super().__init__(name=f"capture_{hook_type.value}")

    async def execute(self, coder, metadata):
        self.captured.append(dict(metadata))
        return True


class _DummyCoder:
    def __init__(self, uuid: str):
        self.uuid = uuid


def _make_coder(uuid: str):
    return _DummyCoder(uuid)


@pytest.mark.asyncio
async def test_pre_tool_metadata_contract_matches_between_str_and_dict():
    """Local-tool JSON strings and MCP dicts produce identical pre_tool metadata types."""
    coder = _make_coder("contract-pre-tool")
    captured = []
    manager = HookService.get_manager(coder)
    manager.register_hook(_CaptureHook(HookType.PRE_TOOL, captured))

    payload = {"command": "git status", "timeout": 30}

    try:
        assert await HookIntegration.call_pre_tool_hooks(coder, "local--Shell", json.dumps(payload))
        assert await HookIntegration.call_pre_tool_hooks(coder, "mcp--Shell", payload)
    finally:
        HookService.destroy_instances(coder.uuid)

    assert len(captured) == 2
    local_meta, mcp_meta = captured

    for meta in (local_meta, mcp_meta):
        assert isinstance(meta["tool_args"], dict)
        assert isinstance(meta["arg_string"], str)
        assert meta["tool_args"] == payload
        assert json.loads(meta["arg_string"]) == payload
        assert meta["tool_name_normalized"] == "shell"


@pytest.mark.asyncio
async def test_post_tool_metadata_contract_matches_between_str_and_dict():
    """Local-tool JSON strings and MCP dicts produce identical post_tool metadata types."""
    coder = _make_coder("contract-post-tool")
    captured = []
    manager = HookService.get_manager(coder)
    manager.register_hook(_CaptureHook(HookType.POST_TOOL, captured))

    payload = {"command": "pytest"}

    try:
        assert await HookIntegration.call_post_tool_hooks(coder, "Shell", json.dumps(payload), "ok")
        assert await HookIntegration.call_post_tool_hooks(coder, "server--shell", payload, "ok")
    finally:
        HookService.destroy_instances(coder.uuid)

    assert len(captured) == 2
    local_meta, mcp_meta = captured

    for meta in (local_meta, mcp_meta):
        assert isinstance(meta["tool_args"], dict)
        assert isinstance(meta["arg_string"], str)
        assert meta["tool_args"] == payload
        assert json.loads(meta["arg_string"]) == payload
        assert meta["tool_name_normalized"] == "shell"
        assert meta["output"] == "ok"


def test_coerce_tool_args_handles_empty_and_malformed_inputs():
    """Malformed JSON and empty/None inputs fall back to {} without raising."""
    assert coerce_tool_args(None) == ({}, "{}")
    assert coerce_tool_args("") == ({}, "{}")
    assert coerce_tool_args("   ") == ({}, "{}")
    assert coerce_tool_args("{not valid json") == ({}, "{not valid json")
    assert coerce_tool_args("[1, 2, 3]") == ({}, "[1, 2, 3]")
    assert coerce_tool_args({"a": 1}) == ({"a": 1}, '{"a": 1}')


def test_metadata_templates_include_normalized_tool_fields():
    """Public METADATA_TEMPLATES advertises tool_args and tool_name_normalized."""
    from cecli.hooks.types import METADATA_TEMPLATES

    for hook_type in (HookType.PRE_TOOL, HookType.POST_TOOL):
        template = METADATA_TEMPLATES[hook_type]
        assert template["tool_args"] is dict
        assert template["arg_string"] is str
        assert template["tool_name_normalized"] is str
