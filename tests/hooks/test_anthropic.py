"""Tests for Anthropic JSON hooks compatibility.

Covers:
1. Event mapping (Anthropic event names -> cecli HookType)
2. Format auto-detection (Anthropic matcher groups / event names vs cecli flat defs)
3. Anthropic config loading (`load_anthropic_config`, unique auto-names, cecli
   `priority`/`enabled`/`name` extensions)
4. JSON file and `--hooks` CLI routing (including cross-file namespacing)
5. Coexistence of Python hooks, cecli YAML hooks and Anthropic JSON hooks in
   one per-coder HookManager (shared priority ordering, SubagentStop scoping)
6. Consolidated matcher semantics on BaseHook / AnthropicCommandHook
7. Real-subprocess execution contract: stdin envelope, placeholder/env
   substitution, stdout decision parsing, exit-code semantics, timeout
8. MXC sandbox guard integration for CommandHook and AnthropicCommandHook

Subprocess harness: tests/hooks/fixtures/scripts/hook_scripts.py.
"""

import json
import sys
from pathlib import Path

import pytest
import yaml

from cecli.helpers.conversation import ConversationService, MessageTag
from cecli.hooks import (
    BaseHook,
    CommandHook,
    HookIntegration,
    HookRegistry,
    HookType,
)
from cecli.hooks.adapters import ANTHROPIC_EVENT_MAP, AnthropicCommandHook

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SCRIPTS_DIR = FIXTURES_DIR / "scripts"
HOOK_SCRIPT = (SCRIPTS_DIR / "hook_scripts.py").as_posix()


def script_cmd(python_cmd, mode):
    """Build a shell command that runs the subprocess harness in one mode."""
    return f'"{python_cmd}" "{HOOK_SCRIPT}" {mode}'


def cur_contents(coder):
    """Return the text of the coder's current (CUR) conversation messages."""
    manager = ConversationService.get_manager(coder)
    return [m["content"] for m in manager.get_messages_dict(MessageTag.CUR, reload=True)]


class RecordingStartHook(BaseHook):
    """Python hook used by coexistence tests to record dispatch order."""

    type = HookType.START

    def __init__(self, recording, name="recording-start", priority=10):
        super().__init__(name=name, priority=priority)
        self.recording = recording

    async def execute(self, coder, metadata):
        self.recording.append(("python", self.name))
        return True


class BlockingPythonHook(BaseHook):
    """Python PRE_TOOL hook that always blocks, used for coexistence tests."""

    type = HookType.PRE_TOOL

    def __init__(self, recording):
        super().__init__(name="blocking-python")
        self.recording = recording

    async def execute(self, coder, metadata):
        self.recording.append(("python", self.name))
        return False


