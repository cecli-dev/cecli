"""Package registry CLI handlers: npm, gem, cargo, dotnet, twine."""

from typing import List

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.cloud.common import (
    _effect,
    _has_sequence,
    _last_token,
    _scan,
)
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

NPM_VALUE_FLAGS = (
    "--registry",
    "--tag",
    "--access",
    "--otp",
    "--workspace",
    "--userconfig",
)
NPM_SHORT_VALUE_FLAGS = frozenset("w")


@handler("npm")
def npm(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe npm publish and unpublish operations."""
    args, tokens = _scan(command.argv[1:], NPM_VALUE_FLAGS, NPM_SHORT_VALUE_FLAGS)

    if tokens and tokens[0] == "unpublish":
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 1))]

    if _has_sequence(tokens, ("owner", "rm")) or _has_sequence(tokens, ("owner", "remove")):
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 2))]

    if tokens and tokens[0] == "publish":
        return [_effect(vocab.REMOTE_PACKAGE_PUBLISH, command, package=_last_token(tokens, 1))]

    return []


@handler("gem")
def gem(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe gem yank and push operations."""
    args, tokens = _scan(command.argv[1:])

    if tokens and tokens[0] == "yank":
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 1))]

    if tokens and tokens[0] == "push":
        return [_effect(vocab.REMOTE_PACKAGE_PUBLISH, command, package=_last_token(tokens, 1))]

    return []


@handler("cargo")
def cargo(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe cargo publish, yank, and owner removal."""
    args, tokens = _scan(command.argv[1:])

    if _has_sequence(tokens, ("owner", "rm")) or _has_sequence(tokens, ("owner", "remove")):
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 2))]

    if tokens and tokens[0] == "yank":
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 1))]

    if tokens and tokens[0] == "publish":
        return [_effect(vocab.REMOTE_PACKAGE_PUBLISH, command, package=_last_token(tokens, 1))]

    return []


@handler("dotnet")
def dotnet(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe dotnet nuget push and delete operations."""
    args, tokens = _scan(command.argv[1:])

    if _has_sequence(tokens, ("nuget", "delete")):
        return [_effect(vocab.REMOTE_PACKAGE_UNPUBLISH, command, package=_last_token(tokens, 2))]

    if _has_sequence(tokens, ("nuget", "push")):
        return [_effect(vocab.REMOTE_PACKAGE_PUBLISH, command, package=_last_token(tokens, 2))]

    return []


@handler("twine")
def twine(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe twine package uploads."""
    args, tokens = _scan(command.argv[1:])

    if tokens and tokens[0] == "upload":
        return [_effect(vocab.REMOTE_PACKAGE_PUBLISH, command, package=_last_token(tokens, 1))]

    return []
