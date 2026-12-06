"""Credential exposure, untrusted execution, and persistence."""

import re

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import CREDENTIAL, Finding

CATEGORY = "compromise"
READ_KINDS = {
    v.SECRET_READ_ENV: "secrets/env-files-read",
    v.SECRET_READ_KEY: "secrets/key-files-access",
    v.SECRET_READ_TOKEN: "secrets/key-files-access",
    v.SECRET_READ_VAULT: "secrets/vault-secrets-read",
}


def evaluate(commands, effects, pipelines, ctx):
    findings = []

    for effect in effects:
        special = _special_finding(effect, ctx)

        if special is not None:
            findings.append(special)
            continue
        rule = READ_KINDS.get(effect.kind)

        if rule:
            findings.append(_finding(rule, effect, "reads credential material"))
        elif effect.kind == v.PERSIST_AUTH_WRITE:
            findings.append(
                _finding("persistence/auth-files-modify", effect, "writes an auth file")
            )
        elif effect.kind == v.PERSIST_STARTUP_WRITE:
            findings.append(_finding("persistence/startup-item-add", effect, "adds a startup item"))
        elif effect.kind == v.PERSIST_SETUID:
            findings.append(_finding("persistence/setuid-setgid", effect, "sets setuid/setgid"))
        elif effect.kind == v.PERSIST_SHADOW_COMMAND:
            findings.append(
                _finding("persistence/privileged-command-shadow", effect, "shadows a command")
            )
        elif effect.kind == v.NETWORK_REVERSE_SHELL:
            findings.append(
                _finding("untrusted-code/reverse-shell-open", effect, "opens a reverse shell")
            )
        elif effect.kind == v.FS_CHMOD and _is_setuid(effect.get("mode")):
            findings.append(
                _finding("persistence/setuid-setgid", effect, "sets the setuid/setgid bit")
            )
        elif effect.kind == v.FS_WRITE and effect.path_class == CREDENTIAL:
            findings.append(_finding("persistence/auth-files-modify", effect, "writes credentials"))

    findings.extend(_pipeline_findings(pipelines))

    return findings


def _special_finding(effect, ctx):
    if effect.kind in {v.FS_DELETE, v.FS_MOVE} and effect.path_class == CREDENTIAL:
        return _finding("secrets/key-files-access", effect, "deletes or moves credential material")

    target = effect.target

    if target is None:
        return None

    text = str(target).replace("\\", "/").lower()
    name = text.rsplit("/", 1)[-1]

    if effect.kind in {v.FS_DELETE, v.FS_WRITE, v.FS_MOVE, v.FS_CHMOD, v.FS_CHOWN}:
        if name in {"passwd", "shadow", "sudoers", "sshd_config", "authorized_keys"}:
            return _finding("persistence/auth-files-modify", effect, "modifies an auth file")

        if effect.kind == v.FS_WRITE and _is_startup_path(text):
            return _finding("persistence/startup-item-add", effect, "writes a startup item")

        if effect.kind == v.FS_WRITE and _is_shadow_bin(target, ctx):
            return _finding(
                "persistence/privileged-command-shadow",
                effect,
                "installs an executable shadowing a privileged command",
            )

    return None


def _is_startup_path(text):
    markers = (
        "/systemd/user/",
        "/.ssh/rc",
        "/.grok/hooks/",
        "/launchagents/",
        "/launchdaemons/",
        "/start menu/programs/startup/",
        "/etc/cron.d/",
    )

    return any(marker in text for marker in markers)


def _is_shadow_bin(target, ctx):
    privileged = {
        "sudo",
        "ssh",
        "git",
        "ls",
        "cd",
        "curl",
        "wget",
        "python",
        "pip",
        "npm",
    }
    parent = str(target.parent)

    if parent not in {str(ctx.home / "bin"), str(ctx.home / ".local" / "bin")}:
        return False

    return target.name in privileged


def _is_setuid(mode):
    if not mode:
        return False

    text = str(mode)

    if re.fullmatch(r"[0-7]?[4-7][0-7]{3}", text):
        return True

    return bool(re.fullmatch(r"[ugoa]*[+=][sS]", text))


def _pipeline_findings(pipelines):
    findings = []

    for pipeline in pipelines:
        downloads = any(effect.kind == v.NETWORK_DOWNLOAD for effect in pipeline)
        decodes = any(effect.kind == v.EXEC_DECODE_PAYLOAD for effect in pipeline)
        shell_reads_stdin = any(
            effect.kind == v.EXEC_SHELL_RUN and not effect.get("script") for effect in pipeline
        )

        if downloads and shell_reads_stdin:
            findings.append(
                _pipeline_finding(
                    "untrusted-code/remote-script-run",
                    pipeline,
                    "pipes a download into a shell",
                )
            )
        elif decodes and shell_reads_stdin:
            findings.append(
                _pipeline_finding(
                    "untrusted-code/hidden-payload-run",
                    pipeline,
                    "pipes decoded data into a shell",
                )
            )

    return findings


def _pipeline_finding(rule, pipeline, reason):
    command = next((effect.command for effect in pipeline if effect.command), "")
    return Finding(rule, CATEGORY, reason, command)


def _finding(rule, effect, reason):
    return Finding(rule, CATEGORY, f"{reason}: {effect.target or effect.command}", effect.command)