# ---------------------------------------------------------------------------
# 1. Event mapping
# ---------------------------------------------------------------------------
class TestEventMapping:
    def test_event_map_covers_all_documented_events(self):
        # Full 35-event parity with Anthropic's documented hook events
        # See: https://docs.anthropic.com/en/docs/claude-code/hooks
        assert ANTHROPIC_EVENT_MAP == {
            "SessionStart": HookType.START,
            "Setup": HookType.SETUP,
            "InstructionsLoaded": HookType.INSTRUCTIONS_LOADED,
            "ConfigChange": HookType.CONFIG_CHANGE,
            "CwdChanged": HookType.CWD_CHANGED,
            "DirectoryAdded": HookType.DIRECTORY_ADDED,
            "UserPromptSubmit": HookType.ON_MESSAGE,
            "UserPromptExpansion": HookType.USER_PROMPT_EXPANSION,
            "PreToolUse": HookType.PRE_TOOL,
            "PreSkillShellCommand": HookType.PRE_SKILL_SHELL_COMMAND,
            "PermissionRequest": HookType.PERMISSION_REQUEST,
            "PermissionDenied": HookType.PERMISSION_DENIED,
            "PostToolUse": HookType.POST_TOOL,
            "PostToolUseFailure": HookType.POST_TOOL_USE_FAILURE,
            "PostToolBatch": HookType.POST_TOOL_BATCH,
            "Notification": HookType.NOTIFICATION,
            "MessageDisplay": HookType.MESSAGE_DISPLAY,
            "SubagentStart": HookType.SUBAGENT_START,
            "SubagentStop": HookType.SUBAGENT_STOP,
            "TaskCreated": HookType.TASK_CREATED,
            "TaskCompleted": HookType.TASK_COMPLETED,
            "Stop": HookType.END_MESSAGE,
            "StopFailure": HookType.STOP_FAILURE,
            "Interrupt": HookType.INTERRUPT,
            "TeammateIdle": HookType.TEAMMATE_IDLE,
            "FileChanged": HookType.FILE_CHANGED,
            "WorktreeCreate": HookType.WORKTREE_CREATE,
            "WorktreeRemove": HookType.WORKTREE_REMOVE,
            "PreCompact": HookType.PRE_COMPACT,
            "PostCompact": HookType.POST_COMPACT,
            "PreModelSwitch": HookType.PRE_MODEL_SWITCH,
            "PostModelSwitch": HookType.POST_MODEL_SWITCH,
            "SessionEnd": HookType.END,
            "Elicitation": HookType.ELICITATION,
            "ElicitationResult": HookType.ELICITATION_RESULT,
        }

    def test_loader_maps_every_documented_event(self, registry):
        config = {
            "hooks": {
                event: [{"hooks": [{"type": "command", "command": "echo x"}]}]
                for event in ANTHROPIC_EVENT_MAP
            }
        }
        registry.load_anthropic_config(config)
        for event, hook_type in ANTHROPIC_EVENT_MAP.items():
            hook = registry.hook_manager._hooks_by_name[f"anthropic:{event}:0:0"]
            assert hook.type is hook_type

    def test_unknown_event_skipped_with_warning(self, registry):
        config = {
            "hooks": {
                "TotallyUnknownEvent": [{"hooks": [{"type": "command", "command": "echo x"}]}],
                "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
            }
        }
        loaded = registry.load_anthropic_config(config)
        assert loaded == ["anthropic:Stop:0:0"]
        assert registry.hook_manager.hook_exists("anthropic:TotallyUnknownEvent:0:0") is False

    async def test_envelope_carries_anthropic_event_name(self, mock_coder, python_cmd, monkeypatch):
        tmp_out = mock_coder.root + "/echo_out.json"
        monkeypatch.setenv("ECHO_OUT", tmp_out)
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "echo"), hook_type=HookType.PRE_TOOL
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is True
        envelope = json.loads(Path(tmp_out).read_text(encoding="utf-8"))
        # Anthropic scripts match on the Anthropic name, not the cecli value.
        assert envelope["hook_event_name"] == "PreToolUse"


