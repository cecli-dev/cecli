"""Unit and integration tests for Anthropic JSON hooks compatibility (CLI-76).

Covers (plan Sections 5.x / 8):
- Format auto-detection (Anthropic vs cecli) — Section 5.9
- Anthropic config parsing (event mapping, matcher groups, handlers) — Section 5.4
- Envelope building (stdin JSON contract) — Section 7 step 2.1
- Matcher semantics (wildcard / exact-list / regex) — Section 5.9
- Decision parsing (exit codes, stdout JSON) via real subprocess execution — Section 5.5
- Placeholders and env vars (${CLAUDE_PROJECT_DIR} etc.) — Section 7 step 2.2
- Coexistence of Python + cecli YAML + Anthropic JSON hooks — Section 5.6

Fixtures live in tests/hooks/fixtures/ (loaded via the `load_fixture`
fixture from conftest.py).
"""

import json
import sys
from pathlib import Path

import pytest

from cecli.hooks import HookType
from cecli.hooks.anthropic import ANTHROPIC_EVENT_MAP, EVENT_MAP, AnthropicCommandHook
from cecli.hooks.registry import HookRegistry

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# Python executable safe for shell command strings (forward slashes, quoted).
PY = '"' + sys.executable.replace("\\", "/") + '"'


def _fpath(name):
    """Fixture file path as a shell-safe quoted string."""
    return '"' + str(FIXTURES_DIR / name).replace("\\", "/") + '"'


def hook_script(*args):
    """Build a command line invoking the fixture hook script with a mode."""
    return " ".join([PY, _fpath("hook_scripts.py"), *args])


class MockCoder:
    """Local mock coder for direct-instantiation matcher checks.

    Carries only the attributes AnthropicCommandHook and HookManager actually
    read (uuid, root, primary_root, verbose, parent_uuid, io, reflected_message).
    """

    def __init__(self, root=".", parent_uuid=""):
        self.uuid = "test-uuid-anthropic"
        self.root = root
        self.primary_root = root
        self.verbose = False
        self.parent_uuid = parent_uuid
        self.io = type("MockIO", (), {"tool_warning": staticmethod(lambda msg: None)})()
        self.reflected_message = None


# ---------------------------------------------------------------------------
# Event mapping (plan Section 5.4)
# ---------------------------------------------------------------------------


class TestEventMapping:
    def test_event_map_covers_core_events(self):
        """The 7 supported Anthropic events map to cecli HookTypes."""
        assert ANTHROPIC_EVENT_MAP == {
            "SessionStart": HookType.START,
            "UserPromptSubmit": HookType.ON_MESSAGE,
            "PreToolUse": HookType.PRE_TOOL,
            "PostToolUse": HookType.POST_TOOL,
            "Stop": HookType.END_MESSAGE,
            "SessionEnd": HookType.END,
            "SubagentStop": HookType.END,
        }

    def test_event_map_alias(self):
        """EVENT_MAP is a compatibility alias of ANTHROPIC_EVENT_MAP."""
        assert EVENT_MAP is ANTHROPIC_EVENT_MAP

    def test_subagent_stop_flag(self):
        """Only SubagentStop hooks carry the is_subagent_stop marker."""
        sub = AnthropicCommandHook(command="echo x", hook_type=HookType.END, event_name="SubagentStop")
        end = AnthropicCommandHook(command="echo x", hook_type=HookType.END, event_name="SessionEnd")
        assert sub.is_subagent_stop is True
        assert end.is_subagent_stop is False

    def test_hook_event_name_is_anthropic_name(self):
        """Envelope uses Anthropic event names, not cecli snake_case names."""
        hook = AnthropicCommandHook(command="echo x", hook_type=HookType.PRE_TOOL, event_name="PreToolUse")
        assert hook.event_name == "PreToolUse"

    def test_default_event_name_from_type(self):
        """Without event_name, reverse lookup yields the Anthropic name."""
        hook = AnthropicCommandHook(command="echo x", hook_type=HookType.START)
        assert hook.event_name == "SessionStart"


