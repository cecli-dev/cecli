"""Cross-command remote payload download, taint propagation, and execution rules."""

import os
import re
from pathlib import Path
from typing import List, Optional, Sequence, Set
from urllib.parse import urlparse

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import EvalContext, Finding
from cecli.helpers.approvals.rules.chaining.archives import (
    archive_stem_from_name,
    propagate_archive_taint,
    tar_extract_dir,
    tar_is_extract,
    unzip_extract_dir,
    unzip_is_list,
)
from cecli.helpers.approvals.rules.chaining.common import (
    COMPROMISE_CATEGORY,
    FILE_PROPAGATORS,
    apply_local_untaint,
    group_by_pipeline,
    is_path_tainted,
    norm_key,
    python_inline_code,
    split_copy_args,
    stdout_redirect_targets,
)
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

DOWNLOAD_COMMANDS = {"curl", "wget", "fetch", "http", "httpie", "aria2c", "axel"}
DB_INTERPRETERS = {"psql", "sqlite3", "mysql", "mariadb", "mongosh", "redis-cli"}
SHELL_INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "fish", "source", "."}
SCRIPT_INTERPRETERS = {
    "python",
    "python2",
    "python3",
    "node",
    "deno",
    "bun",
    "perl",
    "ruby",
    "php",
    "lua",
    "pwsh",
    "powershell",
}
EXEC_INTERPRETERS = SHELL_INTERPRETERS | SCRIPT_INTERPRETERS
PKG_MANAGERS = {"npm", "yarn", "pnpm", "bun"}
PKG_EXEC_SUBCOMMANDS = {"install", "i", "ci", "run", "start", "build"}
PYTHON_DOWNLOAD_RE = re.compile(
    r"(?:urllib\.request\.urlretrieve|urllib\.request\.urlopen|requests\.get|httpx\.get)",
    re.IGNORECASE,
)
PYTHON_EXEC_RE = re.compile(
    r"(?:os\.system|os\.popen|subprocess\.(?:run|call|Popen|check_call|check_output)|\bexec\s*\(|\beval\s*\()",
)
PYTHON_URLRETRIEVE_RE = re.compile(
    r"urlretrieve\s*\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]",
)


def remote_payload_findings(
    commands: Sequence[ResolvedCommand],
    ctx: EvalContext,
) -> List[Finding]:
    """Track remote downloads across commands and flag execution of tainted paths."""
    findings: List[Finding] = []
    tainted_files: Set[str] = set()
    tainted_dirs: Set[str] = set()
    grouped = group_by_pipeline(commands)

    for pipeline_cmds in grouped:
        pipeline_remote = False
        pipeline_urls: List[str] = []

        for cmd in pipeline_cmds:
            if not cmd.argv:
                continue

            if _is_python_download_and_exec(cmd):
                findings.append(
                    Finding(
                        "untrusted-code/remote-script-run",
                        COMPROMISE_CATEGORY,
                        "downloads and executes remote code via python",
                        cmd.source or cmd.name,
                    )
                )
                continue

            if _is_remote_download(cmd):
                pipeline_remote = True
                pipeline_urls.extend(_extract_urls(cmd.argv[1:]))

                for target in _extract_download_targets(cmd, ctx):
                    tainted_files.add(norm_key(target))

                continue

            if _python_urlretrieve_target(cmd, ctx) is not None:
                target = _python_urlretrieve_target(cmd, ctx)

                if target is not None:
                    tainted_files.add(norm_key(target))

                continue

            if pipeline_remote:
                if cmd.name in DB_INTERPRETERS:
                    findings.append(
                        Finding(
                            "untrusted-code/remote-script-run",
                            COMPROMISE_CATEGORY,
                            f"pipes a remote download into {cmd.name}",
                            cmd.source or cmd.name,
                        )
                    )
                    continue

                if cmd.name == "tee":
                    for target in _extract_tee_targets(cmd, ctx):
                        tainted_files.add(norm_key(target))

                    continue

                if cmd.name == "tar" and tar_is_extract(cmd.argv[1:]):
                    extract_dir = tar_extract_dir(cmd.argv[1:], cmd.cwd, ctx)
                    tainted_dirs.add(norm_key(extract_dir))

                    for url in pipeline_urls:
                        stem = _url_archive_stem(url)

                        if stem:
                            tainted_dirs.add(norm_key(extract_dir / stem))

                    continue

                if cmd.name in {"unzip", "bsdtar", "7z", "7za"} and not unzip_is_list(cmd.argv[1:]):
                    extract_dir = unzip_extract_dir(cmd.argv[1:], cmd.cwd, ctx)
                    tainted_dirs.add(norm_key(extract_dir))
                    continue

            apply_local_untaint(cmd, ctx, tainted_files)

            if _propagate_file_taint(cmd, ctx, tainted_files, tainted_dirs):
                continue

            if propagate_archive_taint(cmd, ctx, tainted_files, tainted_dirs):
                continue

            sink_reason = _check_remote_sink(cmd, ctx, tainted_files, tainted_dirs)

            if sink_reason is not None:
                findings.append(
                    Finding(
                        "untrusted-code/remote-script-run",
                        COMPROMISE_CATEGORY,
                        sink_reason,
                        cmd.source or cmd.name,
                    )
                )

    return findings