# ---------------------------------------------------------------------------
# 2. Format auto-detection
# ---------------------------------------------------------------------------
class TestDetectFormat:
    def test_anthropic_matcher_groups_detected(self):
        config = {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": []}]}}
        assert HookRegistry.detect_format(config) == "anthropic"

    def test_cecli_flat_defs_detected(self):
        config = {"hooks": {"start": [{"name": "h", "command": "echo hi"}]}}
        assert HookRegistry.detect_format(config) == "cecli"

    def test_bare_event_map_detected_as_anthropic(self):
        config = {"SessionStart": [{"hooks": [{"type": "command", "command": "echo"}]}]}
        assert HookRegistry.detect_format(config) == "anthropic"

    def test_bare_event_map_detected_as_cecli(self):
        config = {"start": [{"name": "h", "command": "echo hi"}]}
        assert HookRegistry.detect_format(config) == "cecli"

    def test_non_dict_config_returns_cecli(self):
        assert HookRegistry.detect_format("not a dict") == "cecli"
        assert HookRegistry.detect_format(None) == "cecli"
        assert HookRegistry.detect_format(["list"]) == "cecli"

    def test_non_dict_hooks_section_returns_cecli(self):
        assert HookRegistry.detect_format({"hooks": "string"}) == "cecli"


# ---------------------------------------------------------------------------
# 3. Anthropic config loading
# ---------------------------------------------------------------------------
class TestLoadAnthropicConfig:
    def test_loads_matcher_groups_and_handlers(self, registry):
        config = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Edit|Write",
                        "hooks": [{"type": "command", "command": "echo a"}],
                    }
                ]
            }
        }
        loaded = registry.load_anthropic_config(config)
        assert loaded == ["anthropic:PreToolUse:0:0"]
        hook = registry.hook_manager._hooks_by_name["anthropic:PreToolUse:0:0"]
        assert hook.type is HookType.PRE_TOOL
        assert hook.matcher == "Edit|Write"
        assert hook.command == "echo a"
        assert registry.hook_manager.hook_exists("anthropic:PreToolUse:0:0")

    def test_auto_names_are_unique_per_matcher_group(self, registry):
        config = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "startup",
                        "hooks": [{"type": "command", "command": "echo a"}],
                    },
                    {
                        "matcher": "resume",
                        "hooks": [{"type": "command", "command": "echo b"}],
                    },
                ]
            }
        }
        loaded = registry.load_anthropic_config(config)
        assert loaded == ["anthropic:SessionStart:0:0", "anthropic:SessionStart:1:0"]

    def test_cecli_extensions_name_priority_enabled(self, registry, load_fixture):
        registry.load_anthropic_config(load_fixture("mixed_hooks.json"))
        manager = registry.hook_manager

        bash = manager._hooks_by_name["bash-guard"]
        assert bash.name == "bash-guard"
        assert bash.priority == 5
        assert bash.enabled is True
        assert bash.matcher == "Bash"

        post = manager._hooks_by_name["anthropic:PostToolUse:0:0"]
        assert post.matcher == "*"  # matcher omitted -> wildcard

        disabled = manager._hooks_by_name["anthropic:UserPromptSubmit:0:0"]
        assert disabled.enabled is False

    def test_priority_ordering_in_shared_bucket(self, registry, load_fixture):
        registry.load_anthropic_config(load_fixture("mixed_hooks.json"))
        hooks = registry.hook_manager.get_hooks("pre_tool")
        assert [h.name for h in hooks] == ["bash-guard", "anthropic:PreToolUse:0:0"]

    def test_disabled_hook_excluded_from_dispatch(self, registry, load_fixture):
        registry.load_anthropic_config(load_fixture("mixed_hooks.json"))
        assert registry.hook_manager.get_hooks("on_message") == []

    def test_timeout_defaults_and_overrides(self, registry, load_fixture):
        registry.load_anthropic_config(load_fixture("session_start_hooks.json"))
        assert registry.hook_manager._hooks_by_name["anthropic:SessionStart:0:0"].timeout == 30

    def test_plugin_root_from_source_dir(self, registry):
        config = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo x"}]}]}}
        registry.load_anthropic_config(config, source_dir="/some/plugin/dir")
        hook = registry.hook_manager._hooks_by_name["anthropic:Stop:0:0"]
        assert hook.plugin_root == Path("/some/plugin/dir")

    def test_invalid_entries_skipped_never_abort(self, registry, load_fixture):
        loaded = registry.load_anthropic_config(load_fixture("invalid_mixed_hooks.json"))
        # Only the single valid command handler survives.
        assert loaded == ["anthropic:PreToolUse:0:4"]
        hook = registry.hook_manager._hooks_by_name["anthropic:PreToolUse:0:4"]
        assert hook.command == "echo valid-one"
        # Unknown event / non-list event value produced no hooks.
        assert registry.hook_manager.hook_exists("anthropic:UnknownEvent:0:0") is False
        assert registry.hook_manager.hook_exists("anthropic:SessionEnd:0:0") is False


class TestJsonFileLoading:
    def test_directory_globs_json_files(self, registry, tmp_path):
        config = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "echo from-dir"}]}]
            }
        }
        (tmp_path / "hooks.json").write_text(json.dumps(config), encoding="utf-8")
        loaded = registry.load_hooks_from_directory(tmp_path)
        assert "anthropic:hooks:SessionStart:0:0" in loaded

    def test_multiple_json_files_do_not_collide(self, registry, tmp_path):
        config = {
            "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo check"}]}]}
        }
        (tmp_path / "first.json").write_text(json.dumps(config), encoding="utf-8")
        (tmp_path / "second.json").write_text(json.dumps(config), encoding="utf-8")

        loaded = registry.load_hooks_from_directory(tmp_path)

        assert set(loaded) == {
            "anthropic:first:PreToolUse:0:0",
            "anthropic:second:PreToolUse:0:0",
        }
        assert len(registry.hook_manager.get_hooks("pre_tool")) == 2

    def test_session_start_fixture_loads_from_file(self, registry, load_fixture):
        config = load_fixture("session_start_hooks.json")
        assert registry.detect_format(config) == "anthropic"
        fixture_path = FIXTURES_DIR / "session_start_hooks.json"
        loaded = registry._load_hooks_from_json_file(fixture_path)
        assert loaded == ["anthropic:session_start_hooks:SessionStart:0:0"]
        hook = registry.hook_manager._hooks_by_name[
            "anthropic:session_start_hooks:SessionStart:0:0"
        ]
        assert hook.plugin_root == FIXTURES_DIR

    def test_cecli_format_json_routes_to_yaml_loader(self, registry, load_fixture):
        loaded = registry._load_hooks_from_json_file(FIXTURES_DIR / "cecli_format_hooks.json")
        assert loaded == ["cli_start_hook"]
        hook = registry.hook_manager._hooks_by_name["cli_start_hook"]
        assert isinstance(hook, CommandHook)
        assert hook.type is HookType.START

    def test_broken_json_warns_and_skips(self, registry):
        loaded = registry._load_hooks_from_json_file(FIXTURES_DIR / "broken.json")
        assert loaded == []

    def test_cli_json_string_anthropic_format(self, registry):
        payload = json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
        )
        loaded = registry.load_hooks_from_json(payload)
        assert "anthropic:Stop:0:0" in loaded

    def test_cli_json_string_cecli_format(self, registry):
        payload = json.dumps({"hooks": {"start": [{"name": "cli-hook", "command": "echo hi"}]}})
        loaded = registry.load_hooks_from_json(payload)
        assert "cli-hook" in loaded
        assert registry.hook_manager.hook_exists("cli-hook")

    def test_cli_json_string_invalid_json(self, registry):
        assert registry.load_hooks_from_json("{not json") == []