# ---------------------------------------------------------------------------
# Format auto-detection (plan Section 5.9)
# ---------------------------------------------------------------------------


class TestDetectFormat:
    def test_anthropic_format_detected(self, load_fixture):
        config = load_fixture("total_war_modding_hooks.json")
        assert HookRegistry.detect_format(config) == "anthropic"

    def test_anthropic_format_bare_event_map(self):
        config = {"SessionStart": [{"hooks": [{"type": "command", "command": "echo"}]}]}
        assert HookRegistry.detect_format(config) == "anthropic"

    def test_cecli_format_detected(self):
        config = {"hooks": {"start": [{"name": "h", "command": "echo"}]}}
        assert HookRegistry.detect_format(config) == "cecli"

    def test_non_dict_is_cecli(self):
        assert HookRegistry.detect_format(["not", "a", "dict"]) == "cecli"
        assert HookRegistry.detect_format("string") == "cecli"

    def test_mixed_config_prefers_anthropic(self, load_fixture):
        """Any matcher group anywhere routes the whole config to Anthropic."""
        config = load_fixture("mixed_hooks.json")
        assert HookRegistry.detect_format(config) == "anthropic"


# ---------------------------------------------------------------------------
# Anthropic config parsing (plan Section 5.2 load_anthropic_config)
# ---------------------------------------------------------------------------


class TestLoadAnthropicConfig:
    def test_loads_real_plugin_fixture(self, registry, load_fixture):
        """Acceptance fixture: szmania/total-war-modding hooks.json."""
        config = load_fixture("total_war_modding_hooks.json")
        loaded = registry.load_anthropic_config(config, source_dir=str(FIXTURES_DIR))
        assert len(loaded) == 1
        assert registry.hook_manager.hook_exists(loaded[0])
        hook = registry.hook_manager._hooks_by_name[loaded[0]]
        assert hook.type == HookType.START
        assert hook.timeout == 30
        assert hook.matcher == "startup|resume|clear"
        assert hook.plugin_root == str(FIXTURES_DIR)

    def test_auto_names_are_unique(self, registry):
        """Two same-event hooks get distinct auto names (no 'already exists')."""
        config = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [{"type": "command", "command": "echo one"}]},
                    {"hooks": [{"type": "command", "command": "echo two"}]},
                ]
            }
        }
        loaded = registry.load_anthropic_config(config)
        assert len(loaded) == 2
        assert loaded[0] != loaded[1]
        assert all(n.startswith("anthropic:PreToolUse:") for n in loaded)

    def test_explicit_name_wins(self, registry, load_fixture):
        config = load_fixture("mixed_hooks.json")
        registry.load_anthropic_config(config)
        assert registry.hook_manager.hook_exists("bash-guard")

    def test_cecli_extensions_honored(self, registry):
        """priority/enabled cecli extensions flow through to the hook."""
        config = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {"type": "command", "command": "echo x", "priority": 5, "enabled": False}
                        ],
                    }
                ]
            }
        }
        loaded = registry.load_anthropic_config(config)
        hook = registry.hook_manager._hooks_by_name[loaded[0]]
        assert hook.priority == 5
        assert hook.enabled is False

    def test_unknown_event_skipped_with_warning(self, registry, capsys):
        config = {"hooks": {"PreCompact": [{"hooks": [{"type": "command", "command": "echo"}]}]}}
        loaded = registry.load_anthropic_config(config)
        assert loaded == []
        assert "Unsupported hook event 'PreCompact'" in capsys.readouterr().out

    def test_non_command_handler_skipped(self, registry, capsys):
        config = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "http", "url": "https://example.com/hook"},
                            {"type": "command", "command": "echo ok"},
                        ]
                    }
                ]
            }
        }
        loaded = registry.load_anthropic_config(config)
        assert len(loaded) == 1
        assert "Unsupported handler type 'http'" in capsys.readouterr().out

    def test_missing_command_skipped(self, registry, capsys):
        config = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [{"type": "command"}, {"type": "command", "command": ""}]}
                ]
            }
        }
        assert registry.load_anthropic_config(config) == []
        assert "missing 'command'" in capsys.readouterr().out

    def test_malformed_groups_and_handlers_skipped(self, registry, load_fixture):
        """Warn-and-skip: malformed entries never abort loading."""
        config = load_fixture("invalid_mixed_hooks.json")
        loaded = registry.load_anthropic_config(config)
        assert loaded == ["anthropic:PreToolUse:0:4"]

    def test_empty_config(self, registry):
        assert registry.load_anthropic_config({}) == []
        assert registry.load_anthropic_config({"hooks": {}}) == []

    def test_hooks_section_must_be_dict(self, registry, capsys):
        assert registry.load_anthropic_config({"hooks": "nope"}) == []
        assert "must be an object" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# JSON file loading + routing (plan Sections 5.8/5.9)
