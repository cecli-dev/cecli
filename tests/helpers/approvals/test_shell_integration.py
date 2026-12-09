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
        confirm_result=True,
        coder_policy=None,
        allowed_commands=None,
    ):
        self.args = SimpleNamespace(
            approvals_policy=policy,
            yes_always_commands=yes_always_commands,
        )
        self.io = FakeIO(confirm_result=confirm_result)
        self.approvals_policy = coder_policy
        self.agent_config = {"allowed_commands": allowed_commands or []}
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


async def test_legacy_skip_flag_does_not_bypass_guard():
    coder = FakeCoder(policy("auto"))
    coder.skip_cli_confirmations = True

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


async def test_legacy_skip_flag_does_not_bypass_guard_prompt():
    coder = FakeCoder(policy("auto", behavior="ask"), confirm_result=False)
    coder.skip_cli_confirmations = True

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False
    assert coder.io.asks == 1


async def test_agent_yolo_policy_overrides_global_auto():
    coder = FakeCoder(policy("auto"), coder_policy=policy("yolo"))

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_agent_manual_policy_overrides_global_yolo():
    coder = FakeCoder(policy("yolo"), coder_policy=policy("manual"))

    confirmed = await Tool._get_confirmation(coder, "git status", False)

    assert confirmed is True
    assert coder.io.asks >= 1


async def test_agent_auto_policy_overrides_global_yolo():
    coder = FakeCoder(policy("yolo"), coder_policy=policy("auto"))

    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False
    assert "work/changes-discard" in coder.io.errors[0]


async def test_agent_category_override_enables_guard():
    coder = FakeCoder(
        policy("auto", "ask", git=False),
        coder_policy=policy("auto", "ask", git=True),
        confirm_result=False,
    )
    confirmed = await Tool._get_confirmation(coder, "git reset --hard", False)

    assert confirmed is False
    assert coder.io.asks == 1


async def test_missing_coder_policy_falls_back_to_args_policy():
    coder = FakeCoder(policy("yolo"))

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0


@pytest.mark.parametrize(
    "mode,behavior",
    [("auto", "block"), ("auto", "ask"), ("manual", "block")],
)
async def test_allowed_single_destructive_command_bypasses_policy(mode, behavior):
    coder = FakeCoder(policy(mode, behavior=behavior), allowed_commands=["rm -rf /"])

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_allowed_single_command_bypasses_without_policy():
    coder = FakeCoder(None, allowed_commands=["rm -rf /"])

    confirmed = await Tool._get_confirmation(coder, "rm -rf /", False)

    assert confirmed is True
    assert coder.io.asks == 0


@pytest.mark.parametrize("mode", ["auto", "manual"])
async def test_allowed_compound_all_subcommands_bypasses_policy(mode):
    coder = FakeCoder(
        policy(mode),
        allowed_commands=["git reset --hard*", "echo*"],
    )

    confirmed = await Tool._get_confirmation(coder, "git reset --hard && echo done", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_allowed_risky_subcommand_exempts_only_itself():
    coder = FakeCoder(policy("auto"), allowed_commands=["git reset --hard*"])

    confirmed = await Tool._get_confirmation(coder, "git reset --hard && echo done", False)

    assert confirmed is True
    assert coder.io.asks == 0


async def test_allowed_safe_subcommand_does_not_hide_destructive_one():
    coder = FakeCoder(policy("auto"), allowed_commands=["pytest*"])

    confirmed = await Tool._get_confirmation(coder, "pytest && rm -rf /", False)

    assert confirmed is False
    assert coder.io.asks == 0


async def test_allowed_safe_subcommand_still_prompts_in_manual():
    coder = FakeCoder(policy("manual"), confirm_result=False, allowed_commands=["pytest*"])

    confirmed = await Tool._get_confirmation(coder, "pytest && rm -rf /", False)

    assert confirmed is False
    assert coder.io.asks == 1


async def test_execute_auto_block_returns_reason_in_tool_errors():
    import json

    coder = FakeCoder(policy("auto"))

    response = await Tool.execute(coder, command="rm -rf /")
    payload = json.loads(str(response))

    assert payload["result"] == []
    assert len(payload["errors"]) == 1
    assert "machine/system-files-modify" in payload["errors"][0]
    assert "Blocked potentially destructive command" in payload["errors"][0]


async def test_execute_auto_ask_decline_returns_reason_in_tool_errors():
    import json

    coder = FakeCoder(policy("auto", behavior="ask"), confirm_result=False)

    response = await Tool.execute(coder, command="git reset --hard")
    payload = json.loads(str(response))

    assert payload["result"] == []
    assert len(payload["errors"]) == 1
    assert "work/changes-discard" in payload["errors"][0]
    assert "declined by user" in payload["errors"][0]


async def test_execute_manual_decline_keeps_generic_skip_message():
    import json

    coder = FakeCoder(policy("manual"), confirm_result=False)

    response = await Tool.execute(coder, command="echo hi")
    payload = json.loads(str(response))

    assert payload["errors"] == []
    assert payload["result"][0]["content"] == "Command execution skipped by user."
