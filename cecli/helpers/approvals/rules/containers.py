"""Container and cluster destruction."""

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Finding

CATEGORY = "containers"


def evaluate(commands, effects, pipelines, ctx):
    findings = []

    for effect in effects:
        if effect.kind == v.CONTAINER_PRUNE:
            findings.append(_finding("infrastructure/container-prune", effect))
        elif effect.kind == v.CONTAINER_VOLUME_PRUNE:
            findings.append(_finding("infrastructure/container-volume-prune", effect))
        elif effect.kind == v.CONTAINER_CLUSTER_DELETE:
            findings.append(_finding("infrastructure/cluster-delete", effect))

    return findings


def _finding(rule, effect):
    return Finding(rule, CATEGORY, f"prunes container state: {effect.command}", effect.command)
