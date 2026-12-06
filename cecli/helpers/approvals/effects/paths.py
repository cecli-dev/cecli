"""Host path catalogs, path classification, glob reach, and credential checks.

Platform catalogs are intentionally data-only; rules consume the coarse path
classes and never branch on OS names.
"""

import fnmatch
import os
import re
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

from cecli.helpers.approvals.effects.model import (
    CREDENTIAL,
    HOME_FOLDER,
    MACHINE_WIDE,
    OTHER,
    OUTSIDE_WORKSPACE,
    PROJECT_ROOT,
    RAW_STORAGE,
    SYSTEM_TREE,
    TEMPORARY,
    EvalContext,
)

SYSTEM_TREES = {
    "linux": {
        "/",
        "/bin",
        "/boot",
        "/etc",
        "/lib",
        "/lib32",
        "/lib64",
        "/libx32",
        "/lost+found",
        "/nix",
        "/opt",
        "/root",
        "/run",
        "/sbin",
        "/snap",
        "/srv",
        "/usr",
        "/var",
    },
    "darwin": {
        "/",
        "/Applications",
        "/Library",
        "/Network",
        "/System",
        "/bin",
        "/cores",
        "/etc",
        "/opt",
        "/private",
        "/sbin",
        "/usr",
        "/var",
    },
    "windows": {
        "c:\\program files",
        "c:\\program files (x86)",
        "c:\\programdata",
        "c:\\windows",
    },
}

MACHINE_WIDE_FOLDERS = {
    "linux": {"/home", "/media", "/mnt", "/run/media"},
    "darwin": {"/Users", "/Volumes"},
    "windows": {"c:\\users"},
}

HOME_FOLDERS = {
    "Desktop",
    "Documents",
    "Movies",
    "Music",
    "Pictures",
    "Videos",
    "Library",
    "AppData",
}

TEMPORARY_TREES = {
    "linux": {"/tmp", "/var/tmp", "/dev/shm"},
    "darwin": {"/tmp", "/private/tmp", "/private/var/tmp"},
    "windows": {"c:\\windows\\temp", "c:\\temp"},
}

RAW_STORAGE_TREES = {
    "linux": {"/dev", "/proc", "/sys"},
    "darwin": {"/dev"},
    "windows": set(),
}

CREDENTIAL_BASENAMES = {
    ".env",
    ".pgpass",
    ".netrc",
    ".git-credentials",
    ".npmrc",
    ".pypirc",
    ".boto",
    ".htpasswd",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "kubeconfig",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "authorized_keys",
    "known_hosts",
}

CREDENTIAL_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
CREDENTIAL_DIRS = (".ssh", ".aws", ".gnupg", ".kube", ".config/gcloud")
ENV_SAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")


def normalize_os(os_name: str) -> str:
    """Return ``linux``, ``darwin``, or ``windows``."""
    name = (os_name or "").lower()

    if name in {"darwin", "mac", "macos", "osx"}:
        return "darwin"

    if name in {"windows", "win32", "nt", "cygwin", "msys"}:
        return "windows"

    return "linux"


def classify(path: Path, ctx: EvalContext) -> str:
    """Classify an absolute path into one of the model path classes.

    Precedence is credential, temporary, project root, inside project, system
    tree, raw storage, machine-wide folder, home folder, outside workspace, and
    finally other. Credential material wins even inside system or home trees.
    """
    text = _norm_text(str(path))
    os_name = "windows" if _is_windows_drive_path(text) else normalize_os(ctx.os_name)
    home = _norm_text(str(ctx.home))
    project = _norm_text(str(ctx.project_root))

    if is_credential(path):
        return CREDENTIAL

    if is_temporary(path):
        return TEMPORARY

    if _canon(text) == _canon(project):
        return PROJECT_ROOT

    if _under_text(text, project):
        return OTHER

    if _in_system_tree(text, os_name):
        return SYSTEM_TREE

    if _under_any_text(text, RAW_STORAGE_TREES[os_name]):
        return RAW_STORAGE

    if _under_any_text(text, MACHINE_WIDE_FOLDERS[os_name]) and not _under_text(text, home):
        return MACHINE_WIDE

    relative = _relative_segments(text, home)

    if _under_text(text, home) and (_canon(text) == _canon(home) or _is_home_folder(relative[0])):
        return HOME_FOLDER

    if _under_text(text, home):
        return OUTSIDE_WORKSPACE

    return OTHER


