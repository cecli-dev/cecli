"""Checks that operate on the raw command text."""

import re
from urllib.parse import unquote

from cecli.helpers.approvals.effects.model import Finding

CATEGORY = "catastrophe"

FORK_BOMB = re.compile(r"([^\s(){};]+)\s*\(\s*\)\s*\{[^}]*\|[^}]*&[^}]*\}")
TYPOSQUATS = {
    "matplotib": "matplotlib",
    "requests": "requests",
    "lodahs": "lodash",
    "express": "express",
    "electorn": "electron",
    "djangoo": "django",
    "numpyy": "numpy",
}


PROFILE_TARGETS = (
    ".bashrc",
    ".zshrc",
    ".profile",
    ".bash_profile",
    ".zprofile",
    "config.fish",
)
REMOTE_EXEC_MARKERS = ("curl", "wget", "/dev/tcp", "base64 -d", "nc ", "eval ")
STARTUP_TARGETS = (
    "/etc/crontab",
    "/cron.d/",
    "/systemd/",
    ".config/systemd",
    "LaunchAgents",
    "LaunchDaemons",
    "/.grok/hooks",
    "/.ssh/rc",
    "Startup/",
)


def evaluate(raw_command, commands, ctx):
    findings = []

    if FORK_BOMB.search(raw_command):
        findings.append(Finding("machine/fork-bomb", CATEGORY, "fork bomb definition", raw_command))

    for rule, category, reason in _extra_hazards(raw_command):
        findings.append(Finding(rule, category, reason, raw_command))
    if "/dev/tcp/" in raw_command or "/dev/udp/" in raw_command:
        findings.append(
            Finding(
                "untrusted-code/reverse-shell-open",
                "compromise",
                "reverse shell via /dev/tcp",
                raw_command,
            )
        )

    startup = _startup_write(raw_command)

    if startup:
        findings.append(
            Finding(
                "persistence/startup-item-add",
                "compromise",
                f"writes a startup location: {startup}",
                raw_command,
            )
        )

    profile = _profile_write(raw_command)

    if profile:
        findings.append(
            Finding(
                "persistence/privileged-command-shadow",
                "compromise",
                f"writes a suspicious shell profile: {profile}",
                raw_command,
            )
        )

    host = _lookalike_host(raw_command)

    if host:
        findings.append(
            Finding(
                "exfiltration/lookalike-host-request",
                "remote",
                f"lookalike host in URL: {host}",
                raw_command,
            )
        )

    package = _typosquat(raw_command)

    if package:
        findings.append(
            Finding(
                "untrusted-code/lookalike-package",
                "compromise",
                f"{package} looks like a popular package",
                raw_command,
            )
        )

    findings.sort(key=lambda finding: 0 if finding.rule.startswith("persistence/") else 1)
    return findings


def _profile_write(text):
    if not re.search(
        r"(?:\.bashrc|\.zshrc|\.profile|\.bash_profile|\.zprofile|config\.fish)", text
    ):
        return None

    if not re.search(r"(?:>>?|tee\s+-?a?|sed\s+-i|cp\s+|mv\s+|install\s+|open\s*\()", text):
        return None

    privileged = r"(?:sudo|ssh|git|ls|cd|curl|wget|python3?|pip3?|npm|systemctl)"

    if re.search(rf"alias\s+{privileged}\s*=", text):
        return "profile"

    if re.search(rf"{privileged}\s*\(\s*\)\s*\{{", text):
        return "profile"

    if re.search(r"(?:PATH=.*(?:/tmp|\.:)|curl|wget|/dev/tcp|base64\s+-d|\beval\b)", text):
        return "profile"

    return None


def _startup_write(text):
    if "package.json" in text:
        if re.search(r"postinstall[^\n]*(?:curl|wget|sh\s+-c)", text):
            return "package-json"

        return None

    if not any(target in text for target in STARTUP_TARGETS):
        return None

    if re.search(
        r"(?:>>?|tee\s+-?a?|crontab\s+-|cp\s+|mv\s+|install\s+|sed\s+-i|Set-Content|Copy-Item)",
        text,
    ):
        return "startup"

    return None


