"""Integration of hooks into the cecli agent loop."""

import json
import time
from collections.abc import Mapping
from typing import Any, Dict, Optional, Tuple, Union

from .types import HookType


class HookIntegrationBase:
    """Class to integrate hooks into the cecli agent loop.

    Routes hook calls to the per-coder HookManager via HookService.
    """

    async def call_start_hooks(self, coder: Any) -> bool:
        """Call start hooks when agent session begins.

        Args:
            coder: The coder instance.

        Returns:
            True if all hooks succeeded, False otherwise.
        """
        from .service import HookService

        manager = HookService.get_manager(coder)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "coder_type": coder.__class__.__name__,
            # Anthropic SessionStart source; cecli start hooks always fire
            # at session startup.
            "source": "startup",
        }
        return await manager.call_hooks(HookType.START.value, coder, metadata)

    async def call_end_hooks(self, coder: Any) -> bool:
        """Call end hooks when agent session ends.

        Args:
            coder: The coder instance.

        Returns:
            True if all hooks succeeded, False otherwise.
        """
        from .service import HookService

        manager = HookService.get_manager(coder)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "coder_type": coder.__class__.__name__,
        }
        return await manager.call_hooks(HookType.END.value, coder, metadata)

    async def call_on_message_hooks(self, coder: Any, message: str) -> bool:
        """Call on_message hooks when a new message is received.

        Args:
            coder: The coder instance.
            message: The user message content.

        Returns:
            True if all hooks succeeded, False otherwise.
        """
        from .service import HookService

        manager = HookService.get_manager(coder)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "message": message,
            "message_length": len(message),
        }
        return await manager.call_hooks(HookType.ON_MESSAGE.value, coder, metadata)

    async def call_end_message_hooks(self, coder: Any, message: str) -> bool:
        """Call end_message hooks when message processing completes.

        Args:
            coder: The coder instance.
            message: The user message content.

        Returns:
            True if all hooks succeeded, False otherwise.
        """
        from .service import HookService

        manager = HookService.get_manager(coder)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "message": message,
            "message_length": len(message),
        }
        return await manager.call_hooks(HookType.END_MESSAGE.value, coder, metadata)

    async def call_pre_tool_hooks(
        self,
        coder: Any,
        tool_name: str,
        tool_args: Optional[Union[str, Mapping[str, Any]]] = None,
    ) -> bool:
        """Call pre_tool hooks before tool execution.

        Args:
            coder: The coder instance.
            tool_name: The name of the tool to be executed.
            tool_args: Tool arguments as a JSON string, mapping, or None.

        Returns:
            True if all hooks succeeded (tool execution should proceed), False otherwise.
        """
        from cecli.helpers.responses import unprefix_tool_name

        from .service import HookService

        manager = HookService.get_manager(coder)
        args_dict, arg_string = coerce_tool_args(tool_args)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool_name": tool_name,
            "tool_name_normalized": unprefix_tool_name(str(tool_name))[1].lower(),
            "tool_args": args_dict,
            "arg_string": arg_string,
        }
        return await manager.call_hooks(HookType.PRE_TOOL.value, coder, metadata)

    async def call_post_tool_hooks(
        self,
        coder: Any,
        tool_name: str,
        tool_args: Optional[Union[str, Mapping[str, Any]]],
        output: str,
    ) -> bool:
        """Call post_tool hooks after tool execution completes.

        Args:
            coder: The coder instance.
            tool_name: The name of the tool that was executed.
            tool_args: Tool arguments as a JSON string, mapping, or None.
            output: The output from the tool execution.

        Returns:
            True if all hooks succeeded, False otherwise.
        """
        from cecli.helpers.responses import unprefix_tool_name

        from .service import HookService

        manager = HookService.get_manager(coder)
        args_dict, arg_string = coerce_tool_args(tool_args)
        metadata = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool_name": tool_name,
            "tool_name_normalized": unprefix_tool_name(str(tool_name))[1].lower(),
            "tool_args": args_dict,
            "arg_string": arg_string,
            "output": output,
        }
        return await manager.call_hooks(HookType.POST_TOOL.value, coder, metadata)


    async def call_setup_hooks(self, coder: Any) -> bool:
        """Call setup hooks when agent is initialized with --init-only."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        return await manager.call_hooks(HookType.SETUP.value, coder, metadata)

    async def call_instructions_loaded_hooks(self, coder: Any, instructions: str) -> bool:
        """Call instructions_loaded hooks when CLAUDE.md / AGENTS.md files are loaded."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "instructions": instructions}
        return await manager.call_hooks(HookType.INSTRUCTIONS_LOADED.value, coder, metadata)

    async def call_config_change_hooks(self, coder: Any, config: Dict[str, Any]) -> bool:
        """Call config_change hooks when configuration changes."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "config": config}
        return await manager.call_hooks(HookType.CONFIG_CHANGE.value, coder, metadata)

    async def call_cwd_changed_hooks(self, coder: Any, cwd: str) -> bool:
        """Call cwd_changed hooks when working directory changes."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "cwd": cwd}
        return await manager.call_hooks(HookType.CWD_CHANGED.value, coder, metadata)

    async def call_directory_added_hooks(self, coder: Any, path: str) -> bool:
        """Call directory_added hooks when a directory is added via /add-dir."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "path": path}
        return await manager.call_hooks(HookType.DIRECTORY_ADDED.value, coder, metadata)

    async def call_user_prompt_expansion_hooks(self, coder: Any, prompt: str) -> bool:
        """Call user_prompt_expansion hooks before prompt expansion."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "prompt": prompt}
        return await manager.call_hooks(HookType.USER_PROMPT_EXPANSION.value, coder, metadata)

    async def call_pre_skill_shell_command_hooks(self, coder: Any, command: str) -> bool:
        """Call pre_skill_shell_command hooks before skill shell command execution."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "command": command}
        return await manager.call_hooks(HookType.PRE_SKILL_SHELL_COMMAND.value, coder, metadata)

    async def call_permission_request_hooks(self, coder: Any, tool_name: str) -> bool:
        """Call permission_request hooks when a tool requires permission."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "tool_name": tool_name}
        return await manager.call_hooks(HookType.PERMISSION_REQUEST.value, coder, metadata)

    async def call_permission_denied_hooks(self, coder: Any, tool_name: str, reason: str) -> bool:
        """Call permission_denied hooks when permission is auto-denied."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "tool_name": tool_name, "reason": reason}
        return await manager.call_hooks(HookType.PERMISSION_DENIED.value, coder, metadata)

    async def call_post_tool_use_failure_hooks(self, coder: Any, tool_name: str, error: str) -> bool:
        """Call post_tool_use_failure hooks when a tool execution fails."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "tool_name": tool_name, "error": error}
        return await manager.call_hooks(HookType.POST_TOOL_USE_FAILURE.value, coder, metadata)

    async def call_post_tool_batch_hooks(self, coder: Any, tools: list) -> bool:
        """Call post_tool_batch hooks after parallel tool batch completes."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "tools": tools}
        return await manager.call_hooks(HookType.POST_TOOL_BATCH.value, coder, metadata)

    async def call_notification_hooks(self, coder: Any, message: str) -> bool:
        """Call notification hooks for system notifications."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "message": message}
        return await manager.call_hooks(HookType.NOTIFICATION.value, coder, metadata)

    async def call_message_display_hooks(self, coder: Any, message: str) -> bool:
        """Call message_display hooks during message streaming."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "message": message}
        return await manager.call_hooks(HookType.MESSAGE_DISPLAY.value, coder, metadata)

    async def call_subagent_start_hooks(self, coder: Any, name: str) -> bool:
        """Call subagent_start hooks when a sub-agent spawns."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "name": name}
        return await manager.call_hooks(HookType.SUBAGENT_START.value, coder, metadata)

    async def call_subagent_stop_hooks(self, coder: Any, name: str) -> bool:
        """Call subagent_stop hooks when a sub-agent finishes."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "name": name}
        return await manager.call_hooks(HookType.SUBAGENT_STOP.value, coder, metadata)

    async def call_task_created_hooks(self, coder: Any, task: str) -> bool:
        """Call task_created hooks when a task is created."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "task": task}
        return await manager.call_hooks(HookType.TASK_CREATED.value, coder, metadata)

    async def call_task_completed_hooks(self, coder: Any, task: str) -> bool:
        """Call task_completed hooks when a task is completed."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "task": task}
        return await manager.call_hooks(HookType.TASK_COMPLETED.value, coder, metadata)

    async def call_file_changed_hooks(self, coder: Any, path: str) -> bool:
        """Call file_changed hooks when a watched file changes."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "path": path}
        return await manager.call_hooks(HookType.FILE_CHANGED.value, coder, metadata)

    async def call_worktree_create_hooks(self, coder: Any, path: str) -> bool:
        """Call worktree_create hooks when a worktree is created."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "path": path}
        return await manager.call_hooks(HookType.WORKTREE_CREATE.value, coder, metadata)

    async def call_worktree_remove_hooks(self, coder: Any, path: str) -> bool:
        """Call worktree_remove hooks when a worktree is removed."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "path": path}
        return await manager.call_hooks(HookType.WORKTREE_REMOVE.value, coder, metadata)

    async def call_pre_compact_hooks(self, coder: Any) -> bool:
        """Call pre_compact hooks before context compaction."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        return await manager.call_hooks(HookType.PRE_COMPACT.value, coder, metadata)

    async def call_post_compact_hooks(self, coder: Any) -> bool:
        """Call post_compact hooks after context compaction."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        return await manager.call_hooks(HookType.POST_COMPACT.value, coder, metadata)

    async def call_pre_model_switch_hooks(self, coder: Any, model: str) -> bool:
        """Call pre_model_switch hooks before model switch."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "model": model}
        return await manager.call_hooks(HookType.PRE_MODEL_SWITCH.value, coder, metadata)

    async def call_post_model_switch_hooks(self, coder: Any, model: str) -> bool:
        """Call post_model_switch hooks after model switch."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "model": model}
        return await manager.call_hooks(HookType.POST_MODEL_SWITCH.value, coder, metadata)

    async def call_stop_failure_hooks(self, coder: Any, reason: str) -> bool:
        """Call stop_failure hooks on API errors during turn end."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "reason": reason}
        return await manager.call_hooks(HookType.STOP_FAILURE.value, coder, metadata)

    async def call_interrupt_hooks(self, coder: Any) -> bool:
        """Call interrupt hooks on user interrupt (Ctrl+C)."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        return await manager.call_hooks(HookType.INTERRUPT.value, coder, metadata)

    async def call_teammate_idle_hooks(self, coder: Any) -> bool:
        """Call teammate_idle hooks when a teammate is idle."""
        from .service import HookService
        manager = HookService.get_manager(coder)
        metadata = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
        return await manager.call_hooks(HookType.TEAMMATE_IDLE.value, coder, metadata)


def coerce_tool_args(
    tool_args: Optional[Union[str, Mapping[str, Any]]],
) -> Tuple[Dict[str, Any], str]:
    """Normalize raw tool arguments into a ``(tool_args_dict, arg_string)`` pair.

    Accepts a JSON string, a mapping, or ``None``. Malformed JSON strings fall
    back to ``({}, raw_string)`` so hooks never raise on invalid model payloads.
    """
    if tool_args is None:
        return {}, "{}"

    if isinstance(tool_args, Mapping):
        args_dict = dict(tool_args)
        return args_dict, json.dumps(args_dict)

    if isinstance(tool_args, str):
        stripped = tool_args.strip()

        if not stripped:
            return {}, "{}"

        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}, stripped

        if isinstance(parsed, dict):
            return parsed, json.dumps(parsed)

        return {}, stripped

    return {}, str(tool_args)


HookIntegration = HookIntegrationBase()
