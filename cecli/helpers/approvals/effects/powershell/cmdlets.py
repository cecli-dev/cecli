"""Direct PowerShell cmdlet and alias effect handlers."""

import re
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.powershell.parser import (
    PsArgs,
    parse_ps_args,
    tokenize_stage,
)
from cecli.helpers.approvals.effects.powershell.paths import (
    REGISTRY_PERSISTENCE_MARKERS,
    clean_filename,
    matches_downloaded_file,
    persistence_effects,
    resolve_ps_path,
)
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

CMDLET_ALIASES = {
    "remove-item": "remove-item",
    "ri": "remove-item",
    "move-item": "move-item",
    "mi": "move-item",
    "copy-item": "copy-item",
    "cpi": "copy-item",
    "set-content": "set-content",
    "sc": "set-content",
    "add-content": "add-content",
    "ac": "add-content",
    "out-file": "out-file",
    "clear-content": "clear-content",
    "clc": "clear-content",
    "new-item": "new-item",
    "ni": "new-item",
    "invoke-expression": "invoke-expression",
    "iex": "invoke-expression",
    "invoke-webrequest": "invoke-webrequest",
    "iwr": "invoke-webrequest",
    "invoke-restmethod": "invoke-restmethod",
    "irm": "invoke-restmethod",
    "start-process": "start-process",
    "saps": "start-process",
    "stop-computer": "stop-computer",
    "restart-computer": "restart-computer",
    "stop-service": "stop-service",
    "spsv": "stop-service",
    "set-executionpolicy": "set-executionpolicy",
    "register-scheduledtask": "register-scheduledtask",
    "new-scheduledtask": "new-scheduledtask",
    "set-itemproperty": "set-itemproperty",
    "sp": "set-itemproperty",
}

WEBCLIENT_DOWNLOAD_RE = re.compile(
    r"\.(?:downloadstring|downloadfile|downloaddata|getstringasync)\s*\(\s*['\"]?"
    r"(https?://[^'\"\s\),]+)",
    re.IGNORECASE,
)