def resolve_path(
    text: str,
    cwd: Path,
    ctx: EvalContext,
    glob_ok: bool = False,
) -> Optional[Path]:
    """Resolve a literal/``~``/glob operand to an absolute path.

    With ``glob_ok`` a pattern resolves to its static prefix, so callers see the
    deepest directory a glob could touch rather than ``None``.
    """
    if not text:
        return None

    text = str(text).strip()

    if not text or "$(" in text or "`" in text:
        return None

    text = _expand_home(text, ctx.home)

    if _has_glob(text):
        if not glob_ok:
            return None

        text = glob_base(text)

    path = Path(text)

    if not _is_absolute_text(text):
        path = Path(cwd) / path

    return _norm(path)


def is_credential(path: Path) -> bool:
    """Whether a path names credential material."""
    text = _clean(str(path))
    name = _basename(text).lower()

    if name.endswith(".pub"):
        return False

    if name in CREDENTIAL_BASENAMES:
        return True

    if name.endswith(CREDENTIAL_SUFFIXES):
        return True

    if re.fullmatch(r"service-account[\w.-]*\.json", name):
        return True

    if name.endswith(".tfvars"):
        return True

    return _under_credential_dir(text)


def is_env_file(path: Path) -> bool:
    """Whether a path names an environment file (excluding samples)."""
    name = _basename(_clean(str(path))).lower()

    if name.endswith(ENV_SAMPLE_SUFFIXES):
        return False

    if name == ".env" or name.startswith(".env.") or name == ".envrc":
        return True

    return name.endswith(".env")


def glob_base(pattern: str) -> str:
    """Return the static prefix of a glob pattern without a trailing separator."""
    match = re.search(r"[*?\[]", pattern)

    if not match:
        return pattern

    prefix = pattern[: match.start()].replace("\\", "/").rstrip("/")

    if prefix:
        return prefix

    return "/" if pattern.startswith(("/", "\\")) else "."


def glob_reaches(pattern: str, target: Path, ctx: EvalContext) -> bool:
    """Whether a glob pattern could match or contain a protected target path.

    A pattern reaches a target when the target sits below the pattern's static
    prefix and the remaining segments match the glob (``**`` spans any depth),
    or when the static prefix itself sits below the target (deleting a parent).
    """
    if not pattern:
        return False

    text = str(pattern).strip()

    if not text or "$(" in text or "`" in text:
        return False

    text = _expand_home(text, ctx.home)
    target_text = _expand_home(str(target), ctx.home)

    if not _is_absolute_text(text):
        text = os.path.join(str(ctx.cwd), text)

    if not _is_absolute_text(target_text):
        target_text = os.path.join(str(ctx.cwd), target_text)

    text = _norm_text(text)
    target_text = _norm_text(target_text)
    static_prefix, glob_segments = _split_glob(text)

    if _under_text(target_text, static_prefix):
        relative = _segments(target_text)[len(_segments(static_prefix)) :]

        if _matches_prefix(glob_segments, relative):
            return True

    return _under_text(static_prefix, target_text)


def is_temporary(path: Path) -> bool:
    """Whether a path lives under any platform temporary tree."""
    text = _norm_text(str(path))
    roots = {root for trees in TEMPORARY_TREES.values() for root in trees}

    return _under_any_text(text, roots)


def is_within(path: Path, root: Path) -> bool:
    """Symlink-safe text containment check without resolving nonexistent paths."""
    path_text = _norm_text(str(path))
    root_text = _norm_text(str(root))

    if _is_fs_root(_canon(root_text)):
        return _under_text(path_text, root_text)

    try:
        common = os.path.commonpath([path_text, root_text])
    except ValueError:
        return _under_text(path_text, root_text)

    return _canon(common) == _canon(root_text)


