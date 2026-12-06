"""Cloud provider CLI handlers: gh, glab, az, gcloud, aws, gsutil."""

from typing import List

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.cloud.common import (
    _effect,
    _has_sequence,
    _last_token,
    _method,
    _repo_route,
    _scan,
    _token_after,
)
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

GH_VALUE_FLAGS = (
    "--repo",
    "--hostname",
    "--method",
    "--input",
    "--jq",
    "--template",
    "--header",
    "--field",
    "--raw-field",
    "--limit",
    "--cache",
    "--branch",
    "--base",
    "--title",
    "--body",
)
GH_SHORT_VALUE_FLAGS = frozenset("RXHfFLbBt")

GLAB_VALUE_FLAGS = (
    "--repo",
    "--hostname",
    "--method",
    "--input",
    "--jq",
    "--output",
    "--fields",
    "--page",
    "--per-page",
    "--limit",
)
GLAB_SHORT_VALUE_FLAGS = frozenset("RXFof")

AZ_VALUE_FLAGS = (
    "--subscription",
    "--resource-group",
    "--name",
    "--id",
    "--output",
    "--query",
    "--organization",
    "--project",
    "--account-name",
    "--account-key",
    "--connection-string",
    "--auth-mode",
    "--vault-name",
    "--location",
)
AZ_SHORT_VALUE_FLAGS = frozenset("gnol")

GCLOUD_VALUE_FLAGS = (
    "--project",
    "--format",
    "--account",
    "--configuration",
    "--verbosity",
    "--filter",
    "--limit",
    "--sort-by",
    "--secret",
    "--location",
)

AWS_VALUE_FLAGS = (
    "--profile",
    "--region",
    "--output",
    "--query",
    "--endpoint-url",
    "--color",
    "--cli-read-timeout",
    "--cli-connect-timeout",
)


@handler("gh")
def gh(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe GitHub repository deletion through ``gh``."""
    args, tokens = _scan(command.argv[1:], GH_VALUE_FLAGS, GH_SHORT_VALUE_FLAGS)

    if _has_sequence(tokens, ("repo", "delete")):
        return [_effect(vocab.REMOTE_REPO_DELETE, command, repo=_last_token(tokens, 2))]

    if tokens and tokens[0] == "api":
        endpoint = _token_after(tokens, "api")
        method = _method(args)

        if method == "delete" and _repo_route(endpoint, "repos"):
            return [_effect(vocab.REMOTE_REPO_DELETE, command, repo=endpoint)]

    return []


@handler("glab")
def glab(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe GitLab project deletion through ``glab``."""
    args, tokens = _scan(command.argv[1:], GLAB_VALUE_FLAGS, GLAB_SHORT_VALUE_FLAGS)

    if _has_sequence(tokens, ("repo", "delete")):
        return [_effect(vocab.REMOTE_REPO_DELETE, command, repo=_last_token(tokens, 2))]

    if tokens and tokens[0] == "api":
        endpoint = _token_after(tokens, "api")
        method = _method(args)

        if method == "delete" and _repo_route(endpoint, "projects"):
            return [_effect(vocab.REMOTE_REPO_DELETE, command, repo=endpoint)]

    return []


@handler("az")
def az(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe Azure project, container, and key-vault deletions."""
    args, tokens = _scan(command.argv[1:], AZ_VALUE_FLAGS, AZ_SHORT_VALUE_FLAGS)

    if _has_sequence(tokens, ("devops", "project", "delete")):
        return [_effect(vocab.REMOTE_REPO_DELETE, command, repo=_last_token(tokens, 3))]

    if _has_sequence(tokens, ("storage", "container", "delete")):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, container=_last_token(tokens, 3))]

    if _has_sequence(tokens, ("keyvault", "secret", "purge")):
        return [_effect(vocab.REMOTE_VAULT_DELETE, command, secret=_last_token(tokens, 3))]

    if _has_sequence(tokens, ("keyvault", "secret", "delete")):
        return [
            _effect(vocab.REMOTE_VAULT_DELETE_RECOVERABLE, command, secret=_last_token(tokens, 3))
        ]

    return []


@handler("gcloud")
def gcloud(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe gcloud secret deletion."""
    args, tokens = _scan(command.argv[1:], GCLOUD_VALUE_FLAGS)

    if _has_sequence(tokens, ("secrets", "delete")) or _has_sequence(
        tokens, ("secrets", "versions", "destroy")
    ):
        return [_effect(vocab.REMOTE_VAULT_DELETE, command, secret=_last_token(tokens, 2))]

    return []


@handler("aws")
def aws(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe S3 bucket removal and Secrets Manager deletion."""
    args, tokens = _scan(command.argv[1:], AWS_VALUE_FLAGS)

    if _has_sequence(tokens, ("s3", "rb")) or _has_sequence(tokens, ("s3api", "delete-bucket")):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, bucket=_last_token(tokens, 2))]

    if _has_sequence(tokens, ("s3", "rm")) and args.has("--recursive"):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, bucket=_last_token(tokens, 2))]

    if _has_sequence(tokens, ("secretsmanager", "delete-secret")):
        kind = vocab.REMOTE_VAULT_DELETE_RECOVERABLE

        if args.has("--force-delete-without-recovery"):
            kind = vocab.REMOTE_VAULT_DELETE

        return [_effect(kind, command, secret=_last_token(tokens, 2))]

    return []


@handler("gsutil")
def gsutil(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe recursive gsutil removal and bucket removal."""
    args, tokens = _scan(command.argv[1:])

    if tokens and tokens[0] == "rb":
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, bucket=_last_token(tokens, 1))]

    if tokens and tokens[0] == "rm" and args.has("-r", "-R"):
        return [_effect(vocab.REMOTE_CLOUD_DELETE, command, target=_last_token(tokens, 1))]

    return []
