"""Approval configuration nested under ``security_config``.

Example::

    security-config:
      allowed-domains: ["github.com"]
      approvals:
        mode: auto
        behavior: block
        categories:
          catastrophe: true
          git: true
          remote: true
          containers: true
          compromise: true

``manual`` asks for every confirmation, ``auto`` auto-approves routine work but
blocks commands in enabled categories (or asks when ``behavior: ask``), and ``yolo``
skips all confirmations and category evaluation.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from cecli.helpers.approvals.verdict import CATEGORIES, ApprovalMode, BlockAction

DEFAULT_CATEGORY_STATE = {name: True for name in CATEGORIES}


@dataclass(frozen=True)
class ApprovalsPolicy:
    """Resolved approval mode and category toggles."""

    mode: ApprovalMode = ApprovalMode.AUTO
    behavior: BlockAction = BlockAction.BLOCK
    categories: Mapping[str, bool] = field(default_factory=lambda: dict(DEFAULT_CATEGORY_STATE))
    explicit: bool = False

    def category_enabled(self, category: str) -> bool:
        return bool(self.categories.get(category, True))

    def enabled_categories(self):
        return {name for name in CATEGORIES if self.category_enabled(name)}

    def auto_confirm(self, approval_type: Optional[str] = None, explicit: bool = False) -> bool:
        """Whether a confirmation prompt can be answered yes automatically."""
        if self.mode is ApprovalMode.YOLO:
            return True

        if self.mode is ApprovalMode.AUTO:
            return not explicit

        return False

    def describe(self) -> str:
        enabled = ",".join(sorted(self.enabled_categories())) or "none"
        return f"mode={self.mode.value}; behavior={self.behavior.value}; categories={enabled}"


def as_mapping(value: Any) -> Mapping[str, Any]:
    """Coerce a JSON string, YAML-loaded dict, or None into a mapping."""
    if value is None or value == "":
        return {}

    if isinstance(value, Mapping):
        return value

    if not isinstance(value, str):
        raise ValueError("security_config must be a mapping or JSON/YAML string")

    text = value.strip()

    if not text:
        return {}

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        try:
            import yaml

            parsed = yaml.safe_load(text)
        except Exception as exc:
            raise ValueError(f"Could not parse security_config: {exc}") from exc

    if parsed is None:
        return {}

    if not isinstance(parsed, Mapping):
        raise ValueError("security_config must be a mapping/object")

    return parsed


def parse_policy(
    security_config: Any = None,
    mode: Optional[str] = None,
    yes_always: Optional[bool] = None,
    yes_always_commands: bool = False,
) -> ApprovalsPolicy:
    """Resolve ``security_config.approvals`` with CLI precedence.

    Precedence: ``--approval-mode`` > ``--yolo``/``--yes-always`` >
    ``security_config.approvals.mode`` > auto.
    """
    security = as_mapping(security_config)
    raw = security.get("approvals") or {}

    if not isinstance(raw, Mapping):
        raise ValueError("security_config.approvals must be a mapping")

    raw_mode = raw.get("mode")
    configured_mode = ApprovalMode.parse(raw_mode, ApprovalMode.AUTO)
    explicit = raw_mode is not None

    if mode:
        configured_mode = ApprovalMode.parse(mode)
        explicit = True
    elif yes_always_commands:
        configured_mode = ApprovalMode.YOLO
        explicit = True
    elif yes_always is True:
        configured_mode = ApprovalMode.AUTO
        explicit = True
    elif yes_always is False:
        configured_mode = ApprovalMode.MANUAL
        explicit = True

    categories = parse_categories(
        raw.get("categories"), DEFAULT_CATEGORY_STATE, "security_config.approvals.categories"
    )

    behavior = BlockAction.parse(raw.get("behavior"), BlockAction.BLOCK)

    return ApprovalsPolicy(
        mode=configured_mode,
        behavior=behavior,
        categories=categories,
        explicit=explicit,
    )


def security_config_with_approvals(raw: Any, policy: ApprovalsPolicy) -> Dict[str, Any]:
    """Return a security config mapping with the policy serialized into it."""
    security = dict(as_mapping(raw))
    security["approvals"] = {
        "mode": policy.mode.value,
        "behavior": policy.behavior.value,
        "categories": dict(policy.categories),
    }

    return security


def parse_categories(
    raw_categories: Any, base_categories: Mapping[str, bool], label: str
) -> Dict[str, bool]:
    """Merge ``raw_categories`` onto ``base_categories``, validating names."""
    raw = raw_categories or {}

    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a mapping")

    categories = dict(base_categories)

    for name, enabled in raw.items():
        if name not in CATEGORIES:
            raise ValueError(
                f"Unknown approval category {name!r}; expected one of " f"{', '.join(CATEGORIES)}"
            )

        categories[name] = bool(enabled)

    return categories