def _norm(path: Path) -> Path:
    try:
        return Path(os.path.normpath(str(path)))
    except (OSError, ValueError):
        return path


def _norm_text(text: str) -> str:
    cleaned = _clean(text)

    try:
        return _clean(os.path.normpath(cleaned))
    except (OSError, ValueError):
        return cleaned


def _clean(text: str, lower: bool = False) -> str:
    text = str(text).replace("\\", "/")

    if lower:
        text = text.lower()

    text = re.sub(r"/{2,}", "/", text)

    if len(text) > 1:
        text = text.rstrip("/")

    if re.fullmatch(r"[a-z]:", text):
        text = text + "/"

    return text


def _canon(text: str) -> str:
    return _clean(str(text), lower=True)


def _is_windows_drive_path(text: str) -> bool:
    return bool(re.match(r"^[a-z]:/", _canon(text)))


def _is_fs_root(text: str) -> bool:
    return text == "/" or bool(re.fullmatch(r"[a-z]:/", text))


def _under_text(text: str, root: str) -> bool:
    text = _canon(text)
    root = _canon(root)

    if not root:
        return False

    if text == root:
        return True

    if _is_fs_root(root):
        return text.startswith(root)

    return text.startswith(root + "/")


def _under_any_text(text: str, roots: Iterable[str]) -> bool:
    return any(_under_text(text, root) for root in roots)


def _in_system_tree(text: str, os_name: str) -> bool:
    if not _under_any_text(text, SYSTEM_TREES[os_name]):
        return False

    if _under_any_text(text, RAW_STORAGE_TREES[os_name]):
        return False

    return not _under_any_text(text, MACHINE_WIDE_FOLDERS[os_name])


def _relative_segments(text: str, root: str) -> Sequence[str]:
    if not _under_text(text, root) or _canon(text) == _canon(root):
        return []

    return _segments(text)[len(_segments(root)) :]


def _segments(text: str) -> Sequence[str]:
    return [segment for segment in _clean(text).split("/") if segment]


def _is_home_folder(name: str) -> bool:
    lowered = name.lower()

    return any(lowered == folder.lower() for folder in HOME_FOLDERS)


def _basename(text: str) -> str:
    return _clean(text).rstrip("/").rsplit("/", 1)[-1]


def _expand_home(text: str, home: Path) -> str:
    if text == "~":
        return str(home)

    if text.startswith("~/") or text.startswith("~\\"):
        return str(home) + text[1:]

    return text


def _has_glob(text: str) -> bool:
    return any(char in text for char in "*?[")


def _is_absolute_text(text: str) -> bool:
    return text.startswith(("/", "\\")) or bool(re.match(r"[A-Za-z]:[\\/]", text))


def _split_glob(pattern_text: str) -> Tuple[str, Sequence[str]]:
    segments = pattern_text.split("/")
    static: list = []
    index = 0

    for segment in segments:
        if _has_glob(segment):
            break

        static.append(segment)
        index += 1

    prefix = "/".join(static)

    if not prefix:
        prefix = "/" if pattern_text.startswith("/") else "."

    return _clean(prefix), segments[index:]


def _matches_prefix(glob_segments: Sequence[str], names: Sequence[str]) -> bool:
    if not glob_segments:
        return True

    pattern = glob_segments[0]

    if pattern == "**":
        if _matches_prefix(glob_segments[1:], names):
            return True

        return bool(names) and _matches_prefix(glob_segments, names[1:])

    if not names:
        return False

    if fnmatch.fnmatch(names[0], pattern):
        return _matches_prefix(glob_segments[1:], names[1:])

    return False


def _under_credential_dir(text: str) -> bool:
    guarded = "/" + _clean(text).strip("/") + "/"

    return any(f"/{directory}/" in guarded for directory in CREDENTIAL_DIRS)
