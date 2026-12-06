"""Deterministic approval policy and destructive-command guard.

Public API::

    from cecli.helpers.approvals import ApprovalMode, check_command, parse_policy
"""

from cecli.helpers.approvals.agents import (
    extract_agent_approval_policy,
    get_coder_approval_policy,
    merge_agent_approvals_config,
    merge_approval_policies,
    normalize_agent_approvals,
)
from cecli.helpers.approvals.config import ApprovalsPolicy, parse_policy
from cecli.helpers.approvals.engine import check_command, is_command_allowed
from cecli.helpers.approvals.verdict import (
    CATEGORIES,
    ApprovalMode,
    BlockAction,
    Category,
    GuardVerdict,
)

__all__ = [
    "ApprovalsPolicy",
    "ApprovalMode",
    "BlockAction",
    "CATEGORIES",
    "Category",
    "GuardVerdict",
    "check_command",
    "is_command_allowed",
    "extract_agent_approval_policy",
    "get_coder_approval_policy",
    "merge_agent_approvals_config",
    "merge_approval_policies",
    "normalize_agent_approvals",
    "parse_policy",
]
