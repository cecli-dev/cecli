"""Tests for waking the primary agent from a broadcast."""

import queue
from types import SimpleNamespace

from cecli.helpers import queues
from cecli.helpers.agents.service import AgentService


class FakeAgent:
    def __init__(self, accepts=True):
        self.accepts = accepts
        self.injected = []

    def inject_input(self, text):
        if not self.accepts:
            return False

        self.injected.append(text)
        return True


def make_service():
    return AgentService.__new__(AgentService)


def test_wake_primary_injects_into_an_acp_agent():
    agent = FakeAgent()
    primary = SimpleNamespace(
        uuid="primary-1",
        io=SimpleNamespace(is_acp=True, agent=agent, output_task=None),
    )

    assert make_service().wake_primary(primary, "hello") == "started"
    assert agent.injected == ["hello"]


def test_wake_primary_uses_the_coder_queue_off_acp():
    coder_queue = queue.Queue()
    queues.register_coder_queue("primary-2", coder_queue)
    try:
        primary = SimpleNamespace(uuid="primary-2", io=SimpleNamespace(output_task=None))

        assert make_service().wake_primary(primary, "hello") == "started"
        assert coder_queue.get_nowait()["text"] == "hello"
    finally:
        queues.unregister_coder_queue("primary-2")
