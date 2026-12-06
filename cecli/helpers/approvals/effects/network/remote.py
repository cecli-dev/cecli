"""Remote transfer and shell handlers: scp, sftp, ssh, rsync."""

from typing import List

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.flags import ParsedArgs
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.network.common import (
    _effect,
    _parse,
    _remote_host,
    _remote_operand,
)
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

try:
    from cecli.helpers.approvals.effects import filesystem as _filesystem
except ImportError:  # pragma: no cover - filesystem package is part of effects
    _filesystem = None


TRANSFER_LONG_VALUE_FLAGS = (
    "--port",
    "--identity",
    "--identity-file",
    "--config",
    "--option",
    "--cipher",
    "--limit",
    "--ssh-option",
    "--jump",
    "--controlpath",
    "--buffer",
    "--batchfile",
    "--subsystem",
    "--num-requests",
)
SCP_SHORT_VALUE_FLAGS = frozenset("DFiJlPoS")
SFTP_SHORT_VALUE_FLAGS = frozenset("BbDFiJlPoPRSs")

SSH_LONG_VALUE_FLAGS = (
    "--port",
    "--identity",
    "--config",
    "--option",
    "--jump",
    "--login",
    "--controlpath",
    "--local-forward",
    "--remote-forward",
    "--dynamic-forward",
)
SSH_SHORT_VALUE_FLAGS = frozenset("BbcDEeFIiJLl mOopQRSWw".replace(" ", ""))

RSYNC_LONG_VALUE_FLAGS = (
    "--rsh",
    "--rsync-path",
    "--exclude",
    "--include",
    "--filter",
    "--exclude-from",
    "--include-from",
    "--files-from",
    "--chmod",
    "--chown",
    "--bwlimit",
    "--port",
    "--password-file",
    "--temp-dir",
    "--partial-dir",
    "--backup-dir",
    "--suffix",
    "--log-file",
    "--out-format",
    "--timeout",
    "--max-size",
    "--min-size",
    "--compress-level",
    "--checksum-choice",
    "--block-size",
    "--remote-option",
    "--usermap",
    "--groupmap",
)
RSYNC_SHORT_VALUE_FLAGS = frozenset("eBfMT")


@handler("scp")
def scp(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe an scp transfer direction from its local/remote operands."""
    args = _parse(command.argv[1:], TRANSFER_LONG_VALUE_FLAGS, SCP_SHORT_VALUE_FLAGS)

    return _transfer_effects(command, args)


@handler("sftp")
def sftp(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe an sftp transfer direction or plain connection."""
    args = _parse(command.argv[1:], TRANSFER_LONG_VALUE_FLAGS, SFTP_SHORT_VALUE_FLAGS)

    return _transfer_effects(command, args)


@handler("ssh")
def ssh(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe an ssh connection and its remote command."""
    args = _parse(command.argv[1:], SSH_LONG_VALUE_FLAGS, SSH_SHORT_VALUE_FLAGS)

    if not args.operands:
        return []

    host = args.operands[0]
    remote_command = " ".join(args.operands[1:])
    attributes = {"host": host}

    if remote_command:
        attributes["remote_command"] = remote_command

    user, _, hostname = host.partition("@")

    if user and hostname:
        attributes["user"] = user
        attributes["host"] = hostname

    return [_effect(vocab.NETWORK_REQUEST, command, **attributes)]


@handler("rsync")
def rsync(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe local copies plus a remote upload/download for rsync."""
    effects = list(_filesystem.rsync(command, ctx)) if _filesystem is not None else []
    args = _parse(command.argv[1:], RSYNC_LONG_VALUE_FLAGS, RSYNC_SHORT_VALUE_FLAGS)
    operands = args.operands
    remotes = [operand for operand in operands if _remote_operand(operand)]

    if not remotes:
        return effects

    recursive = args.has("-r", "--recursive", "-a", "--archive")

    if len(operands) < 2:
        effects.append(
            _effect(
                vocab.NETWORK_REQUEST,
                command,
                host=_remote_host(remotes[0]),
                remote=remotes[0],
            )
        )
        return effects

    source, destination = operands[0], operands[-1]
    source_remote = _remote_operand(source)
    destination_remote = _remote_operand(destination)

    if destination_remote and not source_remote:
        effects.append(
            _effect(
                vocab.NETWORK_UPLOAD,
                command,
                local_path=source,
                remote=destination,
                recursive=recursive,
            )
        )
        return effects

    if source_remote and not destination_remote:
        effects.append(
            _effect(
                vocab.NETWORK_DOWNLOAD,
                command,
                local_path=destination,
                remote=source,
                recursive=recursive,
            )
        )
        return effects

    effects.append(
        _effect(
            vocab.NETWORK_REQUEST,
            command,
            host=_remote_host(destination),
            remote=destination,
        )
    )

    return effects


def _transfer_effects(command: ResolvedCommand, args: ParsedArgs) -> List[Effect]:
    """Map scp/sftp operands to an upload, download, or plain request."""
    operands = args.operands

    if not operands:
        return []

    recursive = args.has("-r", "-R", "--recursive")

    if len(operands) == 1:
        remote = _remote_operand(operands[0])

        if remote:
            return [
                _effect(
                    vocab.NETWORK_REQUEST,
                    command,
                    host=_remote_host(remote),
                    remote=remote,
                )
            ]

        if "@" in operands[0] or "." in operands[0] or operands[0] == "localhost":
            return [_effect(vocab.NETWORK_REQUEST, command, host=operands[0])]

        return []

    source, destination = operands[0], operands[-1]
    source_remote = _remote_operand(source)
    destination_remote = _remote_operand(destination)

    if destination_remote and not source_remote:
        local_path = next(
            (operand for operand in operands[:-1] if not _remote_operand(operand)), source
        )
        return [
            _effect(
                vocab.NETWORK_UPLOAD,
                command,
                local_path=local_path,
                remote=destination,
                recursive=recursive,
            )
        ]

    if source_remote and not destination_remote:
        return [
            _effect(
                vocab.NETWORK_DOWNLOAD,
                command,
                local_path=destination,
                remote=source,
                recursive=recursive,
            )
        ]

    if source_remote and destination_remote:
        return [
            _effect(
                vocab.NETWORK_REQUEST,
                command,
                host=_remote_host(destination),
                remote=destination,
            )
        ]

    return []
