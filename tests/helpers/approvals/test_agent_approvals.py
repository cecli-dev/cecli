"""Tests for per-agent approval policy helpers and resolution."""

from types import SimpleNamespace

from cecli.coders.agent_coder import AgentCoder
from cecli.helpers.approvals import (
    ApprovalMode,
    ApprovalsPolicy,
    BlockAction,
    extract_agent_approval_policy,
    get_coder_approval_policy,
    merge_agent_approvals_config,
    merge_approval_policies,
    normalize_agent_approvals,
    parse_policy,
)


def _agent_coder(metadata, base_policy=None):
    coder = SimpleNamespace(
        args=SimpleNamespace(approvals_policy=base_policy),
        start_up_errors=[],
    )

    return AgentCoder._get_agent_config(coder, config=metadata), coder


# ------------------------------------------------------------------ #
# normalize_agent_approvals
# ------------------------------------------------------------------ #


def test_normalize_empty_config():
    assert normalize_agent_approvals({}) == {}
    assert normalize_agent_approvals(None) == {}


def test_normalize_passes_through_approvals():
    approvals = {"mode": "manual", "behavior": "block", "categories": {"git": False}}

    assert normalize_agent_approvals({"approvals": approvals}) == approvals


def test_normalize_yolo_maps_to_mode():
    assert normalize_agent_approvals({"yolo": True}) == {"mode": "yolo"}


def test_normalize_skip_cli_confirmations_maps_to_mode():
    assert normalize_agent_approvals({"skip_cli_confirmations": True}) == {"mode": "yolo"}


def test_normalize_yolo_flag_wins_over_skip_alias():
    assert normalize_agent_approvals({"yolo": False, "skip_cli_confirmations": True}) == {}


def test_normalize_keeps_explicit_mode_over_yolo():
    normalized = normalize_agent_approvals({"yolo": True, "approvals": {"mode": "manual"}})

    assert normalized["mode"] == "manual"


def test_normalize_yolo_preserves_other_approvals_keys():
    normalized = normalize_agent_approvals(
        {"yolo": True, "approvals": {"categories": {"git": False}}}
    )

    assert normalized == {"categories": {"git": False}, "mode": "yolo"}


def test_normalize_rejects_non_mapping_approvals():
    import pytest

    with pytest.raises(ValueError):
        normalize_agent_approvals({"approvals": "yolo"})


# ------------------------------------------------------------------ #
# merge_approval_policies
# ------------------------------------------------------------------ #


def test_merge_policies_returns_base_without_override():
    base = parse_policy({"approvals": {"mode": "auto"}})

    assert merge_approval_policies(base, None) is base
    assert merge_approval_policies(base, {}) is base


def test_merge_policies_overlays_mode_behavior_and_categories():
    base = parse_policy(
        {"approvals": {"mode": "auto", "behavior": "block", "categories": {"git": False}}}
    )

    merged = merge_approval_policies(
        base, {"mode": "manual", "behavior": "ask", "categories": {"remote": False}}
    )

    assert merged.mode is ApprovalMode.MANUAL
    assert merged.behavior is BlockAction.ASK
    assert merged.category_enabled("git") is False
    assert merged.category_enabled("remote") is False
    assert merged.explicit is True


def test_merge_policies_accepts_policy_override():
    override = ApprovalsPolicy(mode=ApprovalMode.YOLO)

    assert merge_approval_policies(None, override) is override


def test_merge_policies_rejects_non_mapping_override():
    import pytest

    with pytest.raises(ValueError):
        merge_approval_policies(None, "yolo")


def test_merge_policies_rejects_invalid_mode_and_category():
    import pytest

    with pytest.raises(ValueError):
        merge_approval_policies(None, {"mode": "sometimes"})

    with pytest.raises(ValueError):
        merge_approval_policies(None, {"categories": {"nonsense": True}})


# ------------------------------------------------------------------ #
# extract_agent_approval_policy
# ------------------------------------------------------------------ #


def test_extract_returns_base_without_agent_approvals():
    base = parse_policy({"approvals": {"mode": "auto"}})

    assert extract_agent_approval_policy({}, base) is base
    assert extract_agent_approval_policy(None, base) is base


def test_extract_yolo_preserves_base_categories():
    base = parse_policy({"approvals": {"categories": {"git": False}}})

    policy = extract_agent_approval_policy({"yolo": True}, base)

    assert policy.mode is ApprovalMode.YOLO
    assert policy.category_enabled("git") is False


def test_extract_skip_alias_maps_to_yolo():
    policy = extract_agent_approval_policy({"skip_cli_confirmations": True})

    assert policy.mode is ApprovalMode.YOLO


def test_extract_explicit_mode_beats_deprecated_yolo():
    policy = extract_agent_approval_policy({"yolo": True, "approvals": {"mode": "manual"}})

    assert policy.mode is ApprovalMode.MANUAL


def test_extract_invalid_approvals_rejected():
    import pytest

    with pytest.raises(ValueError):
        extract_agent_approval_policy({"approvals": "yolo"})


