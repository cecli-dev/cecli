"""Vault, backup, and infrastructure-as-code CLI handlers."""

from typing import List

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.cloud.common import (
    _destroy_effects,
    _effect,
    _has_sequence,
    _last_token,
    _scan,
)
from cecli.helpers.approvals.effects.containers import kubectl_effects
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

VAULT_VALUE_FLAGS = (
    "--address",
    "-address",
    "--namespace",
    "-namespace",
    "--token",
    "-token",
    "--format",
    "-format",
    "--field",
    "-field",
    "--mount",
    "-mount",
)

OP_VALUE_FLAGS = (
    "--account",
    "--vault",
    "--format",
    "--fields",
    "--session",
    "--cache",
    "--tags",
)

BORG_VALUE_FLAGS = (
    "--repo",
    "--encryption",
    "--storage-quota",
    "--remote-path",
    "--umask",
)

RESTIC_VALUE_FLAGS = (
    "--repo",
    "--password-file",
    "--host",
    "--tag",
    "--keep-last",
    "--keep-hourly",
    "--keep-daily",
    "--keep-weekly",
    "--keep-monthly",
    "--keep-yearly",
    "--keep-within",
    "--keep-within-hourly",
    "--group-by",
    "--path",
)
RESTIC_SHORT_VALUE_FLAGS = frozenset("rp")

VELERO_VALUE_FLAGS = (
    "--namespace",
    "--kubeconfig",
    "--context",
    "--selector",
    "--include-namespaces",
    "--exclude-namespaces",
    "--storage-location",
    "--snapshot-location",
    "--ttl",
)
VELERO_SHORT_VALUE_FLAGS = frozenset("nl")

KOPIA_VALUE_FLAGS = (
    "--config-file",
    "--password",
    "--log-level",
    "--server",
    "--remote",
)

TERRAFORM_VALUE_FLAGS = (
    "-var",
    "--var",
    "-var-file",
    "--var-file",
    "-target",
    "--target",
    "-chdir",
    "--chdir",
    "-state",
    "--state",
    "-backend-config",
    "--backend-config",
    "-lock-timeout",
    "--lock-timeout",
    "-parallelism",
    "--parallelism",
    "-out",
    "--out",
    "-replace",
    "--replace",
)

PULUMI_VALUE_FLAGS = (
    "--stack",
    "--cwd",
    "--config-file",
    "--project",
    "--parallel",
    "--message",
    "--policy-pack",
    "--policy-pack-config",
)
PULUMI_SHORT_VALUE_FLAGS = frozenset("sCpjm")


@handler("vault")
def vault(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe Vault KV destruction and soft deletion."""
    args, tokens = _scan(command.argv[1:], VAULT_VALUE_FLAGS)

    if not tokens or tokens[0] != "kv":
        return []

    if "destroy" in tokens:
        return [_effect(vocab.REMOTE_VAULT_DELETE, command, secret=_last_token(tokens, 2))]

    if "metadata" in tokens and "delete" in tokens:
        return [_effect(vocab.REMOTE_VAULT_DELETE, command, secret=_last_token(tokens, 3))]

    if "delete" in tokens:
        return [
            _effect(vocab.REMOTE_VAULT_DELETE_RECOVERABLE, command, secret=_last_token(tokens, 2))
        ]

    return []


@handler("op")
def op(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe 1Password item deletion, recoverable when archived."""
    args, tokens = _scan(command.argv[1:], OP_VALUE_FLAGS)

    if _has_sequence(tokens, ("item", "delete")) or _has_sequence(tokens, ("document", "delete")):
        kind = vocab.REMOTE_VAULT_DELETE

        if args.has("--archive"):
            kind = vocab.REMOTE_VAULT_DELETE_RECOVERABLE

        return [_effect(kind, command, item=_last_token(tokens, 2))]

    return []


@handler("borg")
def borg(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe borg archive and repository deletion."""
    args, tokens = _scan(command.argv[1:], BORG_VALUE_FLAGS)

    if tokens and tokens[0] in {"delete", "repo-delete"}:
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, repo=_last_token(tokens, 1))]

    return []


@handler("restic")
def restic(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe restic forget with all snapshots forcibly removed."""
    args, tokens = _scan(command.argv[1:], RESTIC_VALUE_FLAGS, RESTIC_SHORT_VALUE_FLAGS)

    if tokens and tokens[0] == "forget" and args.has("--unsafe-allow-remove-all"):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, repo=_last_token(tokens, 1))]

    return []


@handler("velero")
def velero(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe backup deletion through Velero."""
    args, tokens = _scan(command.argv[1:], VELERO_VALUE_FLAGS, VELERO_SHORT_VALUE_FLAGS)

    if _has_sequence(tokens, ("backup", "delete")):
        return [
            _effect(
                vocab.REMOTE_CLOUD_DELETE,
                command,
                backup=_last_token(tokens, 2),
                all=args.has("--all"),
            )
        ]

    return []


@handler("kopia")
def kopia(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe kopia snapshot deletion that removes repository data."""
    args, tokens = _scan(command.argv[1:], KOPIA_VALUE_FLAGS)

    if _has_sequence(tokens, ("snapshot", "delete")) and args.has("--delete"):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, snapshot=_last_token(tokens, 2))]

    return []


@handler("terraform")
def terraform(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe terraform destroy plans."""
    args, tokens = _scan(command.argv[1:], TERRAFORM_VALUE_FLAGS)

    return _destroy_effects(command, args, tokens)


@handler("tofu")
def tofu(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe OpenTofu destroy plans."""
    args, tokens = _scan(command.argv[1:], TERRAFORM_VALUE_FLAGS)

    return _destroy_effects(command, args, tokens)


@handler("pulumi")
def pulumi(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe Pulumi stack destruction and removal."""
    args, tokens = _scan(command.argv[1:], PULUMI_VALUE_FLAGS, PULUMI_SHORT_VALUE_FLAGS)

    if tokens and tokens[0] == "destroy":
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, stack=_last_token(tokens, 1))]

    if _has_sequence(tokens, ("stack", "rm")) or _has_sequence(tokens, ("stack", "remove")):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, stack=_last_token(tokens, 2))]

    return []


handler("kubectl")(kubectl_effects)
