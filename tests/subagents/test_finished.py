"""
Tests for cecli/tools/finished.py — Finished tool sub-agent integration.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestFinishedTool:
    """Tests for the Yield tool sub-agent behavior."""

    @pytest.mark.asyncio
    async def test_sets_agent_finished_on_coder(self):
        """Sets coder.agent_finished = True."""
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "test-uuid"
        mock_coder.parent_uuid = ""
        mock_coder.files_edited_by_tools = set()

        _ = await Tool.execute(mock_coder)

        assert mock_coder.agent_finished is True

    @pytest.mark.asyncio
    async def test_sub_agent_with_summary_updates_info(self):
        """Sub-agent with summary updates SubAgentInfo.summary and status."""
        from cecli.helpers.agents.service import AgentService, SubAgentStatus
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "sub-uuid"
        mock_coder.parent_uuid = "parent-uuid"
        mock_coder.files_edited_by_tools = set()
        mock_coder.turn_count = 0

        mock_info = MagicMock()
        mock_info.coder.uuid = "sub-uuid"
        mock_info.summary = None
        mock_info.status = SubAgentStatus.RUNNING

        mock_service = MagicMock()
        mock_service.sub_agents.values.return_value = [mock_info]

        with (
            patch.object(
                AgentService, "_instances", {"parent-uuid": mock_service, "sub-uuid": mock_service}
            ),
            patch.object(AgentService, "_primary_agent_uuid", None),
        ):
            _ = await Tool.execute(mock_coder, summary="done")

        assert mock_info.summary == "done"
        assert mock_info.status == SubAgentStatus.FINISHED

    @pytest.mark.asyncio
    async def test_sub_agent_without_summary(self):
        """Sub-agent without summary kwarg doesn't crash."""
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "sub-uuid"
        mock_coder.parent_uuid = "parent-uuid"
        mock_coder.files_edited_by_tools = set()

        result = await Tool.execute(mock_coder)
        assert result.to_dict()["result"][0]["content"] == "Yielded."

    @pytest.mark.asyncio
    async def test_non_sub_agent_skips_lookup(self):
        """Coder without parent_uuid skips sub-agent lookup."""
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "test-uuid"
        mock_coder.parent_uuid = ""
        mock_coder.files_edited_by_tools = set()

        result = await Tool.execute(mock_coder)
        assert result.to_dict()["result"][0]["content"] == "Yielded."

    @pytest.mark.asyncio
    async def test_unknown_parent_uuid_caught_gracefully(self):
        """Sub-agent with parent not in _instances is caught silently."""
        from cecli.helpers.agents.service import AgentService
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "sub-uuid"
        mock_coder.parent_uuid = "nonexistent-parent"
        mock_coder.files_edited_by_tools = set()
        mock_coder.turn_count = 0

        with (
            patch.object(AgentService, "_instances", {}),
            patch.object(AgentService, "_primary_agent_uuid", None),
        ):
            result = await Tool.execute(mock_coder, summary="done")
            assert "Summary: done" in str(result)

    async def test_returns_summary_in_response(self):
        """When summary provided, response includes it."""
        from cecli.tools._yield import Tool

        mock_coder = MagicMock()
        mock_coder.uuid = "test-uuid"
        mock_coder.parent_uuid = ""
        mock_coder.files_edited_by_tools = set()
        mock_coder.turn_count = 0

        result = await Tool.execute(mock_coder, summary="completed successfully")
        assert "Summary: completed successfully" in str(result)

    async def test_memorizer_is_registered_as_background_work(self):
        """Yield summaries must use the tracked background-task helper."""
        from cecli.helpers import coroutines
        from cecli.helpers.agents.service import AgentService
        from cecli.tools._yield import Tool

        mock_coder = MagicMock(
            uuid="test-uuid",
            parent_uuid="",
            files_edited_by_tools=set(),
            auto_memory=True,
            turn_count=5,
        )
        service = MagicMock()
        service.get_children.return_value = []
        service.get_parent.return_value = None
        service.reap_all_finished_agents = AsyncMock()
        service.get_agent_name.return_value = "primary"
        started = asyncio.Event()

        async def blocked_memorizer(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        try:
            with (
                patch.object(AgentService, "get_instance", return_value=service),
                patch("cecli.helpers.memory.utils.invoke_memorizer", blocked_memorizer),
            ):
                await Tool.execute(mock_coder, summary="remember this")
                await asyncio.wait_for(started.wait(), timeout=1)

            assert any(not task.done() for task in coroutines.background_tasks)
        finally:
            await coroutines.cancel_and_abandon(list(coroutines.background_tasks))

    @pytest.mark.asyncio
    async def test_coder_is_none_returns_error(self):
        """When coder is None, returns error string."""
        from cecli.tools._yield import Tool

        result = await Tool.execute(None)
        errors = result.to_dict()["errors"]
        assert errors

    @pytest.mark.asyncio
    async def test_wait_is_noop_without_active_work(self):
        """Passing wait with nothing active waits for a race, then yields if still inactive."""
        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.background_commands import BackgroundCommandManager
        from cecli.tools._yield import Tool

        mock_coder = MagicMock(
            uuid="test-uuid",
            parent_uuid="",
            files_edited_by_tools=set(),
            auto_memory=False,
            turn_count=0,
            interrupt_event=None,
            agent_finished=False,
        )
        service = MagicMock()
        service.get_children.return_value = []
        waited = []

        async def fake_wait(coder, wait_seconds):
            waited.append(wait_seconds)
            return None, float(wait_seconds)

        with (
            patch.object(BackgroundCommandManager, "list_background_commands", return_value={}),
            patch.object(AgentService, "get_instance", return_value=service),
            patch.object(Tool, "_await_interruptible_wait", side_effect=fake_wait),
        ):
            result = await Tool.execute(mock_coder, wait=30, summary="done")

        assert waited == [30]
        assert mock_coder.agent_finished is True
        assert "Yielded. Summary: done" in str(result)

    @pytest.mark.asyncio
    async def test_wait_reenters_loop_when_work_appears_during_wait(self):
        """When active work appears during the wait, yield stays loop re-entrant."""
        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.background_commands import BackgroundCommandManager
        from cecli.tools._yield import Tool

        mock_coder = MagicMock(
            uuid="test-uuid",
            parent_uuid="",
            files_edited_by_tools=set(),
            auto_memory=False,
            turn_count=0,
            interrupt_event=None,
            agent_finished=False,
        )
        service = MagicMock()
        service.get_children.return_value = []
        waited = []

        async def fake_wait(coder, wait_seconds):
            waited.append(wait_seconds)
            return None, float(wait_seconds)

        with (
            patch.object(
                BackgroundCommandManager,
                "list_background_commands",
                side_effect=[{}, {"bg_1": {"running": True}}],
            ),
            patch.object(AgentService, "get_instance", return_value=service),
            patch.object(Tool, "_await_interruptible_wait", side_effect=fake_wait),
        ):
            result = await Tool.execute(mock_coder, wait=3)

        assert waited == [15]
        assert mock_coder.agent_finished is False
        assert "Waited for 15 seconds." in str(result)

    @pytest.mark.asyncio
    async def test_wait_still_waits_with_active_background_command(self):
        """Passing wait with a running background command uses interruptible wait and stays re-entrant."""
        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.background_commands import BackgroundCommandManager
        from cecli.tools._yield import Tool

        mock_coder = MagicMock(
            uuid="test-uuid",
            parent_uuid="",
            files_edited_by_tools=set(),
            auto_memory=False,
            turn_count=0,
            interrupt_event=None,
            agent_finished=False,
        )
        service = MagicMock()
        service.get_children.return_value = []
        waited = []

        async def fake_wait(coder, wait_seconds):
            waited.append(wait_seconds)
            return None, float(wait_seconds)

        with (
            patch.object(
                BackgroundCommandManager,
                "list_background_commands",
                return_value={"bg_1": {"running": True}},
            ),
            patch.object(AgentService, "get_instance", return_value=service),
            patch.object(Tool, "_await_interruptible_wait", side_effect=fake_wait),
        ):
            result = await Tool.execute(mock_coder, wait=3)

        assert waited == [15]
        assert mock_coder.agent_finished is False
        assert "Waited for 15 seconds." in str(result)

    @pytest.mark.asyncio
    async def test_wait_still_waits_with_active_sub_agent(self):
        """Passing wait with a running sub-agent uses interruptible wait and stays re-entrant."""
        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.background_commands import BackgroundCommandManager
        from cecli.tools._yield import Tool

        mock_coder = MagicMock(
            uuid="test-uuid",
            parent_uuid="",
            files_edited_by_tools=set(),
            auto_memory=False,
            turn_count=0,
            interrupt_event=None,
            agent_finished=False,
        )
        child = MagicMock(independent=False, detached=False)
        child.generate_task.done.return_value = False
        service = MagicMock()
        service.get_children.return_value = [child]
        waited = []

        async def fake_wait(coder, wait_seconds):
            waited.append(wait_seconds)
            return None, float(wait_seconds)

        with (
            patch.object(BackgroundCommandManager, "list_background_commands", return_value={}),
            patch.object(AgentService, "get_instance", return_value=service),
            patch.object(Tool, "_await_interruptible_wait", side_effect=fake_wait),
        ):
            result = await Tool.execute(mock_coder, wait=3)

        assert waited == [15]
        assert mock_coder.agent_finished is False
        assert "Waited for 15 seconds." in str(result)
