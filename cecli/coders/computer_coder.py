"""ComputerCoder - Coder-backed context for the computer-use planner loop."""

from __future__ import annotations

from typing import Any, Optional

from .base_coder import Coder


class ComputerCoder(Coder):
    """Dedicated Coder instance used as the inner planner context."""

    edit_format = "computer"
    prompt_format = "computer"
    context_management_enabled = False

    def __init__(self, *args, **kwargs):
        init_metadata = kwargs.get("init_metadata") or {}
        self.agent_config = dict(init_metadata.get("agent_config") or {})
        kwargs.setdefault("auto_memory", False)
        super().__init__(*args, **kwargs)
        self.edit_allowed = False

    def reset_history(self) -> None:
        """Clear computer-use turns while keeping the system prompt."""

        from cecli.helpers.conversation.service import ConversationService
        from cecli.helpers.conversation.tags import MessageTag

        manager = ConversationService.get_manager(self)
        manager.clear_tag(MessageTag.CUR)
        manager.clear_tag(MessageTag.DONE)
        manager.clear_tag(MessageTag.REMINDER)
        manager.clear_cache()

    def close_resources(self) -> None:
        """Destroy conversation resources associated with this coder."""

        from cecli.helpers.conversation.service import ConversationService

        ConversationService.destroy_instances(self.uuid)

    def get_active_model(self) -> Any:
        return self.main_model

    def get_tool_list(self) -> list[dict[str, Any]]:
        """ComputerCoder streams raw JSON actions interleaved with thoughts (no tools)."""

        return []