# ---------------------------------------------------------------------------


class TestJsonFileLoading:
    def test_load_json_file_anthropic(self, registry, tmp_path):
        src = FIXTURES_DIR / "total_war_modding_hooks.json"
        target = tmp_path / "hooks.json"
        target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        loaded = registry._load_hooks_from_json_file(target)
        assert len(loaded) == 1

    def test_load_json_file_cecli_format(self, registry):
        loaded = registry._load_hooks_from_json_file(FIXTURES_DIR / "cecli_format_hooks.json")
        assert loaded == ["cli_start_hook"]
        assert registry.hook_manager.hook_exists("cli_start_hook")
        hook = registry.hook_manager._hooks_by_name["cli_start_hook"]
        assert hook.type == HookType.START

    def test_load_json_file_broken(self, registry, tmp_path, capsys):
        broken = tmp_path / "broken.json"
        broken.write_text('{ "hooks": { "SessionStart": [ { "matcher": "startup"', encoding="utf-8")
        assert registry._load_hooks_from_json_file(broken) == []
        assert "Could not load hook config" in capsys.readouterr().out

    def test_load_hooks_from_directory_globs_json(self, registry, tmp_path, load_fixture):
        hooks_dir = tmp_path / "hooks"
        hooks_dir.mkdir()
        (hooks_dir / "hooks.json").write_text(
            json.dumps(load_fixture("total_war_modding_hooks.json")), encoding="utf-8"
        )
        loaded = registry.load_hooks_from_directory(hooks_dir)
        assert len(loaded) == 1

    def test_load_hooks_from_json_string_anthropic(self, registry, load_fixture):
        raw = json.dumps(load_fixture("mixed_hooks.json"))
        loaded = registry.load_hooks_from_json(raw)
        assert "bash-guard" in loaded

    def test_load_hooks_from_json_string_cecli(self, registry):
        raw = json.dumps({"hooks": {"end": [{"name": "bye", "command": "echo bye"}]}})
        loaded = registry.load_hooks_from_json(raw)
        assert loaded == ["bye"]

    def test_load_hooks_from_json_string_invalid(self, registry, capsys):
        assert registry.load_hooks_from_json("{not json") == []
        assert "Invalid JSON string" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Matcher semantics (plan Section 5.9 / HookManager filter)
# ---------------------------------------------------------------------------


