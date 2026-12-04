"""Anthropic JSON hooks format support for cecli."""

import asyncio
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional

from cecli.hooks.base import BaseHook
from cecli.hooks.types import HookType


# Mapping of Anthropic hook event names to cecli HookTypes. SubagentStop maps
# to END (fires on sub-agent coders); events without a cecli equivalent
# (PreCompact, Notification, ...) are skipped with a warning at load time.
ANTHROPIC_EVENT_MAP = {
    "SessionStart": HookType.START,
    "UserPromptSubmit": HookType.ON_MESSAGE,
    "PreToolUse": HookType.PRE_TOOL,
    "PostToolUse": HookType.POST_TOOL,
    "Stop": HookType.END_MESSAGE,
    "SessionEnd": HookType.END,
    "SubagentStop": HookType.END,
}

# Reverse lookup used when a hook is created without an explicit event name.
EVENT_NAME_BY_TYPE = {
    HookType.START: "SessionStart",
    HookType.ON_MESSAGE: "UserPromptSubmit",
    HookType.PRE_TOOL: "PreToolUse",
    HookType.POST_TOOL: "PostToolUse",
    HookType.END_MESSAGE: "Stop",
    HookType.END: "SessionEnd",
}


class AnthropicCommandHook(BaseHook):
    """Hook that executes an Anthropic-format command hook with stdin JSON envelope."""

    def __init__(
        self,
        command: str,
        hook_type: HookType,
        matcher: Optional[str] = None,
        timeout: Optional[int] = 600,
        plugin_root: Optional[Path] = None,
        event_name: Optional[str] = None,
        **kwargs,
    ):
        # BaseHook.__init__ validates that self.type is set, so assign it first
        # (same ordering as CommandHook).
        self.type = hook_type
        super().__init__(**kwargs)
        self.command = command
        self.matcher = matcher or "*"
        self.timeout = timeout or 600
        self.plugin_root = plugin_root
        self.event_name = event_name or EVENT_NAME_BY_TYPE.get(hook_type, hook_type.value)

    def matches(self, metadata: Dict[str, Any]) -> bool:
        """Check if this hook's matcher matches the current operation metadata."""
        if self.matcher in ("*", "", None):
            return True

        target = ""
        if "tool_name" in metadata:
            target = str(metadata["tool_name"])
        elif "source" in metadata:
            target = str(metadata["source"])
        elif "message" in metadata:
            target = str(metadata["message"])
        else:
            target = str(metadata)

        if re.match(r"^[A-Za-z0-9_\- ,|]+$", self.matcher):
            parts = [p.strip() for p in re.split(r"[,|]", self.matcher)]
            return target in parts

        try:
            return bool(re.search(self.matcher, target))
        except Exception:
            return False

    async def execute(self, coder: Any, metadata: Dict[str, Any]) -> Any:
        """Execute the Anthropic command hook with stdin JSON envelope."""
        if not self.matches(metadata):
            return True

        envelope = {
            "session_id": getattr(coder, "uuid", "default-session"),
            "transcript_path": str(Path(coder.root) / ".cecli" / "transcript.log"),
            "cwd": str(getattr(coder, "root", ".")),
            "permission_mode": "default",
            "hook_event_name": self.event_name,
        }
        for k, v in metadata.items():
            if k not in envelope and v is not None:
                envelope[k] = v

        # Anthropic expects tool_input as an object; cecli metadata carries the
        # raw argument string, so parse it when possible.
        arg_string = metadata.get("arg_string")
        if arg_string:
            try:
                envelope["tool_input"] = json.loads(arg_string)
            except (json.JSONDecodeError, TypeError):
                envelope["tool_input"] = arg_string
        if self.type == HookType.POST_TOOL and metadata.get("output") is not None:
            envelope["tool_response"] = metadata["output"]

        stdin_data = json.dumps(envelope)

        primary_root = getattr(coder, "primary_root", None) or getattr(coder, "root", ".")
        plugin_root_str = str(self.plugin_root) if self.plugin_root else primary_root

        formatted_cmd = self.command
        formatted_cmd = formatted_cmd.replace("${CLAUDE_PROJECT_DIR}", str(coder.root))
        formatted_cmd = formatted_cmd.replace("${CLAUDE_PLUGIN_ROOT}", plugin_root_str)
        formatted_cmd = formatted_cmd.replace("${CLAUDE_PLUGIN_DATA}", str(Path(coder.root) / ".cecli" / "data"))

        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = str(coder.root)
        env["CLAUDE_PLUGIN_ROOT"] = plugin_root_str
        env["CLAUDE_PLUGIN_DATA"] = str(Path(coder.root) / ".cecli" / "data")

        try:
            process = await asyncio.create_subprocess_shell(
                formatted_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=coder.root,
                env=env,
            )

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(input=stdin_data.encode("utf-8")),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:
                    pass
                print(f"[AnthropicHook {self.name}] Timeout after {self.timeout}s")
                return 1

            exit_code = process.returncode
            stdout_str = stdout_bytes.decode("utf-8", errors="replace").strip()
            stderr_str = stderr_bytes.decode("utf-8", errors="replace").strip()

            if coder.verbose or exit_code != 0:
                print(f"[AnthropicHook {self.name}] exit code {exit_code}")
                if stderr_str:
                    print(f"Stderr: {stderr_str}")

            if exit_code == 2:
                reason = stderr_str or "Blocked by Anthropic hook"
                if self.type == HookType.PRE_TOOL:
                    coder.io.tool_warning(f"Tool call blocked by hook: {reason}")
                    return False
                elif self.type == HookType.ON_MESSAGE:
                    coder.io.tool_warning(f"Prompt blocked by hook: {reason}")
                    return False
                elif self.type == HookType.END_MESSAGE:
                    coder.reflected_message = reason
                    return True
                return False

            if stdout_str:
                try:
                    if stdout_str.startswith("{") or stdout_str.startswith("["):
                        data = json.loads(stdout_str)
                        if isinstance(data, dict):
                            if data.get("continue") is False:
                                return False
                            decision = data.get("decision")
                            hook_specific = data.get("hookSpecificOutput", {})
                            perm_decision = hook_specific.get("permissionDecision")

                            if decision == "block" or perm_decision == "deny":
                                reason = data.get("reason") or hook_specific.get("reason") or "Blocked by hook output"
                                if self.type == HookType.PRE_TOOL:
                                    coder.io.tool_warning(f"Tool call denied: {reason}")
                                    return False

                            add_context = data.get("additionalContext") or hook_specific.get("additionalContext")
                            if add_context and hasattr(coder, "commands"):
                                from cecli.helpers.conversation import ConversationService, MessageTag, wrap_context
                                ConversationService.get_manager(coder).add_message(
                                    message_dict={"role": "user", "content": wrap_context("hook_context", str(add_context))},
                                    tag=MessageTag.CUR,
                                )
                    else:
                        if self.type in (HookType.START, HookType.ON_MESSAGE) and stdout_str:
                            from cecli.helpers.conversation import ConversationService, MessageTag, wrap_context
                            ConversationService.get_manager(coder).add_message(
                                message_dict={"role": "user", "content": wrap_context("hook_context", stdout_str)},
                                tag=MessageTag.CUR,
                            )
                except Exception as parse_err:
                    if coder.verbose:
                        print(f"[AnthropicHook {self.name}] Failed to parse stdout JSON: {parse_err}")

            return True

        except Exception as e:
            print(f"[AnthropicHook {self.name}] Error executing hook: {e}")
            return True