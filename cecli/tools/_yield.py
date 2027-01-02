import asyncio
import logging
import time

from cecli.helpers import coroutines
from cecli.helpers.threading import ThreadSafeEvent
from cecli.tools.utils.base_tool import BaseTool
from cecli.tools.utils.helpers import ToolError
from cecli.tools.utils.output import color_markers, tool_footer, tool_header
from cecli.tools.utils.responses import ToolResponse
from cecli.tools.validations import ToolValidations

logger = logging.getLogger(__name__)


class Tool(BaseTool):
    NORM_NAME = "yield"
    TRACK_INVOCATIONS = False
    SCHEMA = {
        "type": "function",
        "function": {
            "name": "Yield",
            "description": (
                "Yield control to sub-agents (await results) or back to the user when done."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": (
                            "Detailed account, returned to parent when called by a sub-agent."
                        ),
                    },
                    "wait": {
                        "type": "integer",
                        "default": 60,
                        "description": "(Optional) Sleep seconds (15-300) before continuing.",
                    },
                },
            },
        },
    }

    @classmethod
    async def execute(cls, coder, **kwargs):
        """
        Mark that the current generation task needs no further effort.

        This gives the LLM explicit control over when it can stop looping
        """
        from cecli.helpers.agents.service import AgentService, SubAgentStatus

        cls.clear_invocation_cache()

        response = ToolResponse(cls.NORM_NAME)

        if coder:
            wait = kwargs.get("wait")
            if wait is not None and wait != "":
                had_active_work = cls._has_active_work(coder)
                wait_seconds = cls._clamp_wait_seconds(wait)
                wake_reason, elapsed = await cls._await_interruptible_wait(coder, wait_seconds)

                if wake_reason == "interrupt":
                    response.append_result(f"Wait interrupted after {elapsed:.1f} seconds.")
                    return response

                if wake_reason == "message":
                    response.append_result(
                        f"Wait interrupted by incoming user message after {elapsed:.1f} seconds."
                    )
                    return response

                if wake_reason == "computer_done":
                    response.append_result(f"Computer goal finished after {elapsed:.1f} seconds.")
                    return response

                # Re-check after waiting so a race where work starts mid-wait stays re-entrant.
                if had_active_work or cls._has_active_work(coder):
                    response.append_result(f"Waited for {wait_seconds} seconds.")
                    return response

            waited_for_sub_agents = False
            # Check for active child sub-agents and await their tasks before finishing

            try:
                agent_service = AgentService.get_instance(coder)
                children = agent_service.get_children(coder)
                active_tasks = [
                    info.generate_task
                    for info in children
                    if not info.independent
                    and not info.detached
                    and info.generate_task is not None
                    and not info.generate_task.done()
                ]

                if active_tasks:
                    coder.io.tool_warning(
                        f"Waiting for {len(active_tasks)} sub-agent(s) to complete before yielding..."
                    )
                    waited_for_sub_agents = True

                    # Single asyncio.wait that includes both the sub-agent tasks and
                    # the interrupt event, avoiding nested asyncio.wait() calls.
                    interrupt_event = coder.interrupt_event
                    if interrupt_event is None:
                        interrupt_event = ThreadSafeEvent()

                    interrupt_task = asyncio.create_task(interrupt_event.wait())
                    pending = set(active_tasks) | {interrupt_task}

                    while any(t in pending for t in active_tasks):
                        done, still_pending = await asyncio.wait(
                            pending, timeout=5.0, return_when=asyncio.FIRST_COMPLETED
                        )
                        pending = still_pending

                        if interrupt_task in done:
                            # Interrupted — cancel remaining sub-agent tasks
                            for t in pending:
                                t.cancel()
                                try:
                                    await t
                                except (asyncio.CancelledError, Exception):
                                    pass
                            response.append_result(
                                "Yield interrupted while waiting for sub-agents. "
                                "Sub-agent outputs above may be incomplete."
                            )
                            return response

                        # Retrieve exceptions from completed sub-agent tasks so they
                        # are not silently lost.
                        for t in done:
                            # A cancelled sub-agent has no exception, and asking raises
                            if t is not interrupt_task and not t.cancelled():
                                exc = t.exception()
                                if exc:
                                    logger.warning("Sub-agent task raised an exception: %s", exc)

                    # Cancel the interrupt task since we are done waiting
                    if not interrupt_task.done():
                        interrupt_task.cancel()
                        try:
                            await interrupt_task
                        except asyncio.CancelledError:
                            pass

                    # Wait for non-independent child agents to reach a terminal status
                    children = agent_service.get_children(coder)
                    non_independent_children = [
                        info for info in children if not info.independent and not info.detached
                    ]

                    if non_independent_children:
                        interrupt_event = coder.interrupt_event
                        if interrupt_event is None:
                            interrupt_event = ThreadSafeEvent()

                        interrupt_task = asyncio.create_task(interrupt_event.wait())

                        while True:
                            refreshed_children = agent_service.get_children(coder)
                            non_dependent_active = [
                                info
                                for info in refreshed_children
                                if not info.independent
                                and not info.detached
                                and info.status
                                not in (
                                    SubAgentStatus.FINISHED,
                                    SubAgentStatus.ERROR,
                                )
                            ]

                            if not non_dependent_active:
                                break

                            done, _ = await asyncio.wait(
                                [interrupt_task],
                                timeout=2,
                                return_when=asyncio.FIRST_COMPLETED,
                            )

                            if interrupt_task in done:
                                # Interrupted — stop waiting
                                if not interrupt_task.done():
                                    interrupt_task.cancel()
                                break

                        if not interrupt_task.done():
                            interrupt_task.cancel()
                            try:
                                await interrupt_task
                            except asyncio.CancelledError:
                                pass

                    # Don't mark as finished — the coder should review sub-agent
                    # outputs and decide how to proceed
                    response.append_result(
                        "Sub-agents have finished. Please examine their output above "
                        "in order to decide how you will proceed."
                    )
                    return response
            except Exception as e:
                logger.warning("Error awaiting child sub-agents before yield: %s", e)

            # Creator agents may have changed extensions on disk; reload them so
            # the new skills, hooks, workflows, tools, commands, and servers are
            # available to the rest of the session immediately.
            if coder.edit_format == "subagent":
                try:
                    agent_service = AgentService.get_instance(coder)
                    if agent_service.get_agent_name(coder) == "creator":
                        from cecli.helpers.creator.utils import (
                            reload_creator_extensions,
                        )

                        for message in await reload_creator_extensions(coder):
                            coder.io.tool_output(message, type="tool-result")
                except Exception as e:
                    logger.warning("Failed to reload creator extensions: %s", e)

            coder.agent_finished = True

            # If this is a sub-agent, capture the summary for the parent
            summary = kwargs.get("summary", None)

            # Fire memorizer with yield summary (skip if already a memorizer)
            if (
                not waited_for_sub_agents
                and getattr(coder, "auto_memory", False)
                and summary
                and coder.turn_count >= 5
            ):
                agent_service = AgentService.get_instance(coder)
                if agent_service.get_agent_name(coder) != "memorizer":
                    from cecli.helpers.memory.utils import invoke_memorizer

                    coroutines.fire_and_forget(
                        invoke_memorizer(coder, additional_context=f"Yield summary: {summary}")
                    )
            parent_uuid = coder.parent_uuid
            if parent_uuid:
                try:

                    AgentService.mark_sub_agent_finished(
                        sub_coder_uuid=coder.uuid,
                        parent_uuid=parent_uuid,
                        summary=summary,
                    )
                except Exception:
                    pass

            if coder.files_edited_by_tools:
                _ = await coder.auto_commit(coder.files_edited_by_tools)
                coder.files_edited_by_tools = set()

            if summary:
                response.append_result(f"Yielded. Summary: {summary}")
                return response
            response.append_result("Yielded.")
            return response

        # coder.io.tool_Error("Error: Could not mark agent task as finished")
        response.append_error("Could not yield control")
        return response

    @classmethod
    def format_output(cls, coder, mcp_server, tool_response):
        color_start, color_end = color_markers(coder)

        # Output header
        tool_header(coder=coder, mcp_server=mcp_server, tool_response=tool_response)

        try:
            params = ToolValidations.validate_params(
                tool_response.function.arguments, cls.VALIDATIONS, cls.SCHEMA
            )
        except ToolError:
            coder.io.tool_error("Invalid Tool JSON")
            return

        wait = params.get("wait")
        if wait:
            coder.io.tool_output("")
            coder.io.tool_output(f"{color_start}Wait:{color_end}")
            coder.io.tool_output(f"{wait} seconds")
            coder.io.tool_output("")

        summary = params.get("summary")
        if summary:
            coder.io.tool_output("")
            coder.io.tool_output(f"{color_start}Summary:{color_end}")
            coder.io.tool_output(summary)
            coder.io.tool_output("")

        tool_footer(coder=coder, tool_response=tool_response, params=params)

    @classmethod
    def _has_active_work(cls, coder):
        """Return True when a running background command or sub-agent can be awaited."""
        from cecli.helpers.agents.service import AgentService
        from cecli.helpers.background_commands import BackgroundCommandManager

        try:
            background_commands = BackgroundCommandManager.list_background_commands()
        except Exception:
            background_commands = {}

        if cls._has_active_computer_goal(coder):
            return True

        if any(info.get("running", False) for info in background_commands.values()):
            return True

        try:
            agent_service = AgentService.get_instance(coder)
            children = agent_service.get_children(coder)
        except Exception:
            return False

        return any(
            not info.independent
            and not info.detached
            and info.generate_task is not None
            and not info.generate_task.done()
            for info in children
        )

    @classmethod
    def _has_active_computer_goal(cls, coder) -> bool:
        """Return True when the coder's computer-use goal manager has active work."""
        manager = getattr(coder, "_computer_goal_manager", None)

        if manager is None or not callable(getattr(manager, "status", None)):
            return False

        try:
            from cecli.helpers.computer_use.manager import ACTIVE_STATUSES

            snapshot = manager.status() or {}
            if not isinstance(snapshot, dict):
                return False
            active = snapshot.get("active")
            if isinstance(active, dict) and active.get("status") in ACTIVE_STATUSES:
                return True

            return bool(snapshot.get("pending"))
        except Exception:
            return False

    @classmethod
    def _has_queued_messages(cls, coder) -> bool:
        """Return True when a mid-turn user/steering message is queued for *coder*."""
        try:
            from cecli.helpers.conversation.service import ConversationService

            manager = ConversationService.get_manager(coder)
            return bool(getattr(manager, "_queue", None))
        except Exception:
            return False

    @classmethod
    def _clamp_wait_seconds(cls, wait) -> int:
        if isinstance(wait, bool):
            wait_seconds = 60
        else:
            try:
                wait_seconds = int(wait)
            except (ValueError, TypeError):
                wait_seconds = 60

        return max(15, min(300, wait_seconds))

    @classmethod
    async def _await_interruptible_wait(cls, coder, wait_seconds: int):
        interrupt_event = coder.interrupt_event
        if interrupt_event is None:
            interrupt_event = ThreadSafeEvent()

        had_active_computer = cls._has_active_computer_goal(coder)
        started = time.monotonic()
        deadline = started + wait_seconds
        interrupt_task = asyncio.create_task(interrupt_event.wait())
        wake_reason = None

        try:
            while True:
                if interrupt_task.done():
                    wake_reason = "interrupt"
                    break

                if cls._has_queued_messages(coder):
                    wake_reason = "message"
                    break

                if had_active_computer and not cls._has_active_computer_goal(coder):
                    wake_reason = "computer_done"
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break

                done, _ = await asyncio.wait(
                    {interrupt_task},
                    timeout=min(0.25, remaining),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if interrupt_task in done:
                    wake_reason = "interrupt"
                    break
        finally:
            if not interrupt_task.done():
                interrupt_task.cancel()
                try:
                    await interrupt_task
                except (asyncio.CancelledError, Exception):
                    pass

        elapsed = max(0.0, time.monotonic() - started)
        return wake_reason, elapsed