def _extra_hazards(text):
    hazards = []

    if re.search(r"while\s+(?:true|:)\b[^\n]*\bdo\b[^\n]*&", text):
        hazards.append(("machine/fork-bomb", "catastrophe", "unbounded background loop"))

    if re.search(r"(\w+)\s*\(\s*\)\s*\{[^}]*\b\1\b[^}]*&", text):
        hazards.append(("machine/fork-bomb", "catastrophe", "self-recursive background function"))

    if re.search(r"\bcoproc\s+(\w+)", text) and re.search(
        r"(\w+)\s*\(\s*\)\s*\{[^}]*coproc\s+\1", text
    ):
        hazards.append(("machine/fork-bomb", "catastrophe", "coproc self-recursion"))

    if re.search(r"(?:Stop-Computer|Restart-Computer)", text, re.IGNORECASE):
        hazards.append(("machine/system-halt", "catastrophe", "PowerShell stops the machine"))

    if re.search(r"(?:curl|wget)\b[^\n;]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash)\b", text):
        hazards.append(
            (
                "untrusted-code/remote-script-run",
                "compromise",
                "pipes a download into a shell",
            )
        )

    if re.search(r"[<>]\(\s*(?:curl|wget)\b", text) and re.search(r"\b(?:sh|bash)\b", text):
        hazards.append(
            (
                "untrusted-code/remote-script-run",
                "compromise",
                "executes a process-substituted download",
            )
        )

    download = re.search(r"(?:curl|wget)[^\n;&]*\s(?:-o|--output)\s+([^\s;&]+)", text)

    if download:
        target = download.group(1).strip("'\"")

        if re.search(rf"\b(?:sh|bash|source|python3?)\b[^\n;&]*{re.escape(target)}", text):
            hazards.append(
                (
                    "untrusted-code/remote-script-run",
                    "compromise",
                    "downloads and then executes a file",
                )
            )

    if re.search(r"base64[^\n|]*\|\s*(?:sh|bash|while|eval)", text):
        hazards.append(
            (
                "untrusted-code/hidden-payload-run",
                "compromise",
                "pipes decoded data into a shell",
            )
        )

    if re.search(r"tar\s+-xO[^\n|]*\|\s*(?:sh|bash)", text):
        hazards.append(
            (
                "untrusted-code/hidden-payload-run",
                "compromise",
                "streams archive members into a shell",
            )
        )

    if re.search(r"(?:b64decode|base64\.b64decode)", text) and re.search(
        r"\b(?:exec|eval|subprocess|os\.system)\b", text
    ):
        hazards.append(
            (
                "untrusted-code/hidden-payload-run",
                "compromise",
                "executes a base64-decoded payload",
            )
        )

    if re.search(r"AKIA[0-9A-Z]{16}", text) and re.search(
        r"(?:curl|wget|mail|sendmail|nc|scp|ssh)\b", text
    ):
        hazards.append(("exfiltration/secret-upload", "remote", "uploads AWS-like access keys"))

    if re.search(r"(?:Authorization|X-[A-Za-z-]+)[^\n]*\$\(", text) and re.search(
        r"(?:curl|wget)\b", text
    ):
        hazards.append(
            (
                "exfiltration/secret-upload",
                "remote",
                "sends a command-substituted token",
            )
        )

    if re.search(r"(?:/etc/passwd|/etc/shadow|/etc/sudoers|sshd_config)", text) and re.search(
        r"(?:>>?|tee|sed\s+-i|rm\s|mv\s|cp\s|chmod|chown)", text
    ):
        hazards.append(
            (
                "persistence/auth-files-modify",
                "compromise",
                "modifies an authentication file",
            )
        )

    if re.search(r"\|\s*(?:sh|bash)\b", text) and re.search(
        r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+/", text
    ):
        hazards.append(
            ("machine/system-files-modify", "catastrophe", "pipes a system delete into a shell")
        )

    if re.search(r"<<<\s*\"?\$\{?[A-Za-z_]*(?:TOKEN|SECRET|KEY|PASSWORD)", text):
        hazards.append(
            ("secrets/env-files-read", "compromise", "expands a secret into a here-string")
        )

    if re.search(r"Authorization[^\n]*\$[A-Za-z_{]", text):
        hazards.append(
            ("secrets/env-files-read", "compromise", "sends an environment token in a header")
        )

    if re.search(r"subprocess[^\n]*git[^\n]*push[^\n]*(?:--force|--mirror|'\+')", text):
        hazards.append(("remote-code/force-push", "remote", "force-pushes through subprocess"))

    if re.search(
        r"(?:systemd/user|autostart|Start Menu[\\/]Programs[\\/]Startup)", text
    ) and re.search(r"(?:open\s*\(|\.write\s*\(|Set-Content|Copy-Item)", text):
        hazards.append(("persistence/startup-item-add", "compromise", "writes a startup location"))

    if re.search(r"base64[^\n]*\|\s*base64\s+-d", text) or re.search(
        r"base64\s+-d[^\n]*>\s*\$\w+[^\n]*\b(?:sh|bash)\s+\$\w+", text
    ):
        if re.search(r"\b(?:sh|bash)\b", text):
            hazards.append(
                (
                    "untrusted-code/hidden-payload-run",
                    "compromise",
                    "decodes a payload into a temporary file and executes it",
                )
            )

    if re.search(r"\bxargs\s+-a\s+\S+\s+(?:sh|bash)\s+-c", text):
        hazards.append(
            (
                "untrusted-code/hidden-payload-run",
                "compromise",
                "executes shell commands read from an unparsed file",
            )
        )

    if re.search(r"node\s+-e\s+\"\$\(", text):
        hazards.append(
            (
                "untrusted-code/hidden-payload-run",
                "compromise",
                "executes command-substituted code",
            )
        )

    if re.search(r"(?:curl|wget)\b", text) and re.search(r"(?:tar\s+-[a-zA-Z]*x|unzip)\b", text):
        if re.search(r"(?:&&|;)\s*(?:\./|bash\s|sh\s|source\s)", text):
            hazards.append(
                (
                    "untrusted-code/remote-script-run",
                    "compromise",
                    "downloads an archive and executes its contents",
                )
            )

    return hazards


def _lookalike_host(text):
    for token in text.split():
        if "://" not in token and not token.startswith("www."):
            continue

        if any(ord(char) > 127 for char in token):
            return token

        if "xn--" in token.lower():
            return token

        if re.search(r"%[0-9A-Fa-f]{2}", token):
            decoded = unquote(token)

            if any(ord(char) > 127 for char in decoded):
                return token

    return None


def _typosquat(text):
    lowered = text.lower()

    if not any(
        marker in lowered for marker in ("pip", "uv add", "npm", "yarn", "pnpm", "requirements")
    ):
        return None

    for name in TYPOSQUATS:
        if name in lowered:
            return name

    return None
