"""Window-list parsing and target-resolution helpers."""

from __future__ import annotations

from typing import Any, Mapping, Optional

_VISIBLE_WINDOWS_LIMIT = 20


def _list_backend_windows(backend: Any) -> tuple[Optional[list[str]], Optional[str]]:
    """Return ``(visible_titles, active_title)`` from ``backend.windows()`` if available."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return None, None

    try:
        raw_windows = list_fn()
    except Exception:
        return None, None

    if not raw_windows:
        return None, None

    titles: list[str] = []
    active: Optional[str] = None

    for item in raw_windows:
        if isinstance(item, Mapping):
            title = str(item.get("title") or "").strip()
            process = str(item.get("process_name") or "").strip()
            is_fg = bool(item.get("foreground"))
        else:
            title = str(getattr(item, "title", "") or "").strip()
            process = str(getattr(item, "process_name", "") or "").strip()
            is_fg = bool(getattr(item, "foreground", False))

        label = title or process

        if not label:
            continue

        if is_fg and active is None:
            active = label

        if len(titles) < _VISIBLE_WINDOWS_LIMIT:
            titles.append(label)

    return (titles or None), active


def _resolve_window_target(backend: Any, query: str) -> tuple[str, str]:
    """Match ``query`` against ``backend.windows()`` and return ``(selector, label)``."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return query, query

    try:
        raw_windows = list_fn()
    except Exception:
        return query, query

    needle = query.lower()
    exact_match: Optional[tuple[str, str]] = None
    substring_match: Optional[tuple[str, str]] = None
    suffix_needle = needle.rsplit(" - ", 1)[-1].strip() if " - " in needle else ""
    suffix_matches: list[tuple[str, str]] = []

    for item in raw_windows or ():
        if isinstance(item, Mapping):
            handle = str(item.get("handle") or "").strip()
            title = str(item.get("title") or "").strip()
            process = str(item.get("process_name") or "").strip()
        else:
            handle = str(getattr(item, "handle", "") or "").strip()
            title = str(getattr(item, "title", "") or "").strip()
            process = str(getattr(item, "process_name", "") or "").strip()

        selector = handle or title or process
        label = title or process or handle

        if not selector:
            continue

        if (
            query in (handle, title, process)
            or (title and title.lower() == needle)
            or (process and process.lower() == needle)
        ):
            exact_match = (selector, label)
            break

        if substring_match is None and (needle in title.lower() or needle in process.lower()):
            substring_match = (selector, label)

        if suffix_needle and (suffix_needle in title.lower() or suffix_needle in process.lower()):
            suffix_matches.append((selector, label))

    if exact_match is not None:
        return exact_match

    if substring_match is not None:
        return substring_match

    if len(suffix_matches) == 1:
        return suffix_matches[0]

    return query, query
