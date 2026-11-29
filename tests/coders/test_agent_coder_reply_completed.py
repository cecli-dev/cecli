from unittest.mock import patch

from cecli.coders.agent_coder import AgentCoder


class TestAgentCoderReplyCompleted:
    """Tests for AgentCoder.reply_completed turn-completion semantics."""

    @staticmethod
    def _make_coder(**overrides):
        coder = AgentCoder.__new__(AgentCoder)
        coder.partial_response_content = ""
        coder.partial_response_tool_calls = []
        coder.partial_response_reasoning_content = ""
        coder.agent_finished = False
        coder.agent_config = {"command_timeout": 30}
        coder.tool_usage_history = []
        coder.tool_usage_retries = 20
        coder.num_reflections = 0
        coder.max_reflections = 5
        coder.reflected_message = None

        for key, value in overrides.items():
            setattr(coder, key, value)

        return coder

    async def test_reasoning_without_content_reflects(self):
        coder = self._make_coder(
            partial_response_reasoning_content="I should inspect the file first."
        )

        with patch(
            "cecli.coders.agent_coder.BackgroundCommandManager.list_background_commands",
            return_value={},
        ):
            completed = await coder.reply_completed()

        assert completed is False
        assert coder.reflected_message is not None
        assert 'type="empty_response"' in coder.reflected_message

    async def test_punctuation_only_reasoning_yields(self):
        coder = self._make_coder(partial_response_reasoning_content="!!!!")

        with patch(
            "cecli.coders.agent_coder.BackgroundCommandManager.list_background_commands",
            return_value={},
        ):
            completed = await coder.reply_completed()

        assert completed is True
        assert coder.reflected_message is None

    async def test_reasoning_yields_when_reflection_budget_exhausted(self):
        coder = self._make_coder(
            partial_response_reasoning_content="Still thinking.",
            num_reflections=5,
            max_reflections=5,
        )

        with patch(
            "cecli.coders.agent_coder.BackgroundCommandManager.list_background_commands",
            return_value={},
        ):
            completed = await coder.reply_completed()

        assert completed is True
        assert coder.reflected_message is None
