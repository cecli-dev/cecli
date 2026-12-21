"""Daily per-model cache for the LALC mode-family probe result."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional

DEFAULT_CACHE_PATH = Path.home() / ".cecli" / "computer_use" / "probe_cache.json"
DEFAULT_TTL_S = 24 * 3600


def load_cached_mode_family(
    api: Any,
    model_name: Any,
    *,
    ttl_s: int = DEFAULT_TTL_S,
    cache_path: Optional[Path] = None,
) -> Optional[str]:
    """Return the cached mode family for ``(api, model_name)`` if unexpired."""

    entries = _read_entries(_resolve_cache_path(cache_path))

    if entries is None:
        return None

    entry = entries.get(_cache_key(api, model_name))

    if not isinstance(entry, Mapping):
        return None

    timestamp = entry.get("timestamp")

    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
        return None

    if time.time() - float(timestamp) > max(0, int(ttl_s)):
        return None

    mode_family = entry.get("mode_family")

    if not isinstance(mode_family, str) or not mode_family:
        return None

    return mode_family


def save_cached_mode_family(
    api: Any,
    model_name: Any,
    mode_family: str,
    *,
    rmse_pct: Optional[Mapping[str, Any]] = None,
    ttl_s: int = DEFAULT_TTL_S,
    cache_path: Optional[Path] = None,
) -> None:
    """Atomically persist the probe result for ``(api, model_name)``."""

    path = _resolve_cache_path(cache_path)
    entries = _read_entries(path) or {}
    entry: dict[str, Any] = {
        "timestamp": time.time(),
        "mode_family": str(mode_family),
    }

    if rmse_pct is not None:
        entry["rmse_pct"] = {str(key): value for key, value in rmse_pct.items()}

    entries[_cache_key(api, model_name)] = entry
    payload = {"version": 1, "entries": entries}

    try:
        _write_cache_atomic(path, payload)
    except Exception:
        return


def _resolve_cache_path(cache_path: Optional[Path]) -> Path:
    if cache_path is None:
        return DEFAULT_CACHE_PATH

    return Path(cache_path).expanduser()


def _cache_key(api: Any, model_name: Any) -> str:
    return json.dumps(
        [_key_part(api), _key_part(model_name)],
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _key_part(value: Any) -> str:
    if value is None:
        return ""

    return str(value)


def _read_entries(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None

    if not isinstance(data, Mapping):
        return None

    entries = data.get("entries")

    if not isinstance(entries, Mapping):
        return None

    return dict(entries)


def _write_cache_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )

    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")

        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass

        raise