def _is_remote_download(cmd: ResolvedCommand) -> bool:
    if cmd.name not in DOWNLOAD_COMMANDS:
        return False

    args = cmd.argv[1:]

    if any(arg in {"--version", "-V", "--help", "-h"} for arg in args):
        return False

    urls = _extract_urls(args)

    if urls and all(url.lower().startswith("file://") for url in urls):
        return False

    return True


def _extract_urls(args: Sequence[str]) -> List[str]:
    urls: List[str] = []

    for arg in args:
        if arg.startswith("-"):
            continue

        if "://" in arg or "." in arg:
            urls.append(arg)

    return urls


def _extract_download_targets(cmd: ResolvedCommand, ctx: EvalContext) -> List[Path]:
    targets: List[Path] = list(stdout_redirect_targets(cmd, ctx))
    args = cmd.argv[1:]

    if cmd.name == "curl":
        index = 0
        remote_name = False

        while index < len(args):
            arg = args[index]

            if arg in {"-o", "--output"} and index + 1 < len(args):
                resolved = paths.resolve_path(args[index + 1], cmd.cwd, ctx)

                if resolved is not None and args[index + 1] != "-":
                    targets.append(resolved)

                index += 2
                continue

            if arg.startswith("--output="):
                value = arg.split("=", 1)[1]
                resolved = paths.resolve_path(value, cmd.cwd, ctx)

                if resolved is not None and value != "-":
                    targets.append(resolved)

                index += 1
                continue

            if arg in {"-O", "--remote-name", "--remote-name-all"}:
                remote_name = True
                index += 1
                continue

            if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
                flags = arg[1:]

                if "o" in flags:
                    pos = flags.index("o")
                    rest = flags[pos + 1 :]

                    if rest:
                        resolved = paths.resolve_path(rest, cmd.cwd, ctx)

                        if resolved is not None and rest != "-":
                            targets.append(resolved)

                        index += 1
                        continue

                    if index + 1 < len(args):
                        resolved = paths.resolve_path(args[index + 1], cmd.cwd, ctx)

                        if resolved is not None and args[index + 1] != "-":
                            targets.append(resolved)

                        index += 2
                        continue

                if "O" in flags:
                    remote_name = True

            index += 1

        if remote_name:
            for url in _extract_urls(args):
                basename = _url_basename(url)

                if basename:
                    targets.append(Path(os.path.normpath(str(cmd.cwd / basename))))

    elif cmd.name == "wget":
        output_file: Optional[str] = None
        prefix_dir: Optional[Path] = None
        index = 0

        while index < len(args):
            arg = args[index]

            if arg in {"-O", "--output-document"} and index + 1 < len(args):
                output_file = args[index + 1]
                index += 2
                continue

            if arg.startswith("--output-document="):
                output_file = arg.split("=", 1)[1]
                index += 1
                continue

            if arg in {"-P", "--directory-prefix"} and index + 1 < len(args):
                prefix_dir = paths.resolve_path(args[index + 1], cmd.cwd, ctx)
                index += 2
                continue

            if arg.startswith("--directory-prefix="):
                prefix_dir = paths.resolve_path(arg.split("=", 1)[1], cmd.cwd, ctx)
                index += 1
                continue

            index += 1

        if output_file is not None:
            if output_file != "-":
                resolved = paths.resolve_path(output_file, cmd.cwd, ctx)

                if resolved is not None:
                    targets.append(resolved)

        else:
            base_dir = prefix_dir or cmd.cwd

            for url in _extract_urls(args):
                basename = _url_basename(url)

                if basename:
                    targets.append(Path(os.path.normpath(str(base_dir / basename))))

    return targets


def _url_basename(url: str) -> Optional[str]:
    parsed = urlparse(url)
    path_text = parsed.path or url
    name = path_text.rstrip("/").rsplit("/", 1)[-1]

    if not name or name in {".", ".."}:
        return None

    return name


def _url_archive_stem(url: str) -> Optional[str]:
    name = _url_basename(url)

    if not name:
        return None

    return archive_stem_from_name(name)


