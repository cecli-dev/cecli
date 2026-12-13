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
