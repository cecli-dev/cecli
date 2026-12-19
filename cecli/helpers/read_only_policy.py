"""Read-only / never-edit path policy enforcement.

Evaluates configured file paths, directories, and gitwildmatch/glob patterns
lazily on demand so protected files do not consume context tokens at startup,
cannot be edited by any coder/tool, and are added strictly as read-only when
requested.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pathspec

_GLOB_CHARS = ("*", "?", "[")


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in _GLOB_CHARS)


def _norm_abs(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def _case_norm(text: str) -> str:
    return text.lower() if os.name == "nt" else text


def _to_abs_match_key(path_str: str) -> str:
    """Normalize an absolute path/pattern to a forward-slash key for glob matching."""
    key = path_str.replace("\\", "/")
    if key.startswith("/"):
        key = key.lstrip("/")
    return _case_norm(key)


def extract_security_read_only_paths(security_config: Any) -> list[str]:
    """Extract read-only path patterns from a security_config dict or JSON string.

    Supports:
    - ``security-config.read-only-paths`` / ``security-config.read_only_paths``
    - ``security-config.filesystem.readonlyPaths`` / ``readonly-paths``
    """
    if security_config is None or security_config == "":
        return []

    data = security_config
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return []

    if not isinstance(data, Mapping):
        return []

    raw_entries: list[Any] = []

    for key in ("read-only-paths", "read_only_paths"):
        val = data.get(key)
        if val is not None:
            raw_entries.append(val)

    filesystem = data.get("filesystem")
    if isinstance(filesystem, Mapping):
        for key in ("readonlyPaths", "readonly-paths", "read_only_paths"):
            val = filesystem.get(key)
            if val is not None:
                raw_entries.append(val)

    patterns: list[str] = []
    for entry in raw_entries:
        if isinstance(entry, str):
            stripped = entry.strip()
            if stripped:
                patterns.append(stripped)
        elif isinstance(entry, (list, tuple, set)):
            for item in entry:
                if isinstance(item, str) and item.strip():
                    patterns.append(item.strip())

    return patterns


class ReadOnlyPathPolicy:
    """Lazy read-only and hard never-edit path matcher.

    Supports:
    - Relative file/directory paths and gitwildmatch patterns (e.g. ``config/prod.yml``,
      ``docs/``, ``**/*.lock``, ``!docs/scratch.md``)
    - Root-anchored paths (``./README.md`` or ``/README.md``)
    - Absolute file/directory paths and absolute glob patterns (including ``~`` expansion)
    - Non-existent paths (blocks creating new files inside protected directories/globs)
    """

    def __init__(self, patterns: Iterable[str] | None = None, root: str | Path | None = None):
        self.root = os.path.realpath(os.path.abspath(str(root))) if root else os.path.realpath(os.getcwd())
        self._root_norm = os.path.normcase(self.root)

        cleaned: list[str] = []
        seen: set[str] = set()
        for pat in patterns or ():
            if not isinstance(pat, str):
                continue
            s = pat.strip()
            if not s or s.startswith("#"):
                continue
            if s not in seen:
                seen.add(s)
                cleaned.append(s)

        self.patterns: tuple[str, ...] = tuple(cleaned)
        self._rel_spec: pathspec.PathSpec | None = None
        self._abs_literals: tuple[str, ...] = ()
        self._abs_glob_spec: pathspec.PathSpec | None = None

        self._compile()

    def _compile(self) -> None:
        rel_patterns: list[str] = []
        abs_literals: list[str] = []
        abs_globs: list[str] = []

        for raw in self.patterns:
            if raw.startswith("!"):
                neg_body = raw[1:].replace("\\", "/")
                if neg_body.startswith("./"):
                    neg_body = "/" + neg_body[2:]
                rel_patterns.append("!" + _case_norm(neg_body))
                continue

            expanded = os.path.expanduser(raw)
            is_abs = Path(expanded).is_absolute()

            if is_abs:
                if _has_glob(expanded):
                    # Try converting an in-root absolute glob to a root-anchored relative glob
                    norm_expanded = os.path.normcase(expanded.replace("\\", "/"))
                    norm_root_posix = self._root_norm.replace("\\", "/").rstrip("/")
                    if norm_expanded.startswith(norm_root_posix + "/"):
                        rel_glob = norm_expanded[len(norm_root_posix) :]
                        rel_patterns.append(_case_norm(rel_glob))
                    else:
                        abs_globs.append(_to_abs_match_key(expanded))
                else:
                    norm_entry = _norm_abs(expanded)
                    in_root = norm_entry == self._root_norm or norm_entry.startswith(
                        self._root_norm + os.sep
                    )
                    if in_root:
                        rel_part = os.path.relpath(norm_entry, self._root_norm).replace("\\", "/")
                        if rel_part == ".":
                            rel_patterns.append("**")
                        else:
                            rel_patterns.append("/" + _case_norm(rel_part))
                    else:
                        abs_literals.append(norm_entry)
                        # On POSIX, a leading '/' like '/README.md' may also be intended as a
                        # repo-root-anchored gitignore pattern when it does not exist on disk.
                        if (
                            os.name != "nt"
                            and raw.startswith("/")
                            and not os.path.exists(expanded)
                        ):
                            rel_patterns.append(_case_norm(raw))
                continue

            rel_pat = raw.replace("\\", "/")
            if rel_pat.startswith("./"):
                rel_pat = "/" + rel_pat[2:]
            rel_patterns.append(_case_norm(rel_pat))

        if rel_patterns:
            self._rel_spec = pathspec.PathSpec.from_lines(
                pathspec.patterns.GitWildMatchPattern, rel_patterns
            )
        if abs_literals:
            self._abs_literals = tuple(abs_literals)
        if abs_globs:
            self._abs_glob_spec = pathspec.PathSpec.from_lines(
                pathspec.patterns.GitWildMatchPattern, abs_globs
            )

    @property
    def is_empty(self) -> bool:
        return not self.patterns

    def _resolve_target(self, path: str | Path) -> str:
        raw_str = os.path.expanduser(str(path))
        if Path(raw_str).is_absolute():
            return _norm_abs(raw_str)
        return _norm_abs(os.path.join(self.root, raw_str))

    def matches(self, path: str | Path | None) -> bool:
        """Return True if ``path`` is protected by this read-only policy."""
        if self.is_empty or not path:
            return False

        target_norm = self._resolve_target(path)

        # 1. Check relative gitwildmatch spec if target lies within root.
        if self._rel_spec is not None and (
            target_norm == self._root_norm or target_norm.startswith(self._root_norm + os.sep)
        ):
            rel_posix = os.path.relpath(target_norm, self._root_norm).replace("\\", "/")
            if rel_posix != "." and not rel_posix.startswith(".."):
                if self._rel_spec.match_file(_case_norm(rel_posix)):
                    return True

        # 2. Check literal absolute paths / directory containment (outside root).
        for entry in self._abs_literals:
            if target_norm == entry or target_norm.startswith(entry + os.sep):
                return True

        # 3. Check absolute glob patterns (outside root).
        if self._abs_glob_spec is not None:
            if self._abs_glob_spec.match_file(_to_abs_match_key(target_norm)):
                return True

        return False


def is_coder_read_only_path(coder: Any, path: str | Path | None) -> bool:
    """Safely check whether ``path`` matches ``coder.read_only_policy``.

    Uses an explicit ``isinstance`` guard so test doubles / ``MagicMock``
    coders without a real policy evaluate to ``False``.
    """
    policy = getattr(coder, "read_only_policy", None)
    if not isinstance(policy, ReadOnlyPathPolicy) or policy.is_empty:
        return False
    return policy.matches(path)