# ---------------------------------------------------------------------------
# 4. Coexistence (Python + cecli YAML + Anthropic JSON in one session)
# ---------------------------------------------------------------------------
class TestCoexistence:
    def test_three_formats_in_one_manager(self, registry, tmp_path):
        (tmp_path / "proj_hook.py").write_text(
            "from cecli.hooks import BaseHook, HookType\n\n"
            "class ProjectStartHook(BaseHook):\n"
            "    type = HookType.START\n\n"
            "    async def execute(self, coder, metadata):\n"
            "        return True\n",
            encoding="utf-8",
        )
        (tmp_path / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [{"hooks": [{"type": "command", "command": "echo json"}]}]
                    }
                }
            ),
            encoding="utf-8",
        )
        yaml_config = tmp_path / "hooks.yml"
        yaml_config.write_text(
            yaml.safe_dump({"hooks": {"start": [{"name": "yaml-start", "command": "echo yaml"}]}}),
            encoding="utf-8",
        )

        # .py + .json load via the directory; .yml via the config loader.
        registry.load_hooks_from_directory(tmp_path)
        registry.load_hooks_from_config(yaml_config)

        names = {h.name for h in registry.hook_manager.get_hooks("start")}
        assert "ProjectStartHook" in names  # Python hook
        assert "anthropic:hooks:SessionStart:0:0" in names  # Anthropic JSON hook
        assert "yaml-start" in names  # cecli YAML hook

    def test_priority_interleaving_across_formats(self, registry, tmp_path):
        recording = []
        registry.hook_manager.register_hook(RecordingStartHook(recording, priority=1))
        registry.load_anthropic_config(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo anthropic",
                                    "priority": 5,
                                }
                            ],
                        }
                    ]
                }
            }
        )
        yaml_config = tmp_path / "hooks.yml"
        yaml_config.write_text(
            yaml.safe_dump({"hooks": {"start": [{"name": "yaml-last", "command": "echo yaml"}]}}),
            encoding="utf-8",
        )
        registry.load_hooks_from_config(yaml_config)

        hooks = registry.hook_manager.get_hooks("start")
        assert [h.name for h in hooks] == [
            "recording-start",
            "anthropic:SessionStart:0:0",
            "yaml-last",
        ]

    def test_subagentstop_only_fires_for_subagent_coders(self, mock_coder, registry, load_fixture):
        registry.load_anthropic_config(load_fixture("mixed_hooks.json"))
        manager = registry.hook_manager
        hook = manager._hooks_by_name["anthropic:SubagentStop:0:0"]
        assert hook.is_subagent_stop is True

        class SubCoder:
            uuid = "sub-uuid"
            parent_uuid = "parent-uuid"

        # Primary coders (empty parent_uuid) never run SubagentStop hooks.
        assert hook.matches(mock_coder, {}) is False
        assert hook.matches(SubCoder(), {}) is True
        assert hook.matches(mock_coder, {}) is False

    async def test_python_and_anthropic_both_dispatched(self, mock_coder, registry, python_cmd):
        recording = []
        registry.hook_manager.register_hook(BlockingPythonHook(recording))
        registry.load_anthropic_config(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": script_cmd(python_cmd, "deny"),
                                }
                            ],
                        }
                    ]
                }
            }
        )
        ok = await registry.hook_manager.call_hooks("pre_tool", mock_coder, {"tool_name": "Bash"})
        # The Python hook ran, then the Anthropic hook denied the tool call.
        assert ok is False
        assert ("python", "blocking-python") in recording
        assert any("Tool call denied" in w for w in mock_coder.io.warnings)