class TestMatcherSemantics:
    @pytest.mark.parametrize(
        "matcher,value,expected",
        [
            ("*", "Edit", True),
            ("", "Edit", True),
            (None, "Edit", True),
            ("Edit", "Edit", True),
            ("Edit", "edit", False),
            ("Edit|Write", "Write", True),
            ("Edit|Write", "Read", False),
            ("Edit, Write", "Write", True),
            ("startup|resume|clear", "resume", True),
            ("startup|resume|clear", "stop", False),
            ("Ed.t", "Edit", True),  # regex mode: unanchored
            ("^Edit$", "Edit", True),
            ("^Edit$", "preEdit", False),
            ("[", "Edit", False),  # invalid regex -> no match, no crash
        ],
    )
    def test_matches_matrix(self, matcher, value, expected):
        hook = AnthropicCommandHook(command="echo x", hook_type=HookType.PRE_TOOL, matcher=matcher)
        assert hook.matches({"tool_name": value}) is expected

    def test_start_matcher_uses_source(self, registry):
        """SessionStart matchers evaluate against the source field."""
        registry.load_anthropic_config(
            {"hooks": {"SessionStart": [{"matcher": "resume", "hooks": [{"type": "command", "command": "echo"}]}]}}
        )
        manager = registry.hook_manager
        (hook,) = [h for h in manager._hooks_by_name.values() if h.type == HookType.START]
        assert manager._hook_matches(hook, "start", MockCoder(), {"source": "resume"}) is True
        assert manager._hook_matches(hook, "start", MockCoder(), {"source": "startup"}) is False

    def test_python_hooks_are_never_filtered(self, registry):
        """Backward-compat: hooks without a matcher always pass the filter."""
        manager = registry.hook_manager
        assert manager._hook_matches(object(), "pre_tool", MockCoder(), {}) is True

    def test_filter_called_in_call_hooks(self, registry, monkeypatch):
        """call_hooks consults the matcher filter before executing hooks."""
        import asyncio

        calls = []
        registry.load_anthropic_config(
            {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "echo"}]}]}}
        )
        hook = registry.hook_manager._hooks_by_name["anthropic:PreToolUse:0:0"]

        async def fake_execute(coder, metadata):
            calls.append(metadata)
            return True

        monkeypatch.setattr(hook, "execute", fake_execute)
        asyncio.run(
            registry.hook_manager.call_hooks("pre_tool", MockCoder(), {"tool_name": "Bash"})
        )
        assert calls == []  # matcher "Edit" excluded tool_name "Bash"


# ---------------------------------------------------------------------------
# Envelope + decision parsing via real subprocess (integration)
# ---------------------------------------------------------------------------


def _cur_messages(coder):
    from cecli.helpers.conversation import ConversationService, MessageTag

    return ConversationService.get_manager(coder).get_messages_dict(MessageTag.CUR)


class TestEnvelope:
    @pytest.mark.asyncio
    async def test_envelope_fields(self, mock_coder, tmp_path, monkeypatch):
        out = tmp_path / "envelope.json"
        hook = AnthropicCommandHook(
            command=f"{PY} {_fpath('echo_stdin.py')}", hook_type=HookType.PRE_TOOL
        )
        monkeypatch.setenv("ECHO_OUT", str(out))
        result = await hook.execute(
            mock_coder,
            {"tool_name": "Edit", "arg_string": json.dumps({"file_path": "a.py"})},
        )
        assert result is True
        envelope = json.loads(out.read_text(encoding="utf-8"))
        assert envelope["session_id"] == mock_coder.uuid
        assert envelope["cwd"] == str(mock_coder.root)
        assert envelope["hook_event_name"] == "PreToolUse"
        assert envelope["tool_name"] == "Edit"
        assert envelope["tool_input"] == {"file_path": "a.py"}

    @pytest.mark.asyncio
    async def test_tool_input_non_json_stays_string(self, mock_coder, tmp_path, monkeypatch):
        out = tmp_path / "envelope2.json"
        hook = AnthropicCommandHook(
            command=f"{PY} {_fpath('echo_stdin.py')}", hook_type=HookType.PRE_TOOL
        )
        monkeypatch.setenv("ECHO_OUT", str(out))
        await hook.execute(mock_coder, {"tool_name": "Bash", "arg_string": "ls -la"})
        envelope = json.loads(out.read_text(encoding="utf-8"))
        assert envelope["tool_input"] == "ls -la"

    @pytest.mark.asyncio
    async def test_post_tool_response_included(self, mock_coder, tmp_path, monkeypatch):
        out = tmp_path / "envelope3.json"
        hook = AnthropicCommandHook(
            command=f"{PY} {_fpath('echo_stdin.py')}", hook_type=HookType.POST_TOOL
        )
        monkeypatch.setenv("ECHO_OUT", str(out))
        await hook.execute(
            mock_coder, {"tool_name": "Edit", "arg_string": "{}", "output": "done"}
        )
        envelope = json.loads(out.read_text(encoding="utf-8"))
        assert envelope["tool_response"] == "done"
        assert envelope["hook_event_name"] == "PostToolUse"


