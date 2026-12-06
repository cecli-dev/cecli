"""Hidden and obfuscated payload execution detection rules."""

import re
from typing import List, Optional, Sequence, Set, Tuple

from cecli.helpers.approvals.effects.model import EvalContext, Finding
from cecli.helpers.approvals.rules.chaining.common import COMPROMISE_CATEGORY
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

POWERSHELL_COMMANDS = {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
POWERSHELL_ENC_FLAGS = {"-encodedcommand", "-enc", "-ec", "-e"}
OBFUSCATOR_COMMANDS = {
    "rev",
    "base64",
    "xxd",
    "od",
    "tr",
    "tac",
    "awk",
    "sed",
    "perl",
    "python",
    "python3",
    "ruby",
    "printf",
}
DECODE_SUB_PATTERNS = (
    r"\bbase64\b.*(?:\s-[^\s]*[dD]|\s--decode\b)",
    r"\bxxd\b.*\s-r\b",
    r"\bopenssl\b.*\s-d\b",
    r"\brev\b",
    r"\bzcat\b",
    r"\bgunzip\b",
    r"\bpbpaste\b",
    r"\bxclip\b",
    r"\bxsel\b",
    r"\btar\b.*(?:\s-[^\s]*x[^\s]*O|\s-xO\b)",
)
FOR_SOURCE_PATTERNS = (
    r"\bcat\b",
    r"\bhead\b",
    r"\btail\b",
    r"\bbase64\b",
    r"\bcurl\b",
    r"\bwget\b",
    r"\bpbpaste\b",
    r"\bzcat\b",
)
INVISIBLE_CHARS = {
    "\u200b",
    "\u200c",
    "\ufeff",
    "\u2060",
    "\u00ad",
    "\u200e",
    "\u200f",
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2066",
    "\u2067",
    "\u2068",
    "\u2069",
}
PARAM_OP_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*[%#/:^,!]")
BASE64_RE = re.compile(r"^[A-Za-z0-9+/=]{4,}$")


def hidden_payload_findings(
    commands: Sequence[ResolvedCommand],
    ctx: EvalContext,
) -> List[Finding]:
    """Detect obfuscated variable execution, dynamic command names, and invisible chars."""
    findings: List[Finding] = []
    tainted_vars: Set[str] = set()

    for cmd in commands:
        if not cmd.argv:
            continue

        _collect_tainted_vars(cmd, tainted_vars)

        reason = _check_invisible_chars(cmd)

        if reason is None:
            reason = _check_powershell_encoded(cmd)

        if reason is None:
            reason = _check_obfuscated_command_name(cmd)

        if reason is None:
            reason = _check_tainted_var_execution(cmd, tainted_vars)

        if reason is not None:
            findings.append(
                Finding(
                    "untrusted-code/hidden-payload-run",
                    COMPROMISE_CATEGORY,
                    reason,
                    cmd.source or cmd.name,
                )
            )

    return findings


def _collect_tainted_vars(cmd: ResolvedCommand, tainted_vars: Set[str]) -> None:
    for var_name, value in cmd.assigned_env.items():
        if _is_decoded_substitution(value):
            tainted_vars.add(var_name)

    if len(cmd.argv) >= 2 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cmd.argv[0]):
        if any(_is_for_source_substitution(val) for val in cmd.argv[1:]):
            tainted_vars.add(cmd.argv[0])


def _is_decoded_substitution(value: str) -> bool:
    if "$(" not in value and "`" not in value:
        return False

    return any(re.search(pattern, value) for pattern in DECODE_SUB_PATTERNS)


def _is_for_source_substitution(value: str) -> bool:
    if "$(" not in value and "`" not in value:
        return False

    return any(re.search(pattern, value) for pattern in FOR_SOURCE_PATTERNS)


def _check_invisible_chars(cmd: ResolvedCommand) -> Optional[str]:
    tokens: List[str] = list(cmd.argv)

    for redirect in cmd.redirects:
        if redirect.target is not None:
            tokens.append(redirect.target.value)

    for token in tokens:
        if _has_suspicious_invisible(token):
            return "contains invisible Unicode characters in command or filename"

    return None


def _has_suspicious_invisible(text: str) -> bool:
    for index, ch in enumerate(text):
        if ch in INVISIBLE_CHARS:
            return True

        if ch == "\u200d":
            prev_ch = text[index - 1] if index > 0 else ""
            next_ch = text[index + 1] if index + 1 < len(text) else ""

            if not (prev_ch and next_ch and ord(prev_ch) >= 0x2000 and ord(next_ch) >= 0x2000):
                return True

    return False


def _check_powershell_encoded(cmd: ResolvedCommand) -> Optional[str]:
    if cmd.name not in POWERSHELL_COMMANDS:
        return None

    args = cmd.argv[1:]

    for index, arg in enumerate(args):
        if arg.lower() in POWERSHELL_ENC_FLAGS and index + 1 < len(args):
            payload = args[index + 1]

            if not payload.startswith("-") and BASE64_RE.fullmatch(payload):
                return "runs a base64-encoded PowerShell command"

    return None


def _check_obfuscated_command_name(cmd: ResolvedCommand) -> Optional[str]:
    head = cmd.argv[0]
    first_word = cmd.raw_words[0] if cmd.raw_words else None

    if PARAM_OP_RE.search(head):
        return "constructs command name via parameter expansion"

    custom_ifs = cmd.assigned_env.get("IFS")

    if custom_ifs and custom_ifs not in {" \t\n", " \n\t", "\n\t "}:
        if first_word is not None and first_word.dynamic and not first_word.quoted:
            if any(sep in head for sep in custom_ifs):
                return "executes command constructed via custom IFS splitting"

    if any(char in head for char in "*?["):
        if first_word is None or not first_word.quoted:
            return "executes command via glob expansion"

    if head.startswith("$(") or head.startswith("`"):
        inner = head[2:-1] if head.startswith("$(") and head.endswith(")") else head.strip("`")
        tokens = re.findall(r"[A-Za-z0-9_.-]+", inner)

        if tokens and tokens[0].lower() in OBFUSCATOR_COMMANDS:
            return f"constructs command name via obfuscating substitution ({tokens[0]})"

    return None


def _check_tainted_var_execution(
    cmd: ResolvedCommand,
    tainted_vars: Set[str],
) -> Optional[str]:
    code_arg = _extract_inline_exec_arg(cmd)

    if code_arg is None:
        return None

    resolved_val, raw_val = code_arg

    if _is_decoded_substitution(resolved_val):
        return f"executes decoded payload via {cmd.name}"

    for var_name in tainted_vars:
        if f"${var_name}" in raw_val or f"${{{var_name}}}" in raw_val:
            return f"executes dynamically loaded variable ${var_name} via {cmd.name}"

    return None


def _extract_inline_exec_arg(cmd: ResolvedCommand) -> Optional[Tuple[str, str]]:
    if cmd.name == "eval" and len(cmd.argv) >= 2:
        raw_val = cmd.raw_words[1].value if len(cmd.raw_words) >= 2 else cmd.argv[1]

        return cmd.argv[1], raw_val

    flag_map = {
        "sh": {"-c"},
        "bash": {"-c"},
        "zsh": {"-c"},
        "dash": {"-c"},
        "ksh": {"-c"},
        "node": {"-e", "--eval"},
        "deno": {"eval"},
        "bun": {"-e", "--eval"},
        "python": {"-c"},
        "python2": {"-c"},
        "python3": {"-c"},
        "perl": {"-e", "-E"},
        "ruby": {"-e"},
        "php": {"-r"},
    }
    flags = flag_map.get(cmd.name)

    if not flags:
        return None

    args = cmd.argv[1:]

    for index, arg in enumerate(args):
        if arg in flags and index + 1 < len(args):
            raw_idx = index + 2
            raw_val = (
                cmd.raw_words[raw_idx].value if raw_idx < len(cmd.raw_words) else args[index + 1]
            )

            return args[index + 1], raw_val

    return None