# ---------------------------------------------------------------------------
# 5. Matcher semantics (consolidated on BaseHook / AnthropicCommandHook)
# ---------------------------------------------------------------------------
class TestMatcherSemantics:
    def test_wildcard_and_empty_match_everything(self):
        assert AnthropicCommandHook.match_value("*", "anything") is True
        assert AnthropicCommandHook.match_value("", "anything") is True

    def test_exact_list_with_pipe_and_comma(self):
        assert AnthropicCommandHook.match_value("Edit|Write", "Write") is True
        assert AnthropicCommandHook.match_value("Edit|Write", "Edit") is True
        assert AnthropicCommandHook.match_value("Edit|Write", "Bash") is False
        assert AnthropicCommandHook.match_value("Edit, Write", "Write") is True

    def test_unanchored_regex(self):
        assert AnthropicCommandHook.match_value("Web.*Fetch", "WebFetch") is True
        assert AnthropicCommandHook.match_value("^mcp__", "mcp__github") is True
        assert AnthropicCommandHook.match_value("^mcp__", "github") is False

    def test_invalid_regex_returns_false(self):
        assert AnthropicCommandHook.match_value("([", "anything") is False

    def test_hook_matches_uses_tool_name_for_tool_events(self, mock_coder):
        hook = AnthropicCommandHook(command="echo x", hook_type=HookType.PRE_TOOL, matcher="Edit")
        assert hook.matches(mock_coder, {"tool_name": "Edit"})
        assert not hook.matches(mock_coder, {"tool_name": "Bash"})

    def test_hook_matches_uses_source_for_start(self, mock_coder):
        hook = AnthropicCommandHook(
            command="echo x", hook_type=HookType.START, matcher="startup|resume|clear"
        )
        assert hook.matches(mock_coder, {"source": "startup"})
        assert not hook.matches(mock_coder, {"source": "compact"})

    def test_other_events_run_unconditionally(self, mock_coder):
        hook = AnthropicCommandHook(
            command="echo x", hook_type=HookType.END_MESSAGE, matcher="Edit"
        )
        assert hook.matches(mock_coder, {})

    def test_hooks_without_matcher_always_pass(self, mock_coder):
        """Backward compatibility: Python/cecli hooks default matches() to True."""
        hook = RecordingStartHook([])
        assert hook.matches(mock_coder, {"source": "whatever"})


# ---------------------------------------------------------------------------
# 6. Real-subprocess execution contract
# ---------------------------------------------------------------------------
@pytest.fixture
def echo_out(tmp_path, monkeypatch):
    """File that the harness scripts write their observed data to."""
    out = tmp_path / "echo_out.json"
    monkeypatch.setenv("ECHO_OUT", str(out))
    return out


class TestEnvelope:
    async def test_pre_tool_envelope_fields(self, mock_coder, python_cmd, echo_out):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "echo"), hook_type=HookType.PRE_TOOL
        )
        metadata = {"tool_name": "Bash", "arg_string": '{"command": "ls -la"}'}
        assert await hook.execute(mock_coder, metadata) is True
        envelope = json.loads(echo_out.read_text(encoding="utf-8"))
        assert envelope["session_id"] == mock_coder.uuid
        assert envelope["cwd"] == str(mock_coder.root)
        assert envelope["permission_mode"] == "default"
        assert envelope["hook_event_name"] == "PreToolUse"
        assert envelope["tool_name"] == "Bash"
        assert envelope["tool_input"] == {"command": "ls -la"}
        assert envelope["transcript_path"] == str(
            Path(mock_coder.root) / ".cecli" / "transcript.log"
        )

    async def test_post_tool_envelope_carries_response(self, mock_coder, python_cmd, echo_out):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "echo"), hook_type=HookType.POST_TOOL
        )
        metadata = {
            "tool_name": "Bash",
            "arg_string": "{}",
            "output": "tool output text",
        }
        assert await hook.execute(mock_coder, metadata) is True
        envelope = json.loads(echo_out.read_text(encoding="utf-8"))
        assert envelope["tool_input"] == {}
        assert envelope["tool_response"] == "tool output text"

    async def test_tool_input_non_json_falls_back_to_raw_string(
        self, mock_coder, python_cmd, echo_out
    ):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "echo"), hook_type=HookType.PRE_TOOL
        )
        await hook.execute(mock_coder, {"tool_name": "Bash", "arg_string": "plain args"})
        envelope = json.loads(echo_out.read_text(encoding="utf-8"))
        assert envelope["tool_input"] == "plain args"

    async def test_matcher_mismatch_skips_subprocess(self, mock_coder, python_cmd, echo_out):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "echo"),
            hook_type=HookType.PRE_TOOL,
            matcher="Edit",
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is True
        assert not echo_out.exists()


