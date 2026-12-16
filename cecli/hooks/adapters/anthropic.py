"""Anthropic JSON hooks format support for cecli."""

import asyncio
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

from cecli.helpers import mxc
from cecli.hooks.base import BaseHook
from cecli.hooks.types import HookType
ANTHROPIC_EVENT_MAP = {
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
    "FileChanged": HookType.FILE_CHANGED,
    "WorktreeCreate": HookType.WORKTREE_CREATE,
    "WorktreeRemove": HookType.WORKTREE_REMOVE,
    "PreCompact": HookType.PRE_COMPACT,
    "PostCompact": HookType.POST_COMPACT,
    "PreModelSwitch": HookType.PRE_MODEL_SWITCH,
    "PostModelSwitch": HookType.POST_MODEL_SWITCH,
    "Stop": HookType.END_MESSAGE,
    "StopFailure": HookType.STOP_FAILURE,
    "Interrupt": HookType.INTERRUPT,
    "TeammateIdle": HookType.TEAMMATE_IDLE,
    "SessionEnd": HookType.END,
    "Elicitation": HookType.ELICITATION,
    "ElicitationResult": HookType.ELICITATION_RESULT,
}

EVENT_NAME_BY_TYPE = {
    HookType.START: "SessionStart",
    HookType.SETUP: "Setup",
    HookType.INSTRUCTIONS_LOADED: "InstructionsLoaded",
    HookType.CONFIG_CHANGE: "ConfigChange",
    HookType.CWD_CHANGED: "CwdChanged",
    HookType.DIRECTORY_ADDED: "DirectoryAdded",
    HookType.ON_MESSAGE: "UserPromptSubmit",
    HookType.USER_PROMPT_EXPANSION: "UserPromptExpansion",
    HookType.PRE_TOOL: "PreToolUse",
    HookType.PRE_SKILL_SHELL_COMMAND: "PreSkillShellCommand",
    HookType.PERMISSION_REQUEST: "PermissionRequest",
    HookType.PERMISSION_DENIED: "PermissionDenied",
    HookType.POST_TOOL: "PostToolUse",
    HookType.POST_TOOL_USE_FAILURE: "PostToolUseFailure",
    HookType.POST_TOOL_BATCH: "PostToolBatch",
    HookType.NOTIFICATION: "Notification",
    HookType.MESSAGE_DISPLAY: "MessageDisplay",
    HookType.SUBAGENT_START: "SubagentStart",
    HookType.SUBAGENT_STOP: "SubagentStop",
    HookType.TASK_CREATED: "TaskCreated",
    HookType.TASK_COMPLETED: "TaskCompleted",
    HookType.FILE_CHANGED: "FileChanged",
    HookType.WORKTREE_CREATE: "WorktreeCreate",
    HookType.WORKTREE_REMOVE: "WorktreeRemove",
    HookType.PRE_COMPACT: "PreCompact",
    HookType.POST_COMPACT: "PostCompact",
    HookType.PRE_MODEL_SWITCH: "PreModelSwitch",
    HookType.POST_MODEL_SWITCH: "PostModelSwitch",
    HookType.END_MESSAGE: "Stop",
    HookType.STOP_FAILURE: "StopFailure",
    HookType.INTERRUPT: "Interrupt",
    HookType.TEAMMATE_IDLE: "TeammateIdle",
    HookType.END: "SessionEnd",
    HookType.ELICITATION: "Elicitation",
    HookType.ELICITATION_RESULT: "ElicitationResult",
}


_MATCHER_SAFE_CHARS = re.compile(r"^[A-Za-z0-9_\- ,|]*$")


