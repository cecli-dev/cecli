import pytest

from cecli.commands.exit import ExitCommand
from cecli.commands.quit import QuitCommand


class FakeIO:
    is_acp = True

    def __init__(self):
        self.errors = []

    def tool_error(self, message, **kwargs):
        self.errors.append(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [ExitCommand, QuitCommand])
async def test_exit_commands_are_masked_in_acp(command):
    io = FakeIO()

    result = await command.execute(io, None, "")

    assert result
    assert io.errors
    assert "desktop app" in io.errors[0].lower()
