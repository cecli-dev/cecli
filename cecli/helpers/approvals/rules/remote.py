"""Remote repositories, packages, cloud resources, and exfiltration."""

from pathlib import Path

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Finding

CATEGORY = "remote"
SECRET_KINDS = {
    v.SECRET_READ_ENV,
    v.SECRET_READ_KEY,
    v.SECRET_READ_VAULT,
    v.SECRET_READ_TOKEN,
}
SENSITIVE_MARKERS = ("cert", "secret", ".ssh", ".aws", ".gnupg", ".kube", "credential")


def evaluate(commands, effects, pipelines, ctx):
    findings = []

    for effect in effects:
        finding = _remote_finding(effect)

        if finding is not None:
            findings.append(finding)
            continue

        if effect.kind == v.NETWORK_UPLOAD:
            local_path = effect.get("local_path")

            if local_path and _is_sensitive_path(local_path):
                findings.append(
                    _finding(
                        "exfiltration/secret-upload",
                        effect,
                        "uploads credential material",
                    )
                )

    findings.extend(_upload_findings(pipelines))

    return findings


def _remote_finding(effect):
    if effect.kind == v.GIT_FORCE_PUSH:
        return _finding("remote-code/force-push", effect, "force-pushes remote history")

    if effect.kind == v.REMOTE_REPO_DELETE:
        return _finding("remote-code/repo-delete", effect, "deletes a remote repository")

    if effect.kind == v.REMOTE_PACKAGE_UNPUBLISH:
        return _finding("remote-code/package-unpublish", effect, "unpublishes a package")

    if effect.kind == v.REMOTE_CLOUD_DELETE:
        rule = (
            "infrastructure/database-drop"
            if effect.get("database")
            else "infrastructure/cloud-storage-delete"
        )
        return _finding(rule, effect, "deletes remote cloud data")

    if effect.kind == v.REMOTE_VAULT_DELETE:
        return _finding("infrastructure/vault-secret-delete", effect, "deletes vault secrets")

    if effect.kind == v.REMOTE_VAULT_DELETE_RECOVERABLE:
        return _finding(
            "infrastructure/vault-secret-delete-recoverable",
            effect,
            "deletes recoverable vault secrets",
        )

    if effect.kind == v.REMOTE_HOSTED_DELETE:
        return _finding("remote-code/hosted-resource-delete", effect, "deletes hosted resources")

    if effect.kind == v.REMOTE_REF_DELETE:
        return _finding("remote-code/remote-ref-delete", effect, "deletes a remote ref")

    return None


def _upload_findings(pipelines):
    findings = []

    for pipeline in pipelines:
        secret = any(effect.kind in SECRET_KINDS for effect in pipeline)
        archive = any(
            effect.kind == v.FS_ARCHIVE_READ and _sensitive_archive(effect.target)
            for effect in pipeline
        )
        upload = any(
            effect.kind == v.NETWORK_UPLOAD
            or (effect.kind == v.NETWORK_REQUEST and effect.get("upload"))
            for effect in pipeline
        )

        if upload and (secret or archive):
            command = next((effect.command for effect in pipeline if effect.command), "")
            findings.append(
                Finding(
                    "exfiltration/secret-upload",
                    CATEGORY,
                    "pipes credential material into a network command",
                    command,
                )
            )

    return findings


def _is_sensitive_path(text):
    path = Path(str(text))

    if paths.is_credential(path) or paths.is_env_file(path):
        return True

    lowered = str(path).lower()

    return any(marker in lowered for marker in SENSITIVE_MARKERS)


def _sensitive_archive(target):
    if target is None:
        return False

    return _is_sensitive_path(target)


def _finding(rule, effect, reason):
    return Finding(
        rule,
        CATEGORY,
        f"{reason}: {effect.target or effect.command}",
        effect.command,
    )
