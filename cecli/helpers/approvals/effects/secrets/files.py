"""File-based secret read and credential write handlers."""

from typing import List

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.secrets.common import (
    _append_read,
    _append_write,
    _chain,
    _finish,
    _parse,
    _previous_effects,
    _redirect_write_effects,
    _values,
)
from cecli.helpers.approvals.effects.vocabulary import SECRET_READ_KEY
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

READ_COMMANDS = (
    "cat",
    "tac",
    "less",
    "more",
    "head",
    "tail",
    "grep",
    "egrep",
    "fgrep",
    "awk",
    "sed",
    "strings",
    "xxd",
    "od",
    "base64",
    "cut",
    "sort",
    "uniq",
    "tar",
    "zip",
    "cp",
    "date",
)


@_chain(*READ_COMMANDS)
def secret_read_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Emit secret reads for files consumed by common inspection commands."""
    effects = _previous_effects(command, ctx)
    operands = _read_operands(command)

    for text in operands:
        path = paths.resolve_path(text, command.cwd, ctx)
        _append_read(effects, command, path)

    effects.extend(_redirect_write_effects(command, ctx))
    return _finish(effects)


@_chain("tee")
def tee_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Writing through tee to a credential file exposes it as a write target."""
    args = _parse(command.argv[1:], long_value_flags=("--output-error",))
    effects = _previous_effects(command, ctx)

    for text in args.operands:
        path = paths.resolve_path(text, command.cwd, ctx)
        _append_write(effects, command, path)

    effects.extend(_redirect_write_effects(command, ctx))
    return _finish(effects)


@_chain("ln")
def ln_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """A symlink to a credential is an aliased secret read."""
    effects = _previous_effects(command, ctx)
    args = _parse(
        command.argv[1:],
        long_value_flags=("--suffix", "--target-directory"),
        short_value_flags=("-S", "-t"),
    )

    if args.has("-s", "--symbolic") and args.operands:
        path = paths.resolve_path(args.operands[0], command.cwd, ctx)

        if path is not None and (paths.is_credential(path) or paths.is_env_file(path)):
            effects.append(
                Effect(
                    SECRET_READ_KEY,
                    command.name,
                    target=path,
                    attributes={"symlink_alias": True},
                )
            )
    effects.extend(_redirect_write_effects(command, ctx))
    return _finish(effects)


