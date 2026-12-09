"""
Tests for cecli/tools/helper/registry.py
"""

import sys
from pathlib import Path

from cecli.tools.utils.registry import ToolRegistry

# Add the project root to the path so we can import cecli modules
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))


class TestToolRegistry:
    """Test suite for ToolRegistry class"""

    def setup_method(self):
        """Set up test environment"""
        # Clear and reinitialize the registry to ensure clean state
        ToolRegistry._tools.clear()
        ToolRegistry._registry.clear()
        ToolRegistry.loaded_custom_tools.clear()
        ToolRegistry.initialize_registry()

    def test_registry_initialization(self):
        """Test that registry is properly initialized"""
        # Registry should have tools after initialization
        tools = ToolRegistry.list_tools()
        assert len(tools) > 0, "Registry should have tools after initialization"

        # Check that essential tools are registered
        essential_tools = {"manageresources", "readfile", "yield"}
        for tool in essential_tools:
            assert tool in tools, f"Essential tool {tool} should be registered"

    def test_thinking_tool_removed(self):
        """Thinking is redundant now that models expose native reasoning."""
        assert "thinking" not in ToolRegistry.list_tools()
        assert ToolRegistry.get_tool("thinking") is None

    def test_ls_tool_removed(self):
        """Ls is covered by ExploreCode, Grep, and ReadFile."""
        assert "ls" not in ToolRegistry.list_tools()
        assert ToolRegistry.get_tool("ls") is None

    def test_get_tool(self):
        """Test getting individual tools by name"""
        # Get existing tool
        tool_class = ToolRegistry.get_tool("manageresources")
        assert tool_class is not None, "Should get manageresources tool"
        assert hasattr(tool_class, "NORM_NAME"), "Tool class should have NORM_NAME"
        assert tool_class.NORM_NAME == "manageresources", "Tool name should match"

        # Get non-existent tool
        non_existent = ToolRegistry.get_tool("nonexistenttool")
        assert non_existent is None, "Should return None for non-existent tool"

    def test_build_registry_empty_config(self):
        """Test building registry with empty config"""
        registry = ToolRegistry.build_registry({})

        # Should include all tools (except possibly skill tools)
        assert len(registry) > 0, "Should return tools with empty config"

        # Essential tools should always be included
        assert "manageresources" in registry, "Essential tool should be included"
        assert "readfile" in registry, "Essential tool should be included"
        assert "yield" in registry, "Essential tool should be included"

    def test_build_registry_with_includelist(self):
        """Test filtering with tools_includelist"""
        config = {"tools_includelist": ["manageresources", "writefile"]}
        registry = ToolRegistry.build_registry(config)

        # Should only include tools from includelist, plus essential tools
        assert len(registry) == 3, "Should include 2 from list + 1 essential"
        assert "manageresources" in registry
        assert "writefile" in registry
        assert "yield" in registry  # Essential
        assert "shell" not in registry, "Should not include tools not in includelist"

    def test_build_registry_with_excludelist(self):
        """Test filtering with tools_excludelist"""
        config = {"tools_excludelist": ["shell", "commandinteractive"]}
        registry = ToolRegistry.build_registry(config)

        # Should exclude specified tools (except essentials)
        assert "shell" not in registry, "Should exclude shell"
        assert "commandinteractive" not in registry, "Should exclude commandinteractive"
        assert "manageresources" in registry, "Essential tool should still be included"

    def test_build_registry_exclude_essential(self):
        """Test that essential tools cannot be excluded"""
        config = {"tools_excludelist": ["manageresources", "readfile", "finished", "shell"]}
        registry = ToolRegistry.build_registry(config)

        # Essential tools should still be included despite excludelist
        assert "manageresources" not in registry, "Non-essential tool can be excluded"
        assert "readfile" not in registry, "Non-essential tool can be excluded"
        assert "yield" in registry, "Essential tool cannot be excluded"
        assert "shell" not in registry, "Non-essential tool should be excluded"

    def test_build_registry_combined_filters(self):
        """Test combined filtering with includelist and excludelist"""
        config = {
            "tools_includelist": ["manageresources", "writefile", "shell"],
            "tools_excludelist": ["commandinteractive"],
        }
        registry = ToolRegistry.build_registry(config)

        # Should respect all filters
        assert len(registry) == 4, "Should include exactly 4 tools (3 from list + yield)"
        assert "manageresources" in registry
        assert "writefile" in registry
        assert "yield" in registry
        assert "shell" in registry
        assert "commandinteractive" not in registry

    def test_get_filtered_tools(self):
        """Test get_filtered_tools method"""
        config = {"tools_includelist": ["manageresources", "writefile"]}
        ToolRegistry.build_registry(config)
        tool_names = ToolRegistry.get_registered_tools()

        # Should return list of tool names
        assert isinstance(tool_names, list)
        # Should include manageresources, writefile, and yield (essentials)
        assert len(tool_names) == 3
        assert "manageresources" in tool_names
        assert "writefile" in tool_names
        assert "yield" in tool_names  # Essential tool always included

    def test_legacy_config_names(self):
        """Test backward compatibility with legacy config names (whitelist/blacklist)"""
        config = {
            "tools_whitelist": ["manageresources", "writefile"],
            "tools_blacklist": ["shell"],
        }
        registry = ToolRegistry.build_registry(config)

        # Should work with legacy names
        assert "manageresources" in registry
        assert "writefile" in registry
        assert "shell" not in registry

    def test_config_precedence(self):
        """Test that new config names take precedence over legacy names"""
        config = {
            "tools_includelist": ["manageresources"],
            "tools_whitelist": ["shell"],  # Should be ignored
            "tools_excludelist": ["commandinteractive"],
            "tools_blacklist": ["finished"],  # Should be ignored for essential tool
        }
        registry = ToolRegistry.build_registry(config)

        # New names should take precedence
        assert "manageresources" in registry, "Should use tools_includelist"
        assert (
            "shell" not in registry
        ), "Should not use tools_whitelist when tools_includelist present"
        assert "commandinteractive" not in registry, "Should use tools_excludelist"
        assert "yield" in registry, "Essential tool cannot be excluded"

    def test_registry_consistency(self):
        """Test that registry methods return consistent results"""
        config = {"tools_includelist": ["manageresources", "writefile"]}

        # build_registry should return consistent results
        registry = ToolRegistry.build_registry(config)
        filtered_names = ToolRegistry.get_registered_tools()

        assert set(registry.keys()) == set(
            filtered_names
        ), "Methods should return consistent results"
        assert len(registry) == len(filtered_names), "Methods should return consistent counts"

    def test_skill_and_mcp_tools_in_context_manager(self):
        """Test that skill/MCP functionality is now part of context_manager."""
        # The individual load_skill, remove_skill, load_mcp, remove_mcp tools
        # have been merged into context_manager
        ctx_tool = ToolRegistry.get_tool("manageresources")
        assert ctx_tool is not None, "manageresources tool should be registered"
        assert ctx_tool.NORM_NAME == "manageresources"

        # Verify the merged tools no longer exist as separate entries
        assert ToolRegistry.get_tool("loadskill") is None
        assert ToolRegistry.get_tool("removeskill") is None

        # Verify context_manager has the new schema parameters
        params = ctx_tool.SCHEMA["function"]["parameters"]["properties"]
        assert "load_skill" in params, "context_manager should have load_skill param"
        assert "remove_skill" in params, "context_manager should have remove_skill param"
        assert "load_mcp" in params, "context_manager should have load_mcp param"
        assert "remove_mcp" in params, "context_manager should have remove_mcp param"

    def test_build_registry_scans_default_tools_dirs(self, tmp_path):
        """build_registry scans the global and local default tools directories."""
        local_dir = tmp_path / ".cecli" / "tools"
        local_dir.mkdir(parents=True)
        (local_dir / "custom_tool.py").write_text(
            "class Tool:\n"
            "    NORM_NAME = 'custom_tool'\n"
            "    SCHEMA = {'function': {'name': 'custom_tool', 'description': 'desc'}}\n"
        )

        registry = ToolRegistry.build_registry({}, root=str(tmp_path))
        assert "custom_tool" in registry

    def test_tool_name_alias_resolves_to_canonical(self):
        """Deprecated tool names resolve through normalize_tool_name/get_tool."""
        assert ToolRegistry.normalize_tool_name("Orchestrate") == "script"
        assert ToolRegistry.normalize_tool_name("script") == "script"
        assert ToolRegistry.get_tool("orchestrate") is ToolRegistry.get_tool("script")

    def test_build_registry_normalizes_alias_in_includelist(self):
        """tools_includelist accepts deprecated names for the canonical tool."""
        registry = ToolRegistry.build_registry({"tools_includelist": ["orchestrate"]})

        assert "script" in registry
        assert "orchestrate" not in registry

    def test_build_registry_normalizes_alias_in_excludelist(self):
        """tools_excludelist accepts deprecated names for the canonical tool."""
        registry = ToolRegistry.build_registry({"tools_excludelist": ["orchestrate"]})

        assert "script" not in registry

    def test_build_registry_includelist_supersedes_excludelist(self):
        """tools_includelist always supersedes tools_excludelist for overlapping tools."""
        registry = ToolRegistry.build_registry(
            {
                "tools_includelist": [
                    "searchfacts",
                    "replacefacts",
                    "samplefacts",
                    "injectmemory",
                    "broadcast",
                ],
                "tools_excludelist": [
                    "searchfacts",
                    "replacefacts",
                    "samplefacts",
                    "injectmemory",
                ],
            }
        )

        assert set(registry.keys()) == {
            "searchfacts",
            "replacefacts",
            "samplefacts",
            "injectmemory",
            "broadcast",
            "yield",
        }


if __name__ == "__main__":
    # Run tests if executed directly
    import pytest

    pytest.main([__file__, "-v"])