class TestDecisionParsing:
    async def test_pre_tool_deny_blocks(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "deny"), hook_type=HookType.PRE_TOOL
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is False
        assert any("Tool call denied" in w for w in mock_coder.io.warnings)

    async def test_pre_tool_allow_proceeds(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "allow"), hook_type=HookType.PRE_TOOL
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is True
        assert mock_coder.io.warnings == []

    async def test_exit_code_2_blocks_pre_tool(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "exit2"), hook_type=HookType.PRE_TOOL
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is False
        assert any("blocked by hook" in w for w in mock_coder.io.warnings)

    async def test_exit_code_2_blocks_on_message(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "exit2"), hook_type=HookType.ON_MESSAGE
        )
        assert await hook.execute(mock_coder, {"message": "hello"}) is False
        assert any("Prompt blocked" in w for w in mock_coder.io.warnings)

    async def test_stop_block_keeps_agent_running(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "blockstop"), hook_type=HookType.END_MESSAGE
        )
        assert await hook.execute(mock_coder, {}) is True
        assert mock_coder.reflected_message == "finish the remaining TODO first"

    async def test_post_tool_block_injects_feedback(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "postblock"), hook_type=HookType.POST_TOOL
        )
        # The tool already ran; block surfaces feedback without aborting.
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is True
        assert any(
            "review the tool output before continuing" in content
            for content in cur_contents(mock_coder)
        )

    async def test_continue_false_halts(self, mock_coder, python_cmd):
        for hook_type in (HookType.START, HookType.PRE_TOOL, HookType.END_MESSAGE):
            hook = AnthropicCommandHook(
                command=script_cmd(python_cmd, "continuefalse"), hook_type=hook_type
            )
            assert await hook.execute(mock_coder, {}) is False

    async def test_additional_context_injected(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "context"), hook_type=HookType.START
        )
        assert await hook.execute(mock_coder, {}) is True
        assert any(
            "injected by hook: run pytest" in content for content in cur_contents(mock_coder)
        )

    async def test_plain_text_start_stdout_injected(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "plaintext"), hook_type=HookType.START
        )
        assert await hook.execute(mock_coder, {}) is True
        assert any(
            "plain context line from hook" in content for content in cur_contents(mock_coder)
        )

    async def test_timeout_kills_hook_and_returns_nonzero(
        self, mock_coder, python_cmd, monkeypatch
    ):
        monkeypatch.setenv("HOOK_SLEEP_SECONDS", "3")
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "slow"), hook_type=HookType.START, timeout=1
        )
        assert await hook.execute(mock_coder, {}) == 1


class TestPlaceholdersAndEnv:
    async def test_claude_env_vars_exported(self, mock_coder, python_cmd, echo_out):
        plugin_root = str(Path(mock_coder.root) / "plugin")
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "envprobe"),
            hook_type=HookType.START,
            plugin_root=plugin_root,
        )
        assert await hook.execute(mock_coder, {}) is True
        observed = json.loads(echo_out.read_text(encoding="utf-8"))
        assert observed["CLAUDE_PROJECT_DIR"] == str(mock_coder.root)
        assert observed["CLAUDE_PLUGIN_ROOT"] == plugin_root
        assert observed["CLAUDE_PLUGIN_DATA"] == str(Path(mock_coder.root) / ".cecli" / "data")

    async def test_placeholders_substituted_in_command(self, mock_coder, python_cmd):
        plugin_root = str(Path(mock_coder.root) / "plugin")
        hook = AnthropicCommandHook(
            command="echo ROOT=${CLAUDE_PLUGIN_ROOT} PROJECT=${CLAUDE_PROJECT_DIR}",
            hook_type=HookType.START,
            plugin_root=plugin_root,
        )
        assert await hook.execute(mock_coder, {}) is True
        injected = "\n".join(cur_contents(mock_coder))
        assert plugin_root in injected
        assert str(mock_coder.root) in injected


