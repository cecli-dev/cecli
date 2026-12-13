import asyncio
import queue
from unittest.mock import AsyncMock, patch

import pytest

from cecli.helpers import queues
from cecli.io import ConfirmGroup
from cecli.tui.io import TextualInputOutput


def _make_io():
    return TextualInputOutput(queue.Queue(), queue.Queue(), pretty=False, fancy_input=False)


def _confirmation_requests(output_queue):
    return [msg for msg in output_queue.queue if msg.get("type") == "confirmation"]


def _fail_wait():
    raise AssertionError("confirm_ask must not wait when the group preference is set")


def _patch_wait_for_input():
    return patch(
        "cecli.tui.io.queues.wait_for_input",
        new=AsyncMock(side_effect=_fail_wait),
    )


@pytest.mark.parametrize("preference,expected", [("skip", False), ("all", True)])
def test_group_preference_returns_without_waiting_for_input(preference, expected):
    io = _make_io()
    group = ConfirmGroup(["https://example.com/a", "https://example.com/b"])
    group.preference = preference

    with _patch_wait_for_input():
        result = asyncio.run(
            asyncio.wait_for(
                io.confirm_ask(
                    "Add URL to the chat?", subject="https://example.com/b", group=group
                ),
                timeout=1,
            )
        )

    assert result is expected
    assert _confirmation_requests(io.output_queue) == []


def test_group_skip_preference_applies_to_each_remaining_item():
    io = _make_io()
    group = ConfirmGroup(["https://example.com/a", "https://example.com/b"])
    group.preference = "skip"
    results = []

    async def ask_remaining():
        for _ in range(2):
            results.append(
                await asyncio.wait_for(
                    io.confirm_ask(
                        "Add URL to the chat?", subject="https://example.com/b", group=group
                    ),
                    timeout=1,
                )
            )

    with _patch_wait_for_input():
        asyncio.run(ask_remaining())

    assert results == [False, False]
    assert _confirmation_requests(io.output_queue) == []


def test_skip_response_applies_to_remaining_group_items():
    io = _make_io()
    coder_uuid = "tui-test-skip-group"
    coder_queue = queue.Queue()
    queues.register_coder_queue(coder_uuid, coder_queue)
    coder_queue.put({"confirmed": "skip"})

    try:
        group = ConfirmGroup(["https://example.com/a", "https://example.com/b"])
        with _patch_wait_for_input():
            first = asyncio.run(
                asyncio.wait_for(
                    io.confirm_ask(
                        "Add URL to the chat?",
                        subject="https://example.com/a",
                        group=group,
                        coder_uuid=coder_uuid,
                    ),
                    timeout=1,
                )
            )
            prompts_after_first = len(_confirmation_requests(io.output_queue))
            second = asyncio.run(
                asyncio.wait_for(
                    io.confirm_ask(
                        "Add URL to the chat?",
                        subject="https://example.com/b",
                        group=group,
                        coder_uuid=coder_uuid,
                    ),
                    timeout=1,
                )
            )
    finally:
        queues.unregister_coder_queue(coder_uuid)

    assert first is False
    assert second is False
    assert group.preference == "skip"
    assert prompts_after_first == 1
    assert len(_confirmation_requests(io.output_queue)) == 1