def _extract_tee_targets(cmd: ResolvedCommand, ctx: EvalContext) -> List[Path]:
    targets = list(stdout_redirect_targets(cmd, ctx))

    for arg in cmd.argv[1:]:
        if arg.startswith("-"):
            continue

        resolved = paths.resolve_path(arg, cmd.cwd, ctx)

        if resolved is not None:
            targets.append(resolved)

    return targets


def _is_python_download_and_exec(cmd: ResolvedCommand) -> bool:
    code = python_inline_code(cmd)

    if not code:
        return False

    return bool(PYTHON_DOWNLOAD_RE.search(code) and PYTHON_EXEC_RE.search(code))


def _python_urlretrieve_target(cmd: ResolvedCommand, ctx: EvalContext) -> Optional[Path]:
    code = python_inline_code(cmd)

    if not code:
        return None

    match = PYTHON_URLRETRIEVE_RE.search(code)

    if not match:
        return None

    return paths.resolve_path(match.group(1), cmd.cwd, ctx)


def _propagate_file_taint(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    tainted_files: Set[str],
    tainted_dirs: Set[str],
) -> bool:
    if cmd.name not in FILE_PROPAGATORS:
        return False

    sources, dst_dir, positional = split_copy_args(cmd.argv[1:], cmd.cwd, ctx)

    if dst_dir is not None:
        any_tainted = any(is_path_tainted(src, tainted_files, tainted_dirs) for src in sources)

        if any_tainted:
            for src in sources:
                if is_path_tainted(src, tainted_files, tainted_dirs):
                    tainted_files.add(norm_key(dst_dir / src.name))

        return True

    if len(positional) < 2:
        return True

    srcs = positional[:-1]
    dst = positional[-1]

    for src in srcs:
        if is_path_tainted(src, tainted_files, tainted_dirs):
            tainted_files.add(norm_key(dst))
            tainted_files.add(norm_key(dst / src.name))

    return True


def _check_remote_sink(
    cmd: ResolvedCommand,
    ctx: EvalContext,
    tainted_files: Set[str],
    tainted_dirs: Set[str],
) -> Optional[str]:
    if not tainted_files and not tainted_dirs:
        return None

    executable = cmd.argv[0]

    if "/" in executable or "\\" in executable:
        exec_path = paths.resolve_path(executable, cmd.cwd, ctx)

        if exec_path is not None and is_path_tainted(exec_path, tainted_files, tainted_dirs):
            return f"executes downloaded file: {executable}"

    if cmd.name in EXEC_INTERPRETERS:
        if cmd.name in SHELL_INTERPRETERS and "-n" in cmd.argv[1:]:
            return None

        script_path = _interpreter_script_path(cmd, ctx)

        if script_path is not None and is_path_tainted(script_path, tainted_files, tainted_dirs):
            return f"executes downloaded script via {cmd.name}: {script_path.name}"

    if cmd.name == "make":
        make_dir = _make_target_dir(cmd.argv[1:], cmd.cwd, ctx)

        if is_path_tainted(make_dir, tainted_files, tainted_dirs):
            return f"runs make in downloaded directory: {make_dir.name}"

    if cmd.name in PKG_MANAGERS:
        sub = next((arg.lower() for arg in cmd.argv[1:] if not arg.startswith("-")), "")

        if sub in PKG_EXEC_SUBCOMMANDS and is_path_tainted(cmd.cwd, tainted_files, tainted_dirs):
            return f"runs {cmd.name} {sub} in downloaded directory"

    if cmd.name in {"pip", "pip3"}:
        if is_path_tainted(cmd.cwd, tainted_files, tainted_dirs) and "install" in cmd.argv[1:]:
            return "runs pip install in downloaded directory"

    return None


def _interpreter_script_path(cmd: ResolvedCommand, ctx: EvalContext) -> Optional[Path]:
    args = cmd.argv[1:]
    index = 0

    while index < len(args):
        arg = args[index]

        if arg in {"-c", "-e", "-m"}:
            return None

        if arg in {"-o", "+o"} and index + 1 < len(args):
            index += 2
            continue

        if arg.startswith("-"):
            index += 1
            continue

        return paths.resolve_path(arg, cmd.cwd, ctx)

    return None


def _make_target_dir(args: Sequence[str], cwd: Path, ctx: EvalContext) -> Path:
    index = 0

    while index < len(args):
        arg = args[index]

        if arg in {"-C", "--directory"} and index + 1 < len(args):
            resolved = paths.resolve_path(args[index + 1], cwd, ctx)

            return resolved or cwd

        if arg.startswith("--directory="):
            resolved = paths.resolve_path(arg.split("=", 1)[1], cwd, ctx)

            return resolved or cwd

        index += 1

    return cwd