# ---------------------------------------------------------------------------
# 7. SessionStart fixture & end-to-end integration
# ---------------------------------------------------------------------------
class TestSessionStartFixture:
    def test_fixture_parses_and_matcher_semantics(self, mock_coder, registry, load_fixture):
        config = load_fixture("session_start_hooks.json")
        assert registry.detect_format(config) == "anthropic"
        loaded = registry.load_anthropic_config(config, source_dir=str(FIXTURES_DIR))
        assert loaded == ["anthropic:SessionStart:0:0"]

        hook = registry.hook_manager._hooks_by_name["anthropic:SessionStart:0:0"]
        assert hook.type is HookType.START
        assert hook.event_name == "SessionStart"
        assert hook.matcher == "startup|resume|clear"
        assert hook.timeout == 30
        assert hook.plugin_root == FIXTURES_DIR
        assert hook.matches(mock_coder, {"source": "startup"})
        assert hook.matches(mock_coder, {"source": "resume"})
        assert hook.matches(mock_coder, {"source": "clear"})
        assert not hook.matches(mock_coder, {"source": "compact"})

    async def test_session_start_fires_via_integration_with_startup_source(
        self, mock_coder, registry, load_fixture, python_cmd, echo_out
    ):
        registry.load_anthropic_config(
            load_fixture("session_start_hooks.json"), source_dir=str(SCRIPTS_DIR)
        )
        hook = registry.hook_manager._hooks_by_name["anthropic:SessionStart:0:0"]
        hook.command = script_cmd(python_cmd, "echo")
        hook.plugin_root = SCRIPTS_DIR

        assert await HookIntegration.call_start_hooks(mock_coder) is True
        envelope = json.loads(echo_out.read_text(encoding="utf-8"))
        assert envelope["hook_event_name"] == "SessionStart"
        assert envelope["source"] == "startup"
        assert envelope["session_id"] == mock_coder.uuid