# ------------------------------------------------------------------ #
# merge_agent_approvals_config
# ------------------------------------------------------------------ #


def test_merge_configs_deep_merges_categories():
    base = {"approvals": {"mode": "auto", "categories": {"git": False, "remote": True}}}
    override = {"approvals": {"categories": {"remote": False}}}

    merged = merge_agent_approvals_config(base, override)

    assert merged["approvals"]["mode"] == "auto"
    assert merged["approvals"]["categories"] == {"git": False, "remote": False}


def test_merge_configs_override_deprecated_yolo():
    merged = merge_agent_approvals_config({"approvals": {"mode": "auto"}}, {"yolo": True})

    assert merged["approvals"]["mode"] == "yolo"


def test_merge_configs_explicit_override_mode_wins():
    merged = merge_agent_approvals_config({"yolo": True}, {"approvals": {"mode": "manual"}})

    assert merged["approvals"]["mode"] == "manual"


def test_merge_configs_without_approvals_returns_empty():
    assert merge_agent_approvals_config({}, {}) == {}


def test_merged_config_resolves_to_expected_policy():
    config = merge_agent_approvals_config(
        {"approvals": {"categories": {"git": False}}}, {"skip_cli_confirmations": True}
    )

    policy = extract_agent_approval_policy(config)

    assert policy.mode is ApprovalMode.YOLO
    assert policy.category_enabled("git") is False


# ------------------------------------------------------------------ #
# get_coder_approval_policy
# ------------------------------------------------------------------ #


def test_get_coder_policy_prefers_coder_attribute():
    coder_policy = ApprovalsPolicy(mode=ApprovalMode.MANUAL)
    coder = SimpleNamespace(
        approvals_policy=coder_policy,
        args=SimpleNamespace(approvals_policy=ApprovalsPolicy(mode=ApprovalMode.YOLO)),
    )

    assert get_coder_approval_policy(coder) is coder_policy


def test_get_coder_policy_falls_back_to_args():
    args_policy = ApprovalsPolicy(mode=ApprovalMode.AUTO)
    coder = SimpleNamespace(
        approvals_policy=None, args=SimpleNamespace(approvals_policy=args_policy)
    )

    assert get_coder_approval_policy(coder) is args_policy


def test_get_coder_policy_falls_back_to_io():
    io_policy = ApprovalsPolicy(mode=ApprovalMode.YOLO)
    coder = SimpleNamespace(
        approvals_policy=None,
        args=SimpleNamespace(approvals_policy=None),
        io=SimpleNamespace(approvals=io_policy),
    )

    assert get_coder_approval_policy(coder) is io_policy


def test_get_coder_policy_ignores_non_policy_values():
    coder = SimpleNamespace(approvals_policy="yolo", args=None, io=None)

    assert get_coder_approval_policy(coder) is None
    assert get_coder_approval_policy(None) is None


# ------------------------------------------------------------------ #
# AgentCoder._get_agent_config
# ------------------------------------------------------------------ #


def test_agent_config_sets_policy_from_approvals():
    _, coder = _agent_coder(
        {"approvals": {"mode": "manual", "behavior": "block", "categories": {"git": False}}}
    )

    policy = coder.approvals_policy

    assert policy.mode is ApprovalMode.MANUAL
    assert policy.behavior is BlockAction.BLOCK
    assert policy.category_enabled("git") is False
    assert not hasattr(coder, "skip_cli_confirmations")


def test_agent_config_deprecated_yolo_maps_to_yolo_policy():
    _, coder = _agent_coder({"yolo": True})

    assert coder.approvals_policy.mode is ApprovalMode.YOLO
    assert not hasattr(coder, "yolo")


def test_agent_config_deprecated_skip_alias_maps_to_yolo_policy():
    _, coder = _agent_coder({"skip_cli_confirmations": True})

    assert coder.approvals_policy.mode is ApprovalMode.YOLO


def test_agent_config_explicit_mode_beats_deprecated_yolo():
    _, coder = _agent_coder({"yolo": True, "approvals": {"mode": "manual"}})

    assert coder.approvals_policy.mode is ApprovalMode.MANUAL


def test_agent_config_without_approvals_keeps_base_policy():
    base = parse_policy({"approvals": {"mode": "auto"}})

    _, coder = _agent_coder({}, base)

    assert coder.approvals_policy is base


def test_agent_config_invalid_approvals_reports_startup_error():
    base = parse_policy({"approvals": {"mode": "auto"}})

    _, coder = _agent_coder({"approvals": "yolo"}, base)

    assert coder.approvals_policy is base
    assert any("Invalid agent-config approvals" in error for error in coder.start_up_errors)


def test_agent_config_invalid_category_reports_startup_error():
    _, coder = _agent_coder({"approvals": {"categories": {"nonsense": True}}})

    assert coder.approvals_policy is None
    assert any("Invalid agent-config approvals" in error for error in coder.start_up_errors)
