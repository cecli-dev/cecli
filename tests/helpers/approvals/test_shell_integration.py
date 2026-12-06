"""Integration tests for approvals enforcement in the shell tool."""

from types import SimpleNamespace

import pytest

from cecli.helpers.approvals import parse_policy
from cecli.tools.shell import Tool


@pytest.fixture(autouse=True)
def clear_session_commands():
    Tool.ALLOWED_SESSION_COMMANDS.clear()
    yield
    Tool.ALLOWED_SESSION_COMMANDS.clear()


class FakeIO:
    def __init__(self, confirm_result=True):
        self.errors = []
        self.warnings = []
        self.asks = 0
        self.last_prompt = None
        self.last_explicit = None
        self.confirm_result = confirm_result

    async def confirm_ask(self, question, *args, **kwargs):
        self.asks += 1
        self.last_prompt = question
        self.last_explicit = kwargs.get("explicit_yes_required")
        return self.confirm_result

    def tool_error(self, message):
        self.errors.append(message)

    def tool_warning(self, message):
        self.warnings.append(message)


class FakeCoder:
    def __init__(
        self,
        policy=None,
        yes_always_commands=False,
        skip_cli_confirmations=False,
        confirm_result=True,
    ):
        self.args = SimpleNamespace(
            approvals_policy=policy,
            yes_always_commands=yes_always_commands,
        )
        self.io = FakeIO(confirm_result=confirm_result)
        self.skip_cli_confirmations = skip_cli_confirmations
        self.root = "/home/user/project"


def policy(mode="auto", behavior="block", **categories):
    return parse_policy(
        {
            "approvals": {
                "mode": mode,
                "behavior": behavior,
                "categories": categories or None,
            }
        },
    )


async def test_auto_blocks_catastrophe():
    coder = FakeCoder(policy("auto"))

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is False
    assert coder.io.asks == 0
    assert "machine/system-files-modify" in coder.io.errors[0]


async def test_auto_blocks_git_category():
    coder = FakeCoder(policy("auto"))

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False
    assert "work/changes-discard" in coder.io.errors[0]


async def test_auto_allows_routine_commands_without_asking():
    coder = FakeCoder(policy("auto"))

    confirmed = await Tool._get_confirmation(coder, "git status", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_auto_allows_destructive_command_when_category_disabled():
    coder = FakeCoder(policy("auto", catastrophe=False))

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0
    assert coder.io.errors == []


async def test_manual_mode_still_asks():
    coder = FakeCoder(policy("manual"))

    confirmed = await Tool._get_confirmation(coder, "git status", False)

    assert confirmed is True
    assert coder.io.asks >= 1


async def test_yolo_skips_guard_and_prompt():
    coder = FakeCoder(policy("yolo"))

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_auto_blocks_even_with_skip_cli_confirmations():
    coder = FakeCoder(policy("auto"), skip_cli_confirmations=True)

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False


async def test_legacy_yolo_unchanged_without_policy():
    coder = FakeCoder(None, yes_always_commands=True)

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True


async def test_auto_ask_prompts_and_respects_user_decline():
    coder = FakeCoder(policy("auto", behavior="ask"), confirm_result=False)

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is False
    assert coder.io.asks == 1
    assert coder.io.last_explicit is True
    assert "machine/system-files-modify" in coder.io.warnings[0]


async def test_auto_ask_prompts_and_allows_when_user_confirms():
    coder = FakeCoder(policy("auto", behavior="ask"), confirm_result=True)

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is True
    assert coder.io.asks == 1
    assert coder.io.last_explicit is True
    assert "work/changes-discard" in coder.io.warnings[0]


async def test_auto_ask_still_prompts_with_skip_cli_confirmations():
    coder = FakeCoder(
        policy("auto", behavior="ask"),
        skip_cli_confirmations=True,
        confirm_result=False,
    )

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False
    assert coder.io.asks == 1
