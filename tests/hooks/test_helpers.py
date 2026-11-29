"""Tests for :class:`cecli.hooks.helpers.HookHelpers`."""

import pytest

from cecli.hooks.helpers import HookHelpers


class _FakeLocalTool:
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "FakeTool",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        },
    }

    @classmethod
    def process_response(cls, coder, params, _convert=True):
        return f"local-result: {params['value']}"

    @classmethod
    def ptc_format(cls, result):
        return result


class _MockMcpServer:
    name = "MockServer"


class _MockMcpManager:
    def __iter__(self):
        return iter([_MockMcpServer()])


class _MockCoder:
    registered_tools = {"included": set(), "excluded": set()}
    mcp_tools = [
        (
            "MockServer",
            [
                {
                    "type": "function",
                    "function": {
                        "name": "MockTool",
                        "parameters": {
                            "type": "object",
                            "properties": {"param1": {"type": "string"}},
                            "required": ["param1"],
                        },
                    },
                }
            ],
        )
    ]
    mcp_manager = _MockMcpManager()

    async def _execute_mcp_tool(self, server, tool_name, params):
        return f"mcp-result: {tool_name} called with {params}"


@pytest.mark.asyncio
async def test_call_tool_resolves_local_tool(monkeypatch):
    from cecli.tools.utils.registry import ToolRegistry

    monkeypatch.setattr(
        ToolRegistry,
        "get_tool",
        classmethod(lambda cls, name: _FakeLocalTool if name == "faketool" else None),
    )

    result = await HookHelpers.call_tool(_MockCoder(), "local", "FakeTool", {"value": "hello"})

    assert result["result"][0]["content"] == "local-result: hello"
    assert result.errors == []


@pytest.mark.asyncio
async def test_call_tool_dispatches_mcp_tool():
    result = await HookHelpers.call_tool(
        _MockCoder(), "MockServer", "MockTool", {"param1": "hello"}
    )

    assert "mcp-result: MockTool" in result["result"][0]["content"]
    assert "hello" in result["result"][0]["content"]
    assert result.errors == []


@pytest.mark.asyncio
async def test_call_tool_matches_server_case_insensitively():
    result = await HookHelpers.call_tool(
        _MockCoder(), "mockserver", "MockTool", {"param1": "hello"}
    )

    assert "mcp-result: MockTool" in result["result"][0]["content"]


@pytest.mark.asyncio
async def test_call_tool_scopes_tool_to_server():
    with pytest.raises(ValueError, match="Unknown tool"):
        await HookHelpers.call_tool(_MockCoder(), "OtherServer", "MockTool", {"param1": "x"})


@pytest.mark.asyncio
async def test_call_tool_raises_for_unknown_tool():
    with pytest.raises(ValueError, match="Unknown tool"):
        await HookHelpers.call_tool(_MockCoder(), "local", "DoesNotExist", {})


@pytest.mark.asyncio
async def test_call_tool_requires_dict_params():
    with pytest.raises(TypeError, match="params must be a dict"):
        await HookHelpers.call_tool(_MockCoder(), "local", "FakeTool", None)
