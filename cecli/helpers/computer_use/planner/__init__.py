"""Shared helpers for computer-use goal-loop planning.

Parsing helpers live in :mod:`cecli.helpers.computer_use.planner.parsing` and
prompt/content helpers live in :mod:`cecli.helpers.computer_use.planner.content`;
this module preserves the historical import surface.
"""

from __future__ import annotations

from cecli.helpers.computer_use.planner.content import (  # noqa: F401
    _PLANNER_PROMPT_NAME,
    PromptRegistry,
    _annotate_cursor_png,
    _compact_history_prompt,
    _encode_planner_frame,
    _extract_finish_reason,
    _planner_system_prompt,
    _retry_nudge_message,
    annotate_cursor_png,
    build_step_content,
    compact_history_prompt,
    encode_planner_frame,
    extract_finish_reason,
    fallback_summary,
    load_planner_prompts,
    planner_system_prompt,
    retry_nudge_message,
    text_only_content,
    text_only_message,
)
from cecli.helpers.computer_use.planner.critic import (  # noqa: F401
    CRITIC_STATUSES,
    CRITIC_SYSTEM_PROMPT,
    CriticFeedback,
    build_critic_messages,
    parse_critic_response,
    should_run_critic,
)
from cecli.helpers.computer_use.planner.parsing import (  # noqa: F401
    _ACTION_ALIASES,
    _compact_json,
    _extract_json_object,
    _extract_tool_call_action,
    _normalize_action_object,
    _normalize_single_action,
    compact_json,
    extract_json_object,
    extract_tool_call_action,
    normalize_action_object,
    normalize_single_action,
    parse_planner_action,
    parse_planner_response,
)
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync as _run_sync  # noqa
