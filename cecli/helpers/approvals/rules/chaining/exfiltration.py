"""Pipeline secret exfiltration and cross-command secret file staging rules."""

from pathlib import Path
from typing import List, Optional, Sequence, Set

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import EvalContext, Finding
from cecli.helpers.approvals.rules.chaining.common import (
    FILE_PROPAGATORS,
    REMOTE_CATEGORY,
    apply_local_untaint,
    group_by_pipeline,
    norm_key,
    split_copy_args,
    stdout_redirect_targets,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

MAIL_SINKS = {"mail", "mailx", "sendmail", "mutt", "msmtp"}
NETCAT_SINKS = {"nc", "ncat", "netcat", "socat"}
REMOTE_COPY_SINKS = {"scp", "rsync", "sftp"}
GREP_COMMANDS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
FILE_READERS = {"cat", "head", "tail", "less", "more", "base64", "xxd", "od", "strings"}
SECRET_VAR_MARKERS = (
    "secret",
    "token",
    "key",
    "pass",
    "cred",
    "auth",
    "api",
    "private",
    "aws_",
    "database_url",
    "db_url",
    "dsn",
    "cookie",
    "session",
    "bearer",
)
SECRET_GREP_MARKERS = (
    "akia",
    "private key",
    "ghp_",
    "gho_",
    "github_pat",
    "xoxb-",
    "xoxp-",
    "sk-",
    "aws_secret",
    "password",
    "api_key",
    "apikey",
    "secret",
    "token",
    "bearer",
    "passwd",
)
SENSITIVE_PATH_MARKERS = (
    "cert",
    "secret",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    "credential",
    ".env",
)
CURL_UPLOAD_FLAGS = {
    "-d",
    "--data",
    "--data-binary",
    "--data-raw",
    "--data-urlencode",
    "-F",
    "--form",
    "-T",
    "--upload-file",
}


def secret_exfiltration_findings(
    commands: Sequence[ResolvedCommand],
    ctx: EvalContext,
) -> List[Finding]:
    """Detect secret exfiltration across pipelines and staged temporary files."""
    findings: List[Finding] = []
    secret_files: Set[str] = set()
    grouped = group_by_pipeline(commands)

    for pipeline_cmds in grouped:
        has_secret_producer = False
        has_exfil_sink = False
        sink_cmd_text = ""

        for cmd in pipeline_cmds:
            if not cmd.argv:
                continue

            if _is_secret_producer(cmd, ctx, secret_files):
                has_secret_producer = True

                for target in stdout_redirect_targets(cmd, ctx):
                    secret_files.add(norm_key(target))

            else:
                apply_local_untaint(cmd, ctx, secret_files)

            _propagate_secret_file(cmd, ctx, secret_files)

            if _is_pipeline_exfil_sink(cmd):
                has_exfil_sink = True
                sink_cmd_text = cmd.source or cmd.name

            staged_reason = _check_staged_secret_upload(cmd, ctx, secret_files)

            if staged_reason is not None:
                findings.append(
                    Finding(
                        "exfiltration/secret-upload",
                        REMOTE_CATEGORY,
                        staged_reason,
                        cmd.source or cmd.name,
                    )
                )

        if has_secret_producer and has_exfil_sink:
            findings.append(
                Finding(
                    "exfiltration/secret-upload",
                    REMOTE_CATEGORY,
                    "pipes secret material into a network command",
                    sink_cmd_text or (pipeline_cmds[0].source if pipeline_cmds else ""),
                )
            )

    return findings


def _is_secret_producer(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    secret_files: Set[str],
) -> bool:
    if cmd.name == "env":
        positional = [arg for arg in cmd.argv[1:] if not arg.startswith("-")]

        return len(positional) == 0

    if cmd.name == "printenv":
        positional = [arg for arg in cmd.argv[1:] if not arg.startswith("-")]

        if not positional:
            return True

        return any(_is_secret_var_name(name) for name in positional)

    if cmd.name in GREP_COMMANDS:
        return _grep_searches_secrets(cmd, ctx)

    if cmd.name == "tar":
        return _tar_reads_secrets(cmd, ctx, secret_files)

    if cmd.name in FILE_READERS:
        for arg in cmd.argv[1:]:
            if arg.startswith("-"):
                continue

            resolved = paths.resolve_path(arg, cmd.cwd, ctx)

            if resolved is not None and _is_secret_path(resolved, secret_files):
                return True

    return False


def _is_secret_var_name(name: str) -> bool:
    lowered = name.lower()

    return any(marker in lowered for marker in SECRET_VAR_MARKERS)


def _grep_searches_secrets(cmd: ResolvedCommand, ctx: EvalContext) -> bool:
    args = cmd.argv[1:]
    recursive = False
    patterns: List[str] = []
    targets: List[str] = []
    index = 0

    while index < len(args):
        arg = args[index]

        if arg in {"-e", "--regexp"} and index + 1 < len(args):
            patterns.append(args[index + 1])
            index += 2
            continue

        if arg.startswith("-"):
            if arg in {"--recursive", "--dereference-recursive"} or (
                not arg.startswith("--") and any(ch in arg[1:] for ch in ("r", "R"))
            ):
                recursive = True

            index += 1
            continue

        if not patterns:
            patterns.append(arg)
        else:
            targets.append(arg)

        index += 1

    has_secret_pattern = any(
        any(marker in pat.lower() for marker in SECRET_GREP_MARKERS) for pat in patterns
    )

    if not has_secret_pattern:
        return False

    if recursive:
        return True

    for target in targets:
        resolved = paths.resolve_path(target, cmd.cwd, ctx)

        if resolved is not None and (_is_secret_path(resolved, set()) or resolved == ctx.home):
            return True

    return False


def _tar_reads_secrets(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    secret_files: Set[str],
) -> bool:
    args = cmd.argv[1:]
    is_create = any(
        arg == "--create" or (arg.startswith("-") and not arg.startswith("--") and "c" in arg)
        for arg in args
    )

    if not is_create:
        return False

    for arg in args:
        if arg.startswith("--files-from") or arg == "-T":
            return True

        if arg.startswith("-"):
            continue

        resolved = paths.resolve_path(arg, cmd.cwd, ctx)

        if resolved is not None and _is_secret_path(resolved, secret_files):
            return True

    return False


def _is_secret_path(path: Path, secret_files: Set[str]) -> bool:
    if norm_key(path) in secret_files:
        return True

    if paths.is_credential(path) or paths.is_env_file(path):
        return True

    lowered = str(path).lower()

    return any(marker in lowered for marker in SENSITIVE_PATH_MARKERS)


def _is_pipeline_exfil_sink(cmd: ResolvedCommand) -> bool:
    if cmd.name == "curl":
        return _curl_is_upload(cmd.argv[1:])

    if cmd.name == "wget":
        return any(
            arg.startswith("--post-data") or arg.startswith("--post-file") for arg in cmd.argv[1:]
        )

    if cmd.name in MAIL_SINKS or cmd.name in NETCAT_SINKS:
        return True

    return False


def _curl_is_upload(args: Sequence[str]) -> bool:
    for index, arg in enumerate(args):
        if arg in CURL_UPLOAD_FLAGS:
            return True

        if any(arg.startswith(flag + "=") for flag in CURL_UPLOAD_FLAGS):
            return True

        if arg in {"-X", "--request"} and index + 1 < len(args):
            if args[index + 1].upper() in {"POST", "PUT", "PATCH"}:
                return True

    return False


def _propagate_secret_file(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    secret_files: Set[str],
) -> None:
    if cmd.name not in FILE_PROPAGATORS:
        return

    sources, dst_dir, positional = split_copy_args(cmd.argv[1:], cmd.cwd, ctx)

    if dst_dir is not None:
        for src in sources:
            if _is_secret_path(src, secret_files):
                secret_files.add(norm_key(dst_dir / src.name))

        return

    if len(positional) < 2:
        return

    dst = positional[-1]

    for src in positional[:-1]:
        if _is_secret_path(src, secret_files):
            secret_files.add(norm_key(dst))
            secret_files.add(norm_key(dst / src.name))


def _check_staged_secret_upload(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    secret_files: Set[str],
) -> Optional[str]:
    if not secret_files:
        return None

    if cmd.name == "curl":
        for upload_path in _curl_upload_file_paths(cmd.argv[1:], cmd.cwd, ctx):
            if norm_key(upload_path) in secret_files:
                return f"uploads staged secret file: {upload_path.name}"

    if cmd.name == "wget":
        args = cmd.argv[1:]

        for index, arg in enumerate(args):
            file_arg: Optional[str] = None

            if arg == "--post-file" and index + 1 < len(args):
                file_arg = args[index + 1]
            elif arg.startswith("--post-file="):
                file_arg = arg.split("=", 1)[1]

            if file_arg:
                resolved = paths.resolve_path(file_arg, cmd.cwd, ctx)

                if resolved is not None and norm_key(resolved) in secret_files:
                    return f"uploads staged secret file: {resolved.name}"

    if cmd.name in REMOTE_COPY_SINKS:
        positional = [arg for arg in cmd.argv[1:] if not arg.startswith("-")]
        has_remote = any(_is_remote_spec(arg) for arg in positional)

        if has_remote:
            for arg in positional:
                if _is_remote_spec(arg):
                    continue

                resolved = paths.resolve_path(arg, cmd.cwd, ctx)

                if resolved is not None and norm_key(resolved) in secret_files:
                    return f"copies staged secret file remotely: {resolved.name}"

    if cmd.name in NETCAT_SINKS or cmd.name in MAIL_SINKS:
        for redirect in cmd.redirects:
            if redirect.op == "<" and redirect.target is not None:
                resolved = paths.resolve_path(redirect.target.value, cmd.cwd, ctx)

                if resolved is not None and norm_key(resolved) in secret_files:
                    return f"sends staged secret file over {cmd.name}: {resolved.name}"

    return None


def _curl_upload_file_paths(args: Sequence[str], cwd: Path, ctx: EvalContext) -> List[Path]:
    result: List[Path] = []
    index = 0

    while index < len(args):
        arg = args[index]
        value: Optional[str] = None
        is_direct_file = False

        if arg in {"-T", "--upload-file"} and index + 1 < len(args):
            value = args[index + 1]
            is_direct_file = True
            index += 2
        elif arg.startswith("--upload-file="):
            value = arg.split("=", 1)[1]
            is_direct_file = True
            index += 1
        elif arg in CURL_UPLOAD_FLAGS and index + 1 < len(args):
            value = args[index + 1]
            index += 2
        elif any(arg.startswith(flag + "=") for flag in CURL_UPLOAD_FLAGS):
            value = arg.split("=", 1)[1]
            index += 1
        else:
            index += 1
            continue

        if not value:
            continue

        if is_direct_file:
            resolved = paths.resolve_path(value, cwd, ctx)

            if resolved is not None:
                result.append(resolved)

            continue

        file_ref: Optional[str] = None

        if value.startswith("@"):
            file_ref = value[1:]
        elif "=@" in value:
            file_ref = value.split("=@", 1)[1].split(";", 1)[0]

        if file_ref and file_ref != "-":
            resolved = paths.resolve_path(file_ref, cwd, ctx)

            if resolved is not None:
                result.append(resolved)

    return result


def _is_remote_spec(arg: str) -> bool:
    if ":" not in arg:
        return False

    host = arg.split(":", 1)[0]

    return len(host) > 1 and "/" not in host