class TestDecisionParsing:
    @pytest.mark.asyncio
    async def test_exit0_silent_success(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("ok"), hook_type=HookType.PRE_TOOL)
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) is True

    @pytest.mark.asyncio
    async def test_exit2_blocks_pre_tool(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("exit2"), hook_type=HookType.PRE_TOOL)
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) is False

    @pytest.mark.asyncio
    async def test_exit2_blocks_on_message(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("exit2"), hook_type=HookType.ON_MESSAGE)
        assert await hook.execute(mock_coder, {"message": "hi"}) is False

    @pytest.mark.asyncio
    async def test_permission_deny_blocks_pre_tool(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("deny"), hook_type=HookType.PRE_TOOL)
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) is False
        assert any("no edits allowed" in w for w in mock_coder.io.warnings)

    @pytest.mark.asyncio
    async def test_stop_block_sets_reflected_message(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("blockstop"), hook_type=HookType.END_MESSAGE)
        assert await hook.execute(mock_coder, {}) is True
        assert mock_coder.reflected_message == "stop reason from hook"

    @pytest.mark.asyncio
    async def test_post_tool_block_injects_feedback(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("postblock"), hook_type=HookType.POST_TOOL)
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) is True
        msgs = _cur_messages(mock_coder)
        assert any("post tool feedback" in str(m.get("content", "")) for m in msgs)

    @pytest.mark.asyncio
    async def test_additional_context_injected(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("context"), hook_type=HookType.ON_MESSAGE)
        assert await hook.execute(mock_coder, {"message": "hi"}) is True
        msgs = _cur_messages(mock_coder)
        assert any("injected context text" in str(m.get("content", "")) for m in msgs)

    @pytest.mark.asyncio
    async def test_plaintext_stdout_injected_on_start(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("plaintext"), hook_type=HookType.START)
        assert await hook.execute(mock_coder, {}) is True
        msgs = _cur_messages(mock_coder)
        assert any("plain context text" in str(m.get("content", "")) for m in msgs)

    @pytest.mark.asyncio
    async def test_continue_false_halts(self, mock_coder):
        hook = AnthropicCommandHook(command=hook_script("continuefalse"), hook_type=HookType.PRE_TOOL)
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) is False

    @pytest.mark.asyncio
    async def test_timeout_kills_process_non_blocking(self, mock_coder):
        hook = AnthropicCommandHook(
            command=hook_script("slow"), hook_type=HookType.PRE_TOOL, timeout=1
        )
        assert await hook.execute(mock_coder, {"tool_name": "Edit"}) == 1

    @pytest.mark.asyncio
    async def test_non_matching_hook_skips_execution(self, mock_coder, tmp_path, monkeypatch):
        out = tmp_path / "never.json"
        hook = AnthropicCommandHook(
            command=f"{PY} {_fpath('echo_stdin.py')}",
            hook_type=HookType.PRE_TOOL,
            matcher="Edit",
        )
        monkeypatch.setenv("ECHO_OUT", str(out))
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is True
        assert not out.exists()


# ---------------------------------------------------------------------------
# Placeholders + env vars (plan Section 7 step 2.2)
# ---------------------------------------------------------------------------


