"""Deterministic approval policy and destructive-command guard.

Public API::

    from cecli.approvals import ApprovalMode, check_command, parse_policy
"""

from cecli.approvals.config import ApprovalsPolicy, parse_policy
from cecli.approvals.engine import check_command
from cecli.approvals.verdict import (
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
    "parse_policy",
]