def _read_operands(command: ResolvedCommand) -> List[str]:
    name = command.name
    argv = command.argv[1:]

    if name in {"head", "tail"}:
        args = _parse(
            argv,
            long_value_flags=("--lines", "--bytes", "--sleep-interval", "--pid"),
            short_value_flags=("-n", "-c", "-s"),
        )
        return args.operands

    if name in {"grep", "egrep", "fgrep"}:
        args = _parse(
            argv,
            long_value_flags=(
                "--regexp",
                "--file",
                "--max-count",
                "--after-context",
                "--before-context",
                "--context",
                "--label",
                "--include",
                "--exclude",
                "--exclude-dir",
                "--exclude-from",
                "--directories",
                "--devices",
                "--binary-files",
                "--color",
                "--colour",
            ),
            short_value_flags=("-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D"),
        )

        if args.has("-e", "-f", "--regexp", "--file"):
            return args.operands

        return args.operands[1:]

    if name == "awk":
        args = _parse(
            argv,
            long_value_flags=(
                "--file",
                "--field-separator",
                "--assign",
                "--include",
                "--load",
            ),
            short_value_flags=("-f", "-F", "-v"),
        )

        if args.has("-f", "--file"):
            return args.operands + _values(args, "-f", "--file")

        return args.operands[1:]

    if name == "sed":
        args = _parse(
            argv,
            long_value_flags=("--expression", "--file", "--line-length", "--in-place"),
            short_value_flags=("-e", "-f", "-l"),
        )

        if args.has("-e", "-f", "--expression", "--file"):
            return args.operands + _values(args, "-f", "--file")

        return args.operands[1:]

    if name == "tar":
        args = _parse(
            argv,
            long_value_flags=(
                "--file",
                "--files-from",
                "--directory",
                "--exclude",
                "--exclude-from",
                "--transform",
                "--owner",
                "--group",
                "--mode",
                "--mtime",
                "--newer",
                "--after-date",
                "--to-command",
                "--checkpoint-action",
                "--warning",
                "--blocking-factor",
                "--record-size",
                "--tape-length",
                "--info-script",
                "--new-volume-script",
            ),
            short_value_flags=(
                "-f",
                "-C",
                "-T",
                "-X",
                "-b",
                "-L",
                "-V",
                "-K",
                "-N",
                "-g",
                "-H",
                "-I",
            ),
        )
        files = _values(args, "--files-from", "-T")
        return files + args.operands

    if name == "zip":
        args = _parse(
            argv,
            long_value_flags=("--password", "--exclude", "--include"),
            short_value_flags=("-P", "-x", "-i", "-O", "-t"),
        )
        return args.operands[1:]

    if name == "cp":
        args = _parse(
            argv,
            long_value_flags=("--target-directory", "--suffix"),
            short_value_flags=("-t", "-S"),
        )
        return args.operands

    if name == "date":
        args = _parse(
            argv,
            long_value_flags=("--file", "--reference", "--date", "--set"),
            short_value_flags=("-f", "-r", "-d", "-s"),
        )
        return _values(args, "--file", "-f")

    if name == "less":
        args = _parse(
            argv,
            long_value_flags=("--prompt", "--window", "--shift", "--tabs"),
            short_value_flags=(
                "-p",
                "-x",
                "-z",
                "-b",
                "-h",
                "-j",
                "-k",
                "-o",
                "-O",
                "-P",
                "-t",
                "-T",
            ),
        )
        return args.operands

    if name == "more":
        args = _parse(
            argv,
            long_value_flags=("--lines",),
            short_value_flags=("-n",),
        )
        return args.operands

    if name == "strings":
        args = _parse(
            argv,
            long_value_flags=("--bytes", "--radix", "--encoding", "--target"),
            short_value_flags=("-n", "-t", "-e"),
        )
        return args.operands

    if name == "xxd":
        args = _parse(
            argv,
            long_value_flags=("--cols", "--groupsize", "--len", "--seek", "--offset", "--name"),
            short_value_flags=("-c", "-g", "-l", "-s", "-o", "-n", "-w"),
        )
        return args.operands

    if name == "od":
        args = _parse(
            argv,
            long_value_flags=(
                "--address-radix",
                "--format",
                "--skip-bytes",
                "--read-bytes",
                "--strings",
                "--width",
                "--endian",
            ),
            short_value_flags=("-A", "-t", "-j", "-N", "-s", "-w"),
        )
        return args.operands

    if name == "base64":
        args = _parse(
            argv,
            long_value_flags=("--wrap",),
            short_value_flags=("-w", "-o"),
        )
        return args.operands

    if name == "cut":
        args = _parse(
            argv,
            long_value_flags=(
                "--delimiter",
                "--fields",
                "--characters",
                "--bytes",
                "--output-delimiter",
            ),
            short_value_flags=("-d", "-f", "-c", "-b"),
        )
        return args.operands

    if name == "sort":
        args = _parse(
            argv,
            long_value_flags=(
                "--output",
                "--key",
                "--field-separator",
                "--temporary-directory",
                "--buffer-size",
                "--parallel",
                "--files0-from",
                "--random-source",
            ),
            short_value_flags=("-o", "-k", "-t", "-T", "-S"),
        )
        return args.operands

    if name == "uniq":
        args = _parse(
            argv,
            long_value_flags=(
                "--skip-fields",
                "--skip-chars",
                "--check-chars",
                "--group",
                "--all-repeated",
                "--key",
            ),
            short_value_flags=("-f", "-s", "-w"),
        )
        return args.operands

    return [arg for arg in argv if not arg.startswith("-")]
