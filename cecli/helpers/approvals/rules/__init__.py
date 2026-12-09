"""Rule catalog grouped by the five approval categories."""

from cecli.helpers.approvals.rules import (
    catastrophe,
    chaining,
    compromise,
    containers,
    git,
    remote,
)

RULE_MODULES = (
    catastrophe,
    git,
    remote,
    containers,
    compromise,
    chaining,
)


CATEGORY_PRIORITY = {
    "catastrophe": 0,
    "git": 1,
    "remote": 2,
    "containers": 3,
    "compromise": 4,
}


def evaluate(commands, effects, pipelines, ctx):
    """Run every category module and return findings in priority order."""
    findings = []

    for module in RULE_MODULES:
        findings.extend(module.evaluate(commands, effects, pipelines, ctx))

    findings.sort(key=lambda finding: CATEGORY_PRIORITY.get(finding.category, 99))

    return findings