@handler(*CMDLET_ALIASES.keys())
def cmdlet_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Handle direct PowerShell cmdlets and aliases."""
    return evaluate_cmdlet(command.name, command.argv[1:], command.cwd, ctx)


def evaluate_cmdlet(
    raw_name: str,
    argv: Sequence[str],
    cwd: Path,
    ctx: EvalContext,
    downloaded_files: Optional[Set[str]] = None,
    depth: int = 0,
) -> List[Effect]:
    """Dispatch a single PowerShell cmdlet or alias to its effect handler."""
    canonical = CMDLET_ALIASES.get(raw_name.lower(), raw_name.lower())
    args = parse_ps_args(argv)

    if canonical == "remove-item":
        return _handle_remove_item(canonical, args, cwd, ctx)

    if canonical == "move-item":
        return _handle_transfer(canonical, args, cwd, ctx, move=True)

    if canonical == "copy-item":
        return _handle_transfer(canonical, args, cwd, ctx, move=False)

    if canonical in {"set-content", "add-content", "out-file", "clear-content", "new-item"}:
        return _handle_content_write(canonical, args, cwd, ctx)

    if canonical in {"invoke-webrequest", "invoke-restmethod"}:
        return _handle_web_request(canonical, args, cwd, ctx, downloaded_files)

    if canonical == "invoke-expression":
        return _handle_invoke_expression(canonical, args, cwd, ctx, depth)

    if canonical == "start-process":
        return _handle_start_process(canonical, args, cwd, ctx, downloaded_files, depth)

    if canonical in {"stop-computer", "restart-computer"}:
        return [Effect(v.SYSTEM_HALT, canonical, attributes={"action": canonical})]

    if canonical == "stop-service":
        name = args.value("-name", "-displayname") or (args.operands[0] if args.operands else None)
        return [Effect(v.SYSTEM_SERVICE, canonical, attributes={"action": "stop", "name": name})]

    if canonical == "set-executionpolicy":
        policy = args.value("-executionpolicy") or (args.operands[0] if args.operands else None)

        if policy and policy.lower() in {"bypass", "unrestricted"}:
            return [
                Effect(
                    v.PERSIST_AUTH_WRITE,
                    canonical,
                    attributes={"execution_policy": policy},
                )
            ]

        return []

    if canonical in {"register-scheduledtask", "new-scheduledtask"}:
        task_name = args.value("-taskname") or (args.operands[0] if args.operands else None)
        return [Effect(v.PERSIST_STARTUP_WRITE, canonical, attributes={"task": task_name})]

    if canonical == "set-itemproperty":
        return _handle_set_itemproperty(canonical, args, cwd, ctx)

    return []


def webclient_effects(text: str) -> List[Effect]:
    """Emit network request/download effects for .NET WebClient download calls."""
    effects: List[Effect] = []

    for match in WEBCLIENT_DOWNLOAD_RE.finditer(text):
        url = match.group(1)
        effects.append(Effect(v.NETWORK_REQUEST, "webclient", attributes={"url": url}))
        effects.append(Effect(v.NETWORK_DOWNLOAD, "webclient", attributes={"url": url}))

    return effects


def _handle_remove_item(name: str, args: PsArgs, cwd: Path, ctx: EvalContext) -> List[Effect]:
    targets = _path_operands(args)
    recursive = args.has("-recurse", "-r")
    force = args.has("-force", "-f")
    effects: List[Effect] = []

    for raw_target in targets:
        resolved = resolve_ps_path(raw_target, cwd, ctx, glob_ok=True)

        if resolved is None:
            continue

        attributes = {"recursive": recursive, "force": force}

        if any(char in raw_target for char in "*?["):
            attributes["glob"] = True

        effects.append(Effect(v.FS_DELETE, name, target=resolved, attributes=attributes))

    return effects


def _handle_transfer(
    name: str, args: PsArgs, cwd: Path, ctx: EvalContext, move: bool
) -> List[Effect]:
    sources, destination = _transfer_operands(args)
    force = args.has("-force", "-f")
    recursive = args.has("-recurse", "-r")
    dst_path = resolve_ps_path(destination, cwd, ctx, glob_ok=True) if destination else None
    dst_attr = dst_path if dst_path is not None else destination
    kind = v.FS_MOVE if move else v.FS_COPY
    effects: List[Effect] = []

    for source in sources:
        src_path = resolve_ps_path(source, cwd, ctx, glob_ok=True)

        if src_path is None:
            continue

        attributes = {"destination": dst_attr, "force": force}

        if not move:
            attributes["recursive"] = recursive

        effects.append(Effect(kind, name, target=src_path, attributes=attributes))

    if dst_path is not None:
        write_attrs = {
            "force": force,
            "recursive": recursive,
            "destination": True,
        }
        effects.append(Effect(v.FS_WRITE, name, target=dst_path, attributes=write_attrs))
        effects.extend(persistence_effects(destination or "", dst_path, name))

    return effects


def _handle_content_write(name: str, args: PsArgs, cwd: Path, ctx: EvalContext) -> List[Effect]:
    targets = args.all_values("-literalpath", "-lp", "-path", "-p", "-filepath")

    if not targets and args.operands:
        targets = [args.operands[0]]

    if name == "new-item":
        item_name = args.value("-name")

        if item_name and targets:
            base = targets[0].rstrip("/\\")
            targets = [f"{base}/{item_name}"]
        elif item_name and not targets:
            targets = [item_name]

    kind = v.FS_TRUNCATE if name == "clear-content" else v.FS_WRITE
    force = args.has("-force", "-f")
    append = name == "add-content" or args.has("-append")
    effects: List[Effect] = []

    for raw_target in targets:
        resolved = resolve_ps_path(raw_target, cwd, ctx, glob_ok=True)

        if resolved is None:
            continue

        effects.append(
            Effect(
                kind,
                name,
                target=resolved,
                attributes={"append": append, "force": force},
            )
        )

        if kind == v.FS_WRITE:
            effects.extend(persistence_effects(raw_target, resolved, name))

    return effects


def _handle_web_request(
    name: str,
    args: PsArgs,
    cwd: Path,
    ctx: EvalContext,
    downloaded_files: Optional[Set[str]],
) -> List[Effect]:
    url = args.value("-uri") or (args.operands[0] if args.operands else None)

    if not url:
        return []

    effects: List[Effect] = [Effect(v.NETWORK_REQUEST, name, attributes={"url": url})]
    method = (args.value("-method") or "").lower()
    infile = args.value("-infile")
    body = args.value("-body")

    if infile or body or method in {"post", "put", "patch"}:
        attributes = {"url": url}

        if infile:
            attributes["upload_target"] = infile

        effects.append(Effect(v.NETWORK_UPLOAD, name, attributes=attributes))
        return effects

    outfile = args.value("-outfile", "-o")
    dl_attrs = {"url": url}

    if outfile:
        dl_attrs["output"] = outfile

        if downloaded_files is not None:
            downloaded_files.add(clean_filename(outfile))

    effects.append(Effect(v.NETWORK_DOWNLOAD, name, attributes=dl_attrs))

    if outfile:
        resolved = resolve_ps_path(outfile, cwd, ctx, glob_ok=True)

        if resolved is not None:
            effects.append(Effect(v.FS_WRITE, name, target=resolved))
            effects.extend(persistence_effects(outfile, resolved, name))

    return effects


def _handle_invoke_expression(
    name: str, args: PsArgs, cwd: Path, ctx: EvalContext, depth: int
) -> List[Effect]:
    from cecli.helpers.approvals.effects.powershell.runner import analyze_script

    script_arg = args.value("-command") or " ".join(args.operands).strip()

    if not script_arg:
        return [Effect(v.EXEC_SHELL_RUN, name)]

    effects: List[Effect] = []
    webclient = webclient_effects(script_arg)

    if webclient:
        effects.extend(webclient)
        effects.append(Effect(v.EXEC_SHELL_RUN, name))
        return effects

    effects.append(Effect(v.EXEC_SHELL_RUN, name, attributes={"script": script_arg}))
    effects.extend(analyze_script(script_arg, cwd, ctx, depth=depth + 1))

    return effects


def _handle_start_process(
    name: str,
    args: PsArgs,
    cwd: Path,
    ctx: EvalContext,
    downloaded_files: Optional[Set[str]],
    depth: int,
) -> List[Effect]:
    from cecli.helpers.approvals.effects.powershell.runner import (
        POWERSHELL_BINARIES,
        powershell_handler,
    )

    file_path = args.value("-filepath") or (args.operands[0] if args.operands else None)

    if not file_path:
        return []

    effects: List[Effect] = []

    if downloaded_files and matches_downloaded_file(file_path, downloaded_files):
        effects.append(Effect(v.EXEC_SHELL_RUN, name))

    arg_list = args.value("-argumentlist")

    if file_path.lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1] in POWERSHELL_BINARIES and arg_list:
        nested = ResolvedCommand(
            argv=[file_path, *tokenize_stage(arg_list)],
            words=[],
            raw_words=[],
            cwd=cwd,
        )
        effects.extend(powershell_handler(nested, ctx))

    return effects


def _handle_set_itemproperty(name: str, args: PsArgs, cwd: Path, ctx: EvalContext) -> List[Effect]:
    raw_path = args.value("-literalpath", "-lp", "-path", "-p") or (
        args.operands[0] if args.operands else None
    )

    if not raw_path:
        return []

    normalized = raw_path.replace("\\", "/").lower()

    if any(marker in normalized for marker in REGISTRY_PERSISTENCE_MARKERS):
        return [
            Effect(
                v.PERSIST_STARTUP_WRITE,
                name,
                attributes={"registry_path": raw_path},
            )
        ]

    if normalized.startswith(("hkcu:", "hklm:", "hkcr:", "hku:", "registry::")):
        return []

    resolved = resolve_ps_path(raw_path, cwd, ctx, glob_ok=True)

    if resolved is None:
        return []

    effects = [Effect(v.FS_WRITE, name, target=resolved)]
    effects.extend(persistence_effects(raw_path, resolved, name))

    return effects


def _path_operands(args: PsArgs) -> List[str]:
    explicit = args.all_values("-literalpath", "-lp", "-path", "-p")

    return [*explicit, *args.operands]


def _transfer_operands(args: PsArgs) -> Tuple[List[str], Optional[str]]:
    explicit_sources = args.all_values("-literalpath", "-lp", "-path", "-p")
    destination = args.value("-destination", "-d")
    operands = list(args.operands)

    if destination is not None:
        return [*explicit_sources, *operands], destination

    if explicit_sources:
        if operands:
            return explicit_sources, operands[-1]

        return explicit_sources, None

    if len(operands) >= 2:
        return operands[:-1], operands[-1]

    return [], None