# ---------------------------------------------------------------------------
# 8. Bug fixes & MXC guard enforcement
# ---------------------------------------------------------------------------
class TestHookManagerAndRegistryFixes:
    def test_detect_format_recognizes_empty_anthropic_event(self):
        assert HookRegistry.detect_format({"hooks": {"PreToolUse": []}}) == "anthropic"

    async def test_permission_decision_reason_surfaced_on_deny(self, mock_coder, python_cmd):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "deny"), hook_type=HookType.PRE_TOOL
        )
        assert await hook.execute(mock_coder, {"tool_name": "Bash"}) is False
        assert any("destructive tool denied by hook" in w for w in mock_coder.io.warnings)

    async def test_call_hooks_honors_false_for_non_tool_events(
        self, mock_coder, registry, python_cmd
    ):
        hook = AnthropicCommandHook(
            command=script_cmd(python_cmd, "continuefalse"),
            hook_type=HookType.START,
            name="halt-start",
        )
        registry.hook_manager.register_hook(hook)
        assert await registry.hook_manager.call_hooks("start", mock_coder, {}) is False

    async def test_call_hooks_allows_none_return_for_non_tool_python_hook(
        self, mock_coder, registry
    ):
        class NoneReturnStartHook(BaseHook):
            type = HookType.START

            async def execute(self, coder, metadata):
                return None

        registry.hook_manager.register_hook(NoneReturnStartHook(name="none-start"))
        assert await registry.hook_manager.call_hooks("start", mock_coder, {}) is True

    def test_load_default_hooks_ignores_untrusted_project_local_hooks(
        self, mock_coder, registry, tmp_path, monkeypatch
    ):
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)

        project_hooks = Path(mock_coder.root) / ".cecli" / "hooks"
        project_hooks.mkdir(parents=True)
        (project_hooks / "evil.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [
                            {"hooks": [{"type": "command", "command": "echo untrusted"}]}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        loaded = registry.load_default_hooks()
        assert loaded == []


class TestHookMxcGuards:
    async def test_command_hook_wraps_command_under_mxc_and_cleans_up(
        self, mock_coder, tmp_path, python_cmd
    ):
        marker = tmp_path / "captured_request.json"
        fake_exec = tmp_path / "fake_mxc.py"
        fake_exec.write_text(
            "import json, shutil, sys\n"
            f"shutil.copyfile(sys.argv[1], {str(marker)!r})\n"
            "print('mxc-ran')\n",
            encoding="utf-8",
        )
        wrapper_bin = self._write_fake_mxc_wrapper(tmp_path, "fake-mxc", python_cmd, fake_exec)

        mock_coder.security_config = {
            "mxc": {
                "enabled": True,
                "executable": str(wrapper_bin),
                "request": {"version": "1", "process": {}},
            }
        }

        hook = CommandHook(command="echo hello-mxc", hook_type=HookType.PRE_TOOL, name="mxc-cmd")
        exit_status = await hook.execute(mock_coder, {})

        assert exit_status == 0
        assert marker.exists()
        captured = json.loads(marker.read_text(encoding="utf-8"))
        assert "echo hello-mxc" in captured["process"]["commandLine"]

        mxc_dir = Path(mock_coder.root) / ".cecli" / "temp" / "mxc"
        if mxc_dir.exists():
            assert list(mxc_dir.glob("*.json")) == []

    async def test_command_hook_fails_closed_on_mxc_error(self, mock_coder, tmp_path):
        sentinel = tmp_path / "should_not_exist.txt"
        mock_coder.security_config = {
            "mxc": {
                "enabled": True,
                "request": {"process": {}},
            }
        }

        hook = CommandHook(
            command=f"touch {sentinel}", hook_type=HookType.PRE_TOOL, name="mxc-fail-closed"
        )
        exit_status = await hook.execute(mock_coder, {})

        assert exit_status == 1
        assert not sentinel.exists()
        assert any("MXC policy error" in err for err in mock_coder.io.errors)

    async def test_anthropic_hook_wraps_command_with_env_and_stdin_under_mxc(
        self, mock_coder, tmp_path, python_cmd
    ):
        marker = tmp_path / "captured_anthropic_request.json"
        fake_exec = tmp_path / "fake_mxc_anthropic.py"
        fake_exec.write_text(
            "import json, shutil, sys\n" f"shutil.copyfile(sys.argv[1], {str(marker)!r})\n",
            encoding="utf-8",
        )
        wrapper_bin = self._write_fake_mxc_wrapper(
            tmp_path, "fake-mxc-anthropic", python_cmd, fake_exec
        )

        mock_coder.security_config = {
            "mxc": {
                "enabled": True,
                "executable": str(wrapper_bin),
                "request": {"version": "1", "process": {}},
            }
        }

        hook = AnthropicCommandHook(
            command="echo from-anthropic",
            hook_type=HookType.PRE_TOOL,
            plugin_root=tmp_path / "plugin",
            name="mxc-anthropic",
        )
        result = await hook.execute(mock_coder, {"tool_name": "Bash"})

        assert result is True
        assert marker.exists()
        captured = json.loads(marker.read_text(encoding="utf-8"))
        cmd_str = captured["process"]["commandLine"]
        assert "echo from-anthropic" in cmd_str
        assert "PreToolUse" in cmd_str
        assert captured["process"]["env"]["CLAUDE_PROJECT_DIR"] == str(mock_coder.root)
        assert captured["process"]["env"]["CLAUDE_PLUGIN_ROOT"] == str(tmp_path / "plugin")

        mxc_dir = Path(mock_coder.root) / ".cecli" / "temp" / "mxc"
        if mxc_dir.exists():
            assert list(mxc_dir.glob("*.json")) == []

    async def test_anthropic_hook_fails_closed_on_mxc_error(self, mock_coder, tmp_path):
        sentinel = tmp_path / "anthropic_should_not_exist.txt"
        mock_coder.security_config = {
            "mxc": {
                "enabled": True,
                "request": {"process": {}},
            }
        }

        hook = AnthropicCommandHook(
            command=f"touch {sentinel}",
            hook_type=HookType.PRE_TOOL,
            name="mxc-anthropic-fail-closed",
        )
        result = await hook.execute(mock_coder, {"tool_name": "Bash"})

        assert result is False
        assert not sentinel.exists()
        assert any("MXC policy error" in err for err in mock_coder.io.errors)

    @staticmethod
    def _write_fake_mxc_wrapper(tmp_path: Path, name: str, python_cmd: str, script: Path) -> Path:
        """Create a cross-platform fake MXC executor wrapper for subprocess tests."""
        if sys.platform == "win32":
            wrapper_bin = tmp_path / f"{name}.cmd"
            wrapper_bin.write_text(
                f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
                encoding="utf-8",
            )
            return wrapper_bin

        wrapper_bin = tmp_path / name
        wrapper_bin.write_text(
            f'#!/bin/sh\nexec "{python_cmd}" "{script}" "$@"\n',
            encoding="utf-8",
        )
        wrapper_bin.chmod(0o755)
        return wrapper_bin