class TestPlaceholdersAndEnv:
    @pytest.mark.asyncio
    async def test_env_vars_exported(self, mock_coder, tmp_path):
        """CLAUDE_* variables reach the subprocess environment."""
        out = tmp_path / "env.txt"
        plugin_dir = tmp_path / "plugin"
        plugin_dir.mkdir()
        command = f"{PY} {_fpath('env_probe.py')} \"{out}\""
        hook = AnthropicCommandHook(
            command=command, hook_type=HookType.START, plugin_root=str(plugin_dir)
        )
        assert await hook.execute(mock_coder, {}) is True
        content = out.read_text(encoding="utf-8")
        assert f"PROJECT={mock_coder.root}" in content
        assert f"PLUGIN={plugin_dir}" in content

    @pytest.mark.asyncio
    async def test_placeholder_substitution_in_command(self, mock_coder, tmp_path):
        """CLAUDE_PLUGIN_ROOT placeholder inside the command string is replaced."""
        import shutil

        out = tmp_path / "ph.txt"
        plugin_dir = tmp_path / "plg"
        plugin_dir.mkdir()
        # Script path passed via the ${CLAUDE_PLUGIN_ROOT} placeholder itself
        command = f'{PY} "$' + '{CLAUDE_PLUGIN_ROOT}' + f'/env_probe.py" "{out}"'
        # Copy env_probe.py into the plugin dir so the substituted path exists
        shutil.copy(FIXTURES_DIR / "env_probe.py", plugin_dir / "env_probe.py")
        hook = AnthropicCommandHook(
            command=command, hook_type=HookType.START, plugin_root=str(plugin_dir)
        )
        assert await hook.execute(mock_coder, {}) is True
        assert out.exists()
        assert f"PROJECT={mock_coder.root}" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Coexistence (plan Section 5.6)
# ---------------------------------------------------------------------------


class TestCoexistence:
    def test_all_three_formats_share_one_registry(self, registry, load_fixture):
        """Python, cecli YAML, and Anthropic JSON hooks coexist by name."""
        from cecli.hooks.base import BaseHook

        # cecli YAML format
        registry.load_hooks_from_json(
            json.dumps({"hooks": {"start": [{"name": "yaml_hook", "command": "echo"}]}})
        )
        # Anthropic JSON format
        registry.load_anthropic_config(load_fixture("total_war_modding_hooks.json"))
        # Python hook (class-name default)

        class PySessionHook(BaseHook):
            type = HookType.START

            async def execute(self, coder, metadata):
                return True

        registry.hook_manager.register_hook(PySessionHook())

        assert registry.hook_manager.hook_exists("yaml_hook")
        assert registry.hook_manager.hook_exists("PySessionHook")
        anthropic_names = [
            n for n in registry.hook_manager._hooks_by_name if n.startswith("anthropic:")
        ]
        assert len(anthropic_names) == 1

    def test_shared_priority_ordering(self, registry):
        """Hooks of the same type sort by shared priority across formats."""
        from cecli.hooks.base import BaseHook

        class PyHigh(BaseHook):  # priority 1 -> runs first
            type = HookType.PRE_TOOL

            async def execute(self, coder, metadata):
                return True

        registry.hook_manager.register_hook(PyHigh(priority=1))
        registry.load_anthropic_config(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo", "priority": 9}]}
                    ]
                }
            }
        )
        hooks = registry.hook_manager.get_hooks("pre_tool")
        priorities = [h.priority for h in hooks]
        assert priorities == sorted(priorities)
        assert hooks[0].name == "PyHigh"

    def test_subagent_stop_hidden_from_primary(self, registry):
        """SubagentStop hooks only match sub-agent coders (parent_uuid set)."""
        registry.load_anthropic_config(
            {"hooks": {"SubagentStop": [{"hooks": [{"type": "command", "command": "echo"}]}]}}
        )
        (hook,) = registry.hook_manager.get_hooks("end")
        primary = MockCoder()
        subagent = MockCoder(parent_uuid="parent-1")
        assert registry.hook_manager._hook_matches(hook, "end", primary, {}) is False
        assert registry.hook_manager._hook_matches(hook, "end", subagent, {}) is True
