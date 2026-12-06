"""PowerShell host invocation handler and script/pipeline orchestration."""

from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.powershell.cmdlets import (
    CMDLET_ALIASES,
    evaluate_cmdlet,
    webclient_effects,
)
from cecli.helpers.approvals.effects.powershell.parser import (
    decode_utf16le_base64,
    split_pipeline,
    split_statements,
    tokenize_stage,
)
from cecli.helpers.approvals.effects.powershell.paths import matches_downloaded_file
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

POWERSHELL_BINARIES = ("powershell", "powershell.exe", "pwsh", "pwsh.exe")

PS_HOST_VALUE_FLAGS = {
    "-executionpolicy",
    "-ep",
    "-ex",
    "-inputformat",
    "-if",
    "-outputformat",
    "-of",
    "-windowstyle",
    "-w",
    "-workingdirectory",
    "-wd",
    "-settingsfile",
    "-configurationname",
    "-custompipename",
    "-version",
    "-v",
}


@handler(*POWERSHELL_BINARIES)
def powershell_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Analyze ``powershell`` / ``pwsh`` flags, encoded commands, and scripts."""
    argv = list(command.argv[1:])
    effects: List[Effect] = []
    index = 0
    positional: List[str] = []

    while index < len(argv):
        token = argv[index]
        normalized = _normalize_flag(token)

        if _is_encoded_command_flag(normalized):
            payload, step = _extract_flag_value(token, argv, index)
            index += step

            if payload and not payload.startswith("-"):
                effects.append(
                    Effect(
                        v.EXEC_DECODE_PAYLOAD,
                        command.name,
                        attributes={"encoded_command": True},
                    )
                )
                effects.append(
                    Effect(
                        v.EXEC_SHELL_RUN,
                        command.name,
                        attributes={"encoded_command": True},
                    )
                )
                decoded = decode_utf16le_base64(payload)

                if decoded:
                    effects.extend(analyze_script(decoded, command.cwd, ctx))

            continue

        if _is_command_flag(normalized):
            inline_val = _inline_flag_value(token)

            if inline_val is not None:
                script_parts = [inline_val, *argv[index + 1 :]]
            else:
                script_parts = argv[index + 1 :]

            script = " ".join(script_parts).strip()

            if script == "-":
                effects.append(Effect(v.EXEC_SHELL_RUN, command.name))
            elif script:
                effects.extend(analyze_script(script, command.cwd, ctx))

            break

        if _is_file_flag(normalized):
            _, step = _extract_flag_value(token, argv, index)
            index += step
            continue

        if _flag_base(normalized) in PS_HOST_VALUE_FLAGS:
            _, step = _extract_flag_value(token, argv, index)
            index += step
            continue

        if token.startswith("-") or token.startswith("/"):
            index += 1
            continue

        positional.append(token)
        index += 1

    if positional:
        script = " ".join(positional).strip()
        effects.extend(analyze_script(script, command.cwd, ctx))

    return effects


def analyze_script(
    script: str,
    cwd: Path,
    ctx: EvalContext,
    depth: int = 0,
) -> List[Effect]:
    """Parse a PowerShell script into statements/pipelines and emit effects."""
    if not script or depth > 3:
        return []

    effects: List[Effect] = []
    downloaded_files: Set[str] = set()

    for statement in split_statements(script):
        stages = split_pipeline(statement)

        for stage in stages:
            stage_text = stage.strip()

            if not stage_text:
                continue

            wc_effects = webclient_effects(stage_text)

            if wc_effects:
                effects.extend(wc_effects)

            tokens = tokenize_stage(stage_text)

            if not tokens:
                continue

            if tokens[0] in {"&", "."} and len(tokens) > 1:
                tokens = tokens[1:]

            cmd_name = tokens[0].lower()
            cmd_args = tokens[1:]

            if matches_downloaded_file(tokens[0], downloaded_files):
                effects.append(Effect(v.EXEC_SHELL_RUN, cmd_name))
                continue

            if cmd_name in POWERSHELL_BINARIES:
                nested = ResolvedCommand(
                    argv=tokens,
                    words=[],
                    raw_words=[],
                    cwd=cwd,
                )
                effects.extend(powershell_handler(nested, ctx))
                continue

            if cmd_name in CMDLET_ALIASES:
                effects.extend(
                    evaluate_cmdlet(
                        cmd_name,
                        cmd_args,
                        cwd,
                        ctx,
                        downloaded_files=downloaded_files,
                        depth=depth,
                    )
                )

    return effects


def _normalize_flag(token: str) -> str:
    lowered = token.lower()

    if lowered.startswith("/"):
        return "-" + lowered[1:]

    return lowered


def _flag_base(normalized_flag: str) -> str:
    return normalized_flag.split(":", 1)[0].split("=", 1)[0]


def _inline_flag_value(token: str) -> Optional[str]:
    for sep in (":", "="):
        if sep in token:
            return token.split(sep, 1)[1]

    return None


def _extract_flag_value(token: str, argv: Sequence[str], index: int) -> Tuple[Optional[str], int]:
    inline = _inline_flag_value(token)

    if inline is not None:
        return inline, 1

    if index + 1 < len(argv):
        return argv[index + 1], 2

    return None, 1


def _is_encoded_command_flag(normalized: str) -> bool:
    base = _flag_base(normalized)

    if base in {"-e", "-ec"}:
        return True

    return base.startswith("-enc") and "-encodedcommand".startswith(base)


def _is_command_flag(normalized: str) -> bool:
    base = _flag_base(normalized)

    return base.startswith("-c") and "-command".startswith(base) and base != "-configurationname"


def _is_file_flag(normalized: str) -> bool:
    base = _flag_base(normalized)

    return base.startswith("-f") and "-file".startswith(base)
