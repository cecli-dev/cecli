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


_DIALOG_CLASS_NAMES = frozenset({"#32770", "nuidialog", "msodlg"})


def _is_dialog_window(item: Any) -> bool:
    """Return True when window metadata identifies a dialog (e.g. Run, Save As)."""

    if isinstance(item, Mapping):
        is_dialog = bool(item.get("dialog"))
        class_name = str(item.get("class_name") or "")
    else:
        is_dialog = bool(getattr(item, "dialog", False))
        class_name = str(getattr(item, "class_name", "") or "")

    if is_dialog:
        return True

    lowered = class_name.strip().lower()
    return bool(lowered) and (lowered in _DIALOG_CLASS_NAMES or "dialog" in lowered)


def _list_backend_windows_with_dialog(
    backend: Any,
) -> tuple[Optional[list[str]], Optional[str], bool]:
    """Return ``(visible_titles, active_title, active_is_dialog)`` from ``backend.windows()``."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return None, None, False

    try:
        raw_windows = list_fn()
    except Exception:
        return None, None, False

    if not raw_windows:
        return None, None, False

    titles: list[str] = []
    active: Optional[str] = None
    active_is_dialog = False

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
            active_is_dialog = _is_dialog_window(item)

        if len(titles) < _VISIBLE_WINDOWS_LIMIT:
            titles.append(label)

    return (titles or None), active, active_is_dialog


def _resolve_window_target(backend: Any, query: str) -> tuple[str, str]:
    """Match ``query`` against ``backend.windows()`` and return ``(selector, label)``."""

    list_fn = getattr(backend, "windows", None)

    if not callable(list_fn):
        return query, query

    try:
        raw_windows = list_fn()
    except Exception:
        return query, query

    needle = _strip_invisible(query).lower()
    needle_stem = _process_stem(needle)
    suffix_needle = _extract_title_suffix(needle)
    tiers: dict[str, Optional[tuple[str, str]]] = {
        "handle": None,
        "exact_title": None,
        "exact_process": None,
        "title_suffix": None,
        "process_substring": None,
        "title_substring_non_browser": None,
        "title_substring_browser": None,
    }
    suffix_matches: list[tuple[str, str]] = []
    title_substring_matches: list[tuple[str, str, bool, int]] = []

    for item in raw_windows or ():
        if isinstance(item, Mapping):
            handle = str(item.get("handle") or "").strip()
            title = str(item.get("title") or "").strip()
            process = str(item.get("process_name") or "").strip()
            is_fg = bool(item.get("foreground"))
        else:
            handle = str(getattr(item, "handle", "") or "").strip()
            title = str(getattr(item, "title", "") or "").strip()
            process = str(getattr(item, "process_name", "") or "").strip()
            is_fg = bool(getattr(item, "foreground", False))

        selector = handle or title or process
        label = title or process or handle

        if not selector:
            continue

        title_lower = _strip_invisible(title).lower()
        process_lower = _strip_invisible(process).lower()
        proc_stem = _process_stem(process_lower)
        title_suffix = _extract_title_suffix(title_lower)

        if query == handle and tiers["handle"] is None:
            tiers["handle"] = (selector, label)
            break

        if title_lower and title_lower == needle and tiers["exact_title"] is None:
            tiers["exact_title"] = (selector, label)

        if proc_stem and proc_stem == needle_stem and tiers["exact_process"] is None:
            tiers["exact_process"] = (selector, label)

        if title_suffix and title_suffix == needle and tiers["title_suffix"] is None:
            tiers["title_suffix"] = (selector, label)

        if (
            needle_stem
            and proc_stem
            and needle_stem in proc_stem
            and tiers["process_substring"] is None
        ):
            tiers["process_substring"] = (selector, label)

        if needle and needle in title_lower:
            is_browser = proc_stem in _BROWSER_PROCESS_STEMS
            bucket = "title_substring_browser" if is_browser else "title_substring_non_browser"
            rank = 1 if is_browser else 0
            title_substring_matches.append((selector, label, is_fg, rank))

            if tiers[bucket] is None:
                tiers[bucket] = (selector, label)

        if suffix_needle and (suffix_needle in title_lower or suffix_needle in process_lower):
            suffix_matches.append((selector, label))

    if len(title_substring_matches) > 1:
        active_matches = [match for match in title_substring_matches if match[2]]
        non_active_matches = [match for match in title_substring_matches if not match[2]]

        if active_matches and non_active_matches:
            best = min(non_active_matches, key=lambda match: match[3])
            return best[0], best[1]

    for key in (
        "handle",
        "exact_title",
        "exact_process",
        "title_suffix",
        "process_substring",
        "title_substring_non_browser",
        "title_substring_browser",
    ):
        match = tiers[key]

        if match is not None:
            return match

    if len(suffix_matches) == 1:
        return suffix_matches[0]

    return query, query


_BROWSER_PROCESS_STEMS = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi"})
_INVISIBLE_CHARS_TRANS = str.maketrans("", "", "\u200b\u200c\u200d\u2060\ufeff")


def _strip_invisible(value: str) -> str:
    return value.translate(_INVISIBLE_CHARS_TRANS)


def _process_stem(name: str) -> str:
    lowered = name.strip().lower()

    if lowered.endswith(".exe"):
        return lowered[:-4]

    return lowered


def _extract_title_suffix(title: str) -> str:
    for sep in (" - ", " \u2014 "):
        if sep in title:
            return title.rsplit(sep, 1)[-1].strip()

    return ""
