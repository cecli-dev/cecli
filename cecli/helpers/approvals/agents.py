"""Agent-level approval policy helpers.

Centralizes how ``agent_config.approvals`` is normalized, merged across
sub-agent inheritance, and extracted for runtime enforcement. Legacy ``yolo``
and ``skip_cli_confirmations`` flags are accepted but normalized to
``approvals: {mode: yolo}`` at the edge.
"""

from typing import Any, Dict, Mapping, Optional

from cecli.helpers import nested
from cecli.helpers.approvals.config import (
    ApprovalsPolicy,
    as_mapping,
    parse_categories,
)
from cecli.helpers.approvals.verdict import ApprovalMode, BlockAction
from cecli.helpers.config_utils import deep_merge


def normalize_agent_approvals(agent_config: Any) -> Dict[str, Any]:
    """Return the approvals mapping, folding deprecated flags into ``mode``."""
    cfg = as_mapping(agent_config)
    raw_approvals = cfg.get("approvals")

    if raw_approvals is not None and not isinstance(raw_approvals, Mapping):
        raise ValueError("agent_config.approvals must be a mapping")

    approvals = dict(raw_approvals) if raw_approvals else {}

    if "yolo" in cfg and cfg["yolo"] is not None:
        deprecated_yolo = bool(cfg["yolo"])
    elif "skip_cli_confirmations" in cfg and cfg["skip_cli_confirmations"] is not None:
        deprecated_yolo = bool(cfg["skip_cli_confirmations"])
    else:
        deprecated_yolo = False

    if deprecated_yolo and approvals.get("mode") is None:
        approvals["mode"] = ApprovalMode.YOLO.value

    return approvals


def merge_approval_policies(
    base_policy: Optional[ApprovalsPolicy], override: Any
) -> Optional[ApprovalsPolicy]:
    """Overlay an approvals mapping onto a base policy."""
    if override is None or override == {}:
        return base_policy

    if isinstance(override, ApprovalsPolicy):
        return override

    if not isinstance(override, Mapping):
        raise ValueError("agent_config.approvals must be a mapping")

    base = base_policy or ApprovalsPolicy()
    raw_mode = override.get("mode")

    if raw_mode is not None:
        mode = ApprovalMode.parse(raw_mode)
        explicit = True
    else:
        mode = base.mode
        explicit = base.explicit

    raw_behavior = override.get("behavior")

    if raw_behavior is not None:
        behavior = BlockAction.parse(raw_behavior)
    else:
        behavior = base.behavior

    categories = parse_categories(
        override.get("categories"), base.categories, "agent_config.approvals.categories"
    )

    return ApprovalsPolicy(
        mode=mode,
        behavior=behavior,
        categories=categories,
        explicit=explicit,
    )


def extract_agent_approval_policy(
    agent_config: Any = None, base_policy: Optional[ApprovalsPolicy] = None
) -> Optional[ApprovalsPolicy]:
    """Resolve ``agent_config.approvals`` on top of an optional base policy."""
    approvals = normalize_agent_approvals(agent_config)

    if not approvals:
        return base_policy

    return merge_approval_policies(base_policy, approvals)


def merge_agent_approvals_config(base_config: Any, override_config: Any) -> Dict[str, Any]:
    """Merge two agent configs' approvals, normalizing deprecated flags first."""
    base_approvals = normalize_agent_approvals(base_config)
    override_approvals = normalize_agent_approvals(override_config)
    merged_approvals = deep_merge(base_approvals, override_approvals)

    if not merged_approvals:
        return {}

    return {"approvals": merged_approvals}


def get_coder_approval_policy(coder: Any) -> Optional[ApprovalsPolicy]:
    """Return the first valid approval policy attached to a coder."""
    if coder is None:
        return None

    for path in ("approvals_policy", "args.approvals_policy", "io.approvals"):
        candidate = nested.getter(coder, path)

        if isinstance(candidate, ApprovalsPolicy):
            return candidate

    return None
