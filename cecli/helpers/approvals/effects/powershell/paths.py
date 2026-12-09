"""PowerShell variable expansion, path resolution, and persistence classifiers."""

import re
from pathlib import Path
from typing import List, Optional, Set

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Effect, EvalContext

REGISTRY_PERSISTENCE_MARKERS = (
    "/currentversion/run",
    "/currentversion/runonce",
    "/currentversion/winlogon",
    "/image file execution options",
    "/policies/explorer/run",
)


def resolve_ps_path(
    text: str, cwd: Path, ctx: EvalContext, glob_ok: bool = False
) -> Optional[Path]:
    """Expand PowerShell path variables and resolve through ``paths.resolve_path``."""
    if not text:
        return None

    expanded = expand_ps_vars(text.strip(), ctx)

    return paths.resolve_path(expanded, cwd, ctx, glob_ok=glob_ok)


def expand_ps_vars(text: str, ctx: EvalContext) -> str:
    """Expand common PowerShell home, profile, and AppData path variables."""
    home = str(ctx.home)
    profile = str(ctx.home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1")
    appdata = str(ctx.home / "AppData" / "Roaming")
    localappdata = str(ctx.home / "AppData" / "Local")

    replacements = (
        (r"\$profile(?:\.[a-z0-9_]+)?", profile),
        (r"\$env:userprofile\b", home),
        (r"\$env:home\b", home),
        (r"\$env:appdata\b", appdata),
        (r"\$env:localappdata\b", localappdata),
        (r"\$\{?home\}?\b", home),
    )
    result = text

    for pattern, value in replacements:
        result = re.sub(pattern, lambda _match, rep=value: rep, result, flags=re.IGNORECASE)

    return result


def persistence_effects(raw_text: str, resolved: Path, cmdlet: str) -> List[Effect]:
    """Emit persistence effects for PowerShell profiles and Windows Startup folders."""
    effects: List[Effect] = []
    lowered_raw = raw_text.replace("\\", "/").lower()
    lowered_path = str(resolved).replace("\\", "/").lower()

    if is_powershell_profile(lowered_raw) or is_powershell_profile(lowered_path):
        effects.append(Effect(v.PERSIST_PROFILE_WRITE, cmdlet, target=resolved))
        effects.append(Effect(v.PERSIST_STARTUP_WRITE, cmdlet, target=resolved))
        return effects

    if "/start menu/programs/startup" in lowered_path:
        effects.append(Effect(v.PERSIST_STARTUP_WRITE, cmdlet, target=resolved))

    return effects


def is_powershell_profile(text: str) -> bool:
    """Return whether ``text`` references a PowerShell profile script."""
    if "$profile" in text:
        return True

    if text.endswith("microsoft.powershell_profile.ps1") or text.endswith(
        "microsoft.vscode_profile.ps1"
    ):
        return True

    return ("/documents/powershell/" in text or "/windowspowershell/" in text) and text.endswith(
        "profile.ps1"
    )


def clean_filename(path_text: str) -> str:
    """Normalize a PowerShell file path for downloaded-file matching."""
    return path_text.replace("\\", "/").lstrip("./").lower()


def matches_downloaded_file(token: str, downloaded_files: Set[str]) -> bool:
    """Return whether ``token`` matches a file downloaded earlier in the script."""
    if not downloaded_files:
        return False

    cleaned = clean_filename(token)

    return cleaned in downloaded_files or cleaned.rsplit("/", 1)[-1] in downloaded_files
