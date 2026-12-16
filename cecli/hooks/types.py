from enum import Enum


class HookType(Enum):
    """Enumeration of hook types."""

    START = "start"
    SETUP = "setup"
    INSTRUCTIONS_LOADED = "instructions_loaded"
    CONFIG_CHANGE = "config_change"
    CWD_CHANGED = "cwd_changed"
    DIRECTORY_ADDED = "directory_added"
    ON_MESSAGE = "on_message"
    USER_PROMPT_EXPANSION = "user_prompt_expansion"
    PRE_TOOL = "pre_tool"
    PRE_SKILL_SHELL_COMMAND = "pre_skill_shell_command"
    PERMISSION_REQUEST = "permission_request"
    PERMISSION_DENIED = "permission_denied"
    POST_TOOL = "post_tool"
    POST_TOOL_USE_FAILURE = "post_tool_use_failure"
    POST_TOOL_BATCH = "post_tool_batch"
    NOTIFICATION = "notification"
    MESSAGE_DISPLAY = "message_display"
    SUBAGENT_START = "subagent_start"
    SUBAGENT_STOP = "subagent_stop"
    TASK_CREATED = "task_created"
    TASK_COMPLETED = "task_completed"
    FILE_CHANGED = "file_changed"
    WORKTREE_CREATE = "worktree_create"
    WORKTREE_REMOVE = "worktree_remove"
    PRE_COMPACT = "pre_compact"
    POST_COMPACT = "post_compact"
    PRE_MODEL_SWITCH = "pre_model_switch"
    POST_MODEL_SWITCH = "post_model_switch"
    END_MESSAGE = "end_message"
    STOP_FAILURE = "stop_failure"
    INTERRUPT = "interrupt"
    TEAMMATE_IDLE = "teammate_idle"
    END = "end"
    ELICITATION = "elicitation"
    ELICITATION_RESULT = "elicitation_result"


# Metadata structure templates for each hook type
METADATA_TEMPLATES = {
    HookType.START: {},
    HookType.SETUP: {},
    HookType.INSTRUCTIONS_LOADED: {"instructions": str},
    HookType.CONFIG_CHANGE: {"config": dict},
    HookType.CWD_CHANGED: {"cwd": str},
    HookType.DIRECTORY_ADDED: {"path": str},
    HookType.ON_MESSAGE: {"timestamp": str, "message": str},
    HookType.USER_PROMPT_EXPANSION: {"prompt": str},
    HookType.PRE_TOOL: {
        "tool_name": str,
        "tool_name_normalized": str,
        "tool_args": dict,
        "arg_string": str,
    },
    HookType.PRE_SKILL_SHELL_COMMAND: {"command": str},
    HookType.PERMISSION_REQUEST: {"tool_name": str},
    HookType.PERMISSION_DENIED: {"tool_name": str, "reason": str},
    HookType.POST_TOOL: {
        "tool_name": str,
        "tool_name_normalized": str,
        "tool_args": dict,
        "arg_string": str,
        "output": str,
    },
    HookType.POST_TOOL_USE_FAILURE: {"tool_name": str, "error": str},
    HookType.POST_TOOL_BATCH: {"tools": list},
    HookType.NOTIFICATION: {"message": str},
    HookType.MESSAGE_DISPLAY: {"message": str},
    HookType.SUBAGENT_START: {"name": str},
    HookType.SUBAGENT_STOP: {"name": str},
    HookType.TASK_CREATED: {"task": str},
    HookType.TASK_COMPLETED: {"task": str},
    HookType.FILE_CHANGED: {"path": str},
    HookType.WORKTREE_CREATE: {"path": str},
    HookType.WORKTREE_REMOVE: {"path": str},
    HookType.PRE_COMPACT: {},
    HookType.POST_COMPACT: {},
    HookType.PRE_MODEL_SWITCH: {"model": str},
    HookType.POST_MODEL_SWITCH: {"model": str},
    HookType.END_MESSAGE: {"timestamp": str},
    HookType.STOP_FAILURE: {"reason": str},
    HookType.INTERRUPT: {},
    HookType.TEAMMATE_IDLE: {},
    HookType.END: {},
    # Parse-only events: registered for Anthropic config parity but never
    # fired until cecli's MCP client supports elicitation.
    HookType.ELICITATION: {"message": str},
    HookType.ELICITATION_RESULT: {"result": dict},
}
