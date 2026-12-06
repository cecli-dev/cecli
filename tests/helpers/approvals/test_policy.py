"""Tests for the security_config.approvals policy."""

import pytest

from cecli.helpers.approvals import (
    ApprovalMode,
    ApprovalsPolicy,
    BlockAction,
    parse_policy,
)
from cecli.helpers.approvals.config import security_config_with_approvals
from cecli.helpers.approvals.verdict import CATEGORIES

SECURITY = {
    "allowed-domains": ["github.com"],
    "approvals": {
        "mode": "auto",
        "categories": {"git": False, "remote": False},
    },
}


def test_defaults_to_auto_with_all_categories():
    policy = parse_policy(None)

    assert policy.mode is ApprovalMode.AUTO
    assert policy.enabled_categories() == set(CATEGORIES)
    assert policy.explicit is False


def test_nested_mode_and_categories():
    policy = parse_policy(SECURITY)

    assert policy.mode is ApprovalMode.AUTO
    assert policy.category_enabled("git") is False
    assert policy.category_enabled("remote") is False
    assert policy.category_enabled("catastrophe") is True


def test_json_string_security_config():
    policy = parse_policy('{"approvals": {"mode": "yolo"}}')

    assert policy.mode is ApprovalMode.YOLO


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        parse_policy({"approvals": {"mode": "sometimes"}})


def test_unknown_category_rejected():
    with pytest.raises(ValueError):
        parse_policy({"approvals": {"categories": {"nonsense": True}}})


def test_cli_mode_wins():
    policy = parse_policy(SECURITY, mode="manual")

    assert policy.mode is ApprovalMode.MANUAL
    assert policy.explicit is True


def test_legacy_flags_map_to_modes():
    assert parse_policy(None, yes_always=True).mode is ApprovalMode.AUTO
    assert parse_policy(None, yes_always_commands=True).mode is ApprovalMode.YOLO
    assert parse_policy(None, yes_always=False).mode is ApprovalMode.MANUAL


def test_cli_beats_legacy_flags():
    policy = parse_policy(SECURITY, mode="manual", yes_always_commands=True)

    assert policy.mode is ApprovalMode.MANUAL


def test_config_mode_used_without_cli_flags():
    policy = parse_policy(SECURITY)

    assert policy.mode is ApprovalMode.AUTO


def test_auto_confirm_semantics():
    manual = parse_policy({"approvals": {"mode": "manual"}})
    auto = parse_policy({"approvals": {"mode": "auto"}})
    yolo = parse_policy({"approvals": {"mode": "yolo"}})

    assert manual.auto_confirm(explicit=False) is False
    assert auto.auto_confirm(explicit=False) is True
    assert auto.auto_confirm(explicit=True) is False
    assert yolo.auto_confirm(explicit=True) is True


def test_describe_lists_enabled_categories():
    policy = parse_policy(SECURITY)

    assert "mode=auto" in policy.describe()
    assert "git" not in policy.describe()
    assert "catastrophe" in policy.describe()


def test_serialize_back_into_security_config():
    policy = parse_policy(SECURITY)
    security = security_config_with_approvals(SECURITY, policy)

    assert security["allowed-domains"] == ["github.com"]
    assert security["approvals"]["mode"] == "auto"
    assert security["approvals"]["categories"]["git"] is False


def test_empty_policy_object():
    assert isinstance(parse_policy({}), ApprovalsPolicy)


def test_behavior_defaults_to_ask_and_parses_options():
    assert parse_policy(None).behavior is BlockAction.ASK
    assert parse_policy({"approvals": {"behavior": "block"}}).behavior is BlockAction.BLOCK
    assert parse_policy({"approvals": {"behavior": "ask"}}).behavior is BlockAction.ASK

    with pytest.raises(ValueError):
        parse_policy({"approvals": {"behavior": "ignore"}})


def test_serialize_preserves_behavior():
    policy = parse_policy({"approvals": {"mode": "auto", "behavior": "block"}})
    security = security_config_with_approvals({}, policy)

    assert security["approvals"]["behavior"] == "block"
    assert "behavior=block" in policy.describe()
