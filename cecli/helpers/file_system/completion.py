"""Single-directory path completion shared by the TUI, commands and ACP."""

from pathlib import Path


def directory_completions(
    prefix: str,
    root: Path | str,
    include_files: bool = True,
    include_directories: bool = True,
    match_prefix: bool = False,
    hidden: bool | None = True,
) -> list[str]:
    """Complete *prefix* by reading exactly one directory layer.

    Works for relative, absolute, ``./``, ``../``, ``~/`` prefixes and their
    Windows variants, so callers never need to scan an entire file index to
    complete a path that points at a directory.

    Args:
        prefix: Partial path typed by the user.
        root: Directory that relative prefixes resolve against.
        include_files: Include regular files in the results.
        include_directories: Include directories, with a trailing separator.
        match_prefix: Match the typed name as a prefix instead of a substring.
        hidden: ``True`` shows dotfiles, ``False`` hides them, ``None`` shows
            them only when the typed name itself starts with a dot.

    Returns:
        Sorted completion strings. Directories end with the separator used by
        *prefix* so a second completion drills into them.
    """
    root = Path(root)
    split_at = max(prefix.rfind("/"), prefix.rfind("\\"))

    if split_at == -1:
        separator = "/"
        path_prefix = ""
        name_prefix = prefix
        dir_text = prefix if prefix in (".", "..", "~") else ""
    else:
        separator = prefix[split_at]
        path_prefix = prefix[: split_at + 1]
        name_prefix = prefix[split_at + 1 :]
        dir_text = path_prefix.rstrip("/\\")

    if split_at == -1 and include_directories and name_prefix in ("~", ".."):
        return [name_prefix + "/"]

    search_dir = _resolve_directory(dir_text or path_prefix, root)

    if search_dir is None:
        return []

    name_lower = name_prefix.lower()
    completions = []

    try:
        for entry in search_dir.iterdir():
            name = entry.name

            if name.startswith(".") and not _include_hidden(name_prefix, hidden):
                continue

            candidate = name.lower()

            if name_lower:
                if match_prefix and not candidate.startswith(name_lower):
                    continue
                if not match_prefix and name_lower not in candidate:
                    continue

            is_dir = entry.is_dir()

            if is_dir and not include_directories:
                continue
            if not is_dir and not include_files:
                continue

            completions.append(path_prefix + name + (separator if is_dir else ""))
    except (PermissionError, OSError):
        return []

    return sorted(completions)


def _include_hidden(name_prefix: str, hidden: bool | None) -> bool:
    """Decide whether hidden entries belong in the results."""
    if hidden is None:
        return name_prefix.startswith(".")

    return hidden


def _resolve_directory(dir_text: str, root: Path) -> Path | None:
    """Resolve the directory portion of a completion prefix against *root*."""
    if not dir_text:
        return root

    try:
        dir_path = Path(dir_text).expanduser()
    except (OSError, RuntimeError):
        return None

    if dir_path.is_absolute():
        return dir_path

    return root / dir_path