class AnthropicCommandHook(BaseHook):
    """Hook that executes an Anthropic-format command hook with a stdin JSON envelope."""

    def __init__(
        self,
        command: str,
        hook_type: Optional[HookType] = None,
        matcher: Optional[str] = None,
        timeout: Optional[int] = 600,
        plugin_root: Optional[Union[Path, str]] = None,
        event_name: Optional[str] = None,
        **kwargs,
    ):
        if hook_type is None:
            hook_type = ANTHROPIC_EVENT_MAP.get(event_name or "")

        if hook_type is None:
            raise ValueError(
                "AnthropicCommandHook requires hook_type or a known event_name"
                f" (got event_name={event_name!r})"
            )

        self.type = hook_type
        super().__init__(**kwargs)
        self.command = command
        self.matcher = matcher or "*"
        self.timeout = timeout or 600
        self.plugin_root = Path(plugin_root) if plugin_root is not None else None
        self.event_name = event_name or EVENT_NAME_BY_TYPE.get(hook_type, hook_type.value)
        self.is_subagent_stop = event_name == "SubagentStop"

    def matches(self, coder: Any, metadata: Dict[str, Any]) -> bool:
        """Check whether this hook applies to the given coder and event metadata."""
        if self.is_subagent_stop and not getattr(coder, "parent_uuid", ""):
            return False

        if self.matcher in ("*", "", None):
            return True

        if self.type in (HookType.PRE_TOOL, HookType.POST_TOOL):
            value = str(metadata.get("tool_name") or "")
        elif self.type == HookType.START:
            value = str(metadata.get("source") or "")
        else:
            return True

        return self.match_value(self.matcher, value)

    @staticmethod
    def match_value(matcher: Optional[str], value: str) -> bool:
        """Evaluate an Anthropic matcher string against a single value.

        "*" / empty match everything; plain characters mean an exact or
        "|"/","-separated list; any other character is an unanchored regex.
        """
        if not matcher or matcher == "*":
            return True

        if _MATCHER_SAFE_CHARS.match(matcher):
            alternatives = [alt.strip() for alt in re.split(r"[|,]", matcher) if alt.strip()]

            if not alternatives:
                return True

            return any(alt == value for alt in alternatives)

        try:
            return re.search(matcher, value) is not None
        except re.error:
            print(f"Warning: Invalid matcher regex '{matcher}'")
            return False

    async def execute(self, coder: Any, metadata: Dict[str, Any]) -> Any:
        """Execute the Anthropic command hook with a stdin JSON envelope.

        Subjects the command to MXC sandboxing when ``coder.security_config``
        enables an MXC policy, failing closed on MXC configuration errors.
        """
        if not self.matches(coder, metadata):
            return True

        stdin_data = json.dumps(self._build_envelope(coder, metadata))
        formatted_cmd, claude_env = self._prepare_command_and_env(coder)
        request_file = None

        try:
            mxc_config = mxc.parse_mxc_config(getattr(coder, "security_config", None))

            if mxc_config is not None:
                # Pipe stdin inside the sandboxed shell command because the MXC
                # executor does not guarantee forwarding host stdin.
                inner_cmd = f"printf %s {shlex.quote(stdin_data)} | {formatted_cmd}"
                run_cmd_str, request_file = mxc.wrap_command_with_request(
                    coder, inner_cmd, interactive=False, env=claude_env
                )
                stdin_bytes = None
            else:
                run_cmd_str = formatted_cmd
                stdin_bytes = stdin_data.encode("utf-8")

            env = os.environ.copy()
            env.update(claude_env)

            exit_code, stdout_str, stderr_str, timed_out = await self._run_subprocess(
                run_cmd_str, stdin_bytes, coder.root, env
            )

            if timed_out:
                print(f"[AnthropicHook {self.name}] Timeout after {self.timeout}s")
                return 1

            if coder.verbose or exit_code != 0:
                print(f"[AnthropicHook {self.name}] exit code {exit_code}")

                if stderr_str:
                    print(f"Stderr: {stderr_str}")

            if exit_code == 2:
                return self._handle_exit_two(coder, stderr_str)

            if stdout_str:
                return self._handle_stdout(coder, stdout_str)

            return True

        except mxc.MxcError as e:
            self._report_error(coder, f"[AnthropicHook {self.name}] MXC policy error: {e}")
            return False
        except Exception as e:
            print(f"[AnthropicHook {self.name}] Error executing hook: {e}")
            return True
        finally:
            mxc.cleanup_request_file(request_file)

    def _build_envelope(self, coder: Any, metadata: Dict[str, Any]) -> Dict[str, Any]:
        envelope: Dict[str, Any] = {
            "session_id": getattr(coder, "uuid", "default-session"),
            "transcript_path": str(Path(coder.root) / ".cecli" / "transcript.log"),
            "cwd": str(getattr(coder, "root", ".")),
            "permission_mode": "default",
            "hook_event_name": self.event_name,
        }

        for k, v in metadata.items():
            if k not in envelope and v is not None:
                envelope[k] = v

        arg_string = metadata.get("arg_string")

        if arg_string:
            try:
                envelope["tool_input"] = json.loads(arg_string)
            except (json.JSONDecodeError, TypeError):
                envelope["tool_input"] = arg_string

        if self.type == HookType.POST_TOOL and metadata.get("output") is not None:
            envelope["tool_response"] = metadata["output"]

        return envelope

    def _prepare_command_and_env(self, coder: Any) -> tuple[str, Dict[str, str]]:
        project_dir = str(coder.root)
        primary_root = getattr(coder, "primary_root", None) or getattr(coder, "root", ".")
        plugin_root_str = str(self.plugin_root) if self.plugin_root else str(primary_root)
        plugin_data = str(Path(coder.root) / ".cecli" / "data")

        formatted_cmd = (
            self.command.replace("${CLAUDE_PROJECT_DIR}", project_dir)
            .replace("${CLAUDE_PLUGIN_ROOT}", plugin_root_str)
            .replace("${CLAUDE_PLUGIN_DATA}", plugin_data)
        )

        claude_env = {
            "CLAUDE_PROJECT_DIR": project_dir,
            "CLAUDE_PLUGIN_ROOT": plugin_root_str,
            "CLAUDE_PLUGIN_DATA": plugin_data,
        }

        return formatted_cmd, claude_env

    async def _run_subprocess(
        self,
        command: str,
        stdin_bytes: Optional[bytes],
        cwd: Any,
        env: Dict[str, str],
    ) -> tuple[int, str, str, bool]:
        import subprocess

        try:
            process = await asyncio.create_subprocess_shell(
                command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
            )

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(input=stdin_bytes),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:
                    pass

                return 1, "", "", True
        except NotImplementedError:
            try:
                process = await asyncio.to_thread(
                    subprocess.run,
                    command,
                    shell=True,
                    input=stdin_bytes,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired:
                return 1, "", "", True

            stdout_bytes = process.stdout or b""
            stderr_bytes = process.stderr or b""

        stdout_str = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_str = stderr_bytes.decode("utf-8", errors="replace").strip()
        return process.returncode or 0, stdout_str, stderr_str, False

    def _handle_exit_two(self, coder: Any, stderr_str: str) -> bool:
        reason = stderr_str or "Blocked by Anthropic hook"

        if self.type == HookType.PRE_TOOL:
            coder.io.tool_warning(f"Tool call blocked by hook: {reason}")
            return False

        if self.type == HookType.ON_MESSAGE:
            coder.io.tool_warning(f"Prompt blocked by hook: {reason}")
            return False

        if self.type == HookType.END_MESSAGE:
            coder.reflected_message = reason
            return True

        return False

    def _handle_stdout(self, coder: Any, stdout_str: str) -> bool:
        try:
            if stdout_str.startswith("{") or stdout_str.startswith("["):
                data = json.loads(stdout_str)

                if isinstance(data, dict):
                    if data.get("continue") is False:
                        return False

                    decision = data.get("decision")
                    hook_specific = data.get("hookSpecificOutput") or {}
                    perm_decision = hook_specific.get("permissionDecision")

                    if decision == "block" or perm_decision == "deny":
                        reason = (
                            hook_specific.get("permissionDecisionReason")
                            or hook_specific.get("reason")
                            or data.get("reason")
                            or "Blocked by hook output"
                        )

                        if self.type == HookType.PRE_TOOL:
                            coder.io.tool_warning(f"Tool call denied: {reason}")
                            return False

                        if self.type == HookType.ON_MESSAGE:
                            coder.io.tool_warning(f"Prompt blocked by hook: {reason}")
                            return False

                        if self.type == HookType.END_MESSAGE:
                            coder.reflected_message = reason
                            return True

                        if self.type == HookType.POST_TOOL:
                            self._inject_context(coder, reason)
                            return True

                    add_context = data.get("additionalContext") or hook_specific.get(
                        "additionalContext"
                    )

                    if add_context:
                        self._inject_context(coder, add_context)
            elif self.type in (HookType.START, HookType.ON_MESSAGE):
                self._inject_context(coder, stdout_str)
        except Exception as parse_err:
            if coder.verbose:
                print(f"[AnthropicHook {self.name}] Failed to parse stdout JSON: {parse_err}")

        return True

    @staticmethod
    def _inject_context(coder: Any, text: str) -> None:
        from cecli.helpers.conversation import (
            ConversationService,
            MessageTag,
            wrap_context,
        )

        try:
            ConversationService.get_manager(coder).add_message(
                message_dict={
                    "role": "user",
                    "content": wrap_context("hook_context", str(text)),
                },
                tag=MessageTag.CUR,
            )
        except Exception as e:
            print(f"[AnthropicHook] Failed to inject context: {e}")

    @staticmethod
    def _report_error(coder: Any, message: str) -> None:
        io = getattr(coder, "io", None)
        tool_error = getattr(io, "tool_error", None)

        if callable(tool_error):
            tool_error(message)
            return

        tool_warning = getattr(io, "tool_warning", None)

        if callable(tool_warning):
            tool_warning(message)
            return

        print(message)


def is_anthropic_config(config: Any) -> bool:
    """Return True if ``config`` looks like an Anthropic JSON hooks configuration."""
    if not isinstance(config, dict):
        return False

    hooks_section = config.get("hooks", config)

    if not isinstance(hooks_section, dict):
        return False

    for event_name, event_defs in hooks_section.items():
        if event_name in ANTHROPIC_EVENT_MAP:
            return True

        if isinstance(event_defs, list):
            for entry in event_defs:
                if isinstance(entry, dict) and "hooks" in entry:
                    return True

    return False


def parse_anthropic_config(
    config: Dict[str, Any],
    source_dir: Optional[str] = None,
    source_name: Optional[str] = None,
    on_warning: Optional[Callable[[str], None]] = None,
) -> List[AnthropicCommandHook]:
    """Parse an Anthropic JSON hooks config into ``AnthropicCommandHook`` instances.

    Parses the 3-level nesting ``hooks.<Event> -> matcher groups -> handlers``.
    Only ``"command"`` handlers are supported; unsupported handler types,
    missing commands, and unknown events are reported via ``on_warning`` and
    skipped.
    """
    warn = on_warning or (lambda msg: None)
    hooks: List[AnthropicCommandHook] = []
    hooks_section = config.get("hooks", config)

    if not isinstance(hooks_section, dict):
        warn("Anthropic hooks config must be an object")
        return hooks

    for event_name, matcher_groups in hooks_section.items():
        hook_type = ANTHROPIC_EVENT_MAP.get(event_name)

        if hook_type is None:
            warn(f"Unsupported hook event '{event_name}' skipped")
            continue

        if not isinstance(matcher_groups, list):
            continue

        for group_idx, group in enumerate(matcher_groups):
            if not isinstance(group, dict):
                continue

            matcher = group.get("matcher", "*")
            handlers = group.get("hooks", [])

            if not isinstance(handlers, list):
                continue

            for handler_idx, handler in enumerate(handlers):
                if not isinstance(handler, dict):
                    continue

                if handler.get("type") != "command":
                    warn(
                        f"Unsupported handler type '{handler.get('type')}'"
                        f" for event '{event_name}' skipped"
                    )
                    continue

                command = handler.get("command")

                if not command:
                    warn(f"Command handler for event '{event_name}' missing 'command' skipped")
                    continue

                prefix = f"anthropic:{source_name}" if source_name else "anthropic"
                name = handler.get("name") or f"{prefix}:{event_name}:{group_idx}:{handler_idx}"

                try:
                    hook = AnthropicCommandHook(
                        command=command,
                        hook_type=hook_type,
                        matcher=matcher,
                        timeout=handler.get("timeout", 600),
                        plugin_root=source_dir,
                        event_name=event_name,
                        name=name,
                        priority=handler.get("priority", 10),
                        enabled=handler.get("enabled", True),
                    )
                except Exception as e:
                    warn(f"Could not create Anthropic hook '{name}': {e}")
                    continue

                hooks.append(hook)

    return hooks
