"""Persistent desktop workspace configuration backed by cecli YAML files.

Workspaces live in `~/.cecli/desktop.yml` as a top-level `folders` list, kept
separate from the CLI config; writes go there atomically and preserve every
unrelated key. Legacy sources (`desktop.folders` in `~/.cecli/conf.yml` and the
project-local `<workspace>/.cecli/conf.yml`) are read only when desktop.yml has
no folders. Other settings still merge global then project (project wins).

`CECLI_DESKTOP_CONF_FILE` overrides the project config path,
`CECLI_DESKTOP_GLOBAL_CONF` overrides the global config path, and
`CECLI_DESKTOP_FOLDERS_FILE` overrides the desktop.yml path (used by tests).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml


def _default_global_path() -> Path:
    override = os.environ.get("CECLI_DESKTOP_GLOBAL_CONF")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cecli" / "conf.yml"


def _default_desktop_path() -> Path:
    override = os.environ.get("CECLI_DESKTOP_FOLDERS_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cecli" / "desktop.yml"


def _default_project_path(workspace: Path) -> Path:
    override = os.environ.get("CECLI_DESKTOP_CONF_FILE")
    if override:
        return Path(override).expanduser()
    return workspace / ".cecli" / "conf.yml"


def global_conf_file() -> Path:
    """The global cecli config file, honoring ``CECLI_DESKTOP_GLOBAL_CONF``."""
    return _default_global_path()


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read one YAML mapping, treating a missing or broken file as empty."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_dump(path: Path, data: dict[str, Any]) -> None:
    """Write YAML via a sibling temp file so a crash never truncates conf.yml."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False, suffix=".tmp"
    )
    try:
        with handle:
            yaml.safe_dump(data, handle, sort_keys=False, default_flow_style=False)
        os.replace(handle.name, path)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def _string_mapping(value: Any) -> dict[str, str]:
    """Return the string-valued entries of a mapping, ignoring other shapes."""
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(item).strip()
        for key, item in value.items()
        if isinstance(item, (str, int, float)) and str(item).strip()
    }


def _key_bindings_from_config(config: dict[str, Any]) -> dict[str, str]:
    """Find the TUI key bindings nested in one merged cecli config."""
    for section_name in ("tui-config", "tui_config", "tui"):
        section = config.get(section_name)
        if not isinstance(section, dict):
            continue
        for field in ("key_bindings", "key-bindings"):
            bindings = _string_mapping(section.get(field))
            if bindings:
                return bindings
    return {}


def _normalize_entry(entry: Any) -> dict[str, Any] | None:
    """Return a `{path, name}` entry, or None when the shape is unusable."""
    if isinstance(entry, str):
        raw_path, name, enabled = entry, None, True
    elif isinstance(entry, dict):
        raw_path, name = entry.get("path"), entry.get("name")
        enabled = entry.get("enable_on_startup")
    else:
        return None

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None

    path = os.path.abspath(os.path.expanduser(raw_path.strip()))
    display = name.strip() if isinstance(name, str) and name.strip() else Path(path).name or path
    return {
        "path": path,
        "name": display,
        "enable_on_startup": enabled if isinstance(enabled, bool) else True,
    }


def workspace_state(entry: dict[str, Any]) -> dict[str, Any]:
    """Annotate one entry with whether its directory currently exists."""
    path = entry.get("path") or ""
    valid = bool(path) and os.path.isdir(path)
    state = dict(entry)
    state["valid"] = valid
    if not valid:
        state["error"] = f"Workspace does not exist: {path}"
    return state


class ConfStore:
    """Read and mutate the `folders` list in `~/.cecli/desktop.yml`."""

    def __init__(
        self,
        workspace: str | Path,
        global_path: str | Path | None = None,
        project_path: str | Path | None = None,
        desktop_path: str | Path | None = None,
    ) -> None:
        resolved = Path(os.path.abspath(os.path.expanduser(str(workspace))))
        self.workspace = resolved
        self.global_path = Path(global_path).expanduser() if global_path else _default_global_path()
        self.project_path = (
            Path(project_path).expanduser() if project_path else _default_project_path(resolved)
        )
        self.desktop_path = (
            Path(desktop_path).expanduser() if desktop_path else _default_desktop_path()
        )

    def ensure_files(self) -> None:
        """Create empty global and desktop config files when they are missing."""
        for path in (self.global_path, self.desktop_path):
            if path.exists():
                continue

            try:
                _atomic_dump(path, {})
            except OSError:
                pass

    def config(self) -> dict[str, Any]:
        """The shallow-merged config, project values replacing global ones."""
        merged = _read_yaml(self.global_path)
        merged.update(_read_yaml(self.project_path))
        return merged

    def model(self) -> str | None:
        """The configured default model, if any."""
        config = self.config()
        model = config.get("model") or config.get("agent-model")
        return model if isinstance(model, str) and model.strip() else None

    def theme(self) -> str | None:
        """The desktop light/dark theme stored at the top level of desktop.yml."""
        return _normalize_theme(_read_yaml(self.desktop_path).get("theme"))

    def set_theme(self, theme: str) -> dict[str, Any]:
        """Persist the desktop theme in desktop.yml, preserving other keys."""
        normalized = _normalize_theme(theme)
        if normalized is None:
            raise ValueError(f"Unsupported theme: {theme!r}")

        data = _read_yaml_for_write(self.desktop_path)
        if data is None:
            raise ValueError("desktop.yml is not valid YAML; refusing to overwrite it")

        data["theme"] = normalized
        _atomic_dump(self.desktop_path, data)
        return {"theme": normalized}

    def key_bindings(self) -> dict[str, str]:
        """Desktop key bindings, copied once from the TUI config when absent.

        The whole `tui-config.key_bindings` mapping is mirrored into the
        top-level `key-bindings` section of desktop.yml so the desktop can grow
        into the remaining bindings without another config source. A section
        already present in desktop.yml wins and is never overwritten.
        """
        data = _read_yaml(self.desktop_path)
        existing = _string_mapping(data.get("key-bindings"))
        if existing:
            return existing

        bindings = _key_bindings_from_config(self.config())
        if not bindings:
            return {}

        data["key-bindings"] = bindings
        _atomic_dump(self.desktop_path, data)
        return bindings

    def browser_config(self) -> dict[str, Any]:
        """Browser bridge options from cecli config and desktop.yml."""
        from cecli.helpers.browser import parse_browser_config

        config = parse_browser_config(_read_yaml(self.global_path).get("browser"))
        config.update(parse_browser_config(_read_yaml(self.project_path).get("browser")))
        desktop = parse_browser_config(_read_yaml(self.desktop_path).get("browser"))
        if desktop:
            config.update(desktop)
        return config

    def browser_settings(self) -> dict[str, Any]:
        """Desktop browser options from the top-level `browser` section."""
        data = _read_yaml(self.desktop_path)
        browser = data.get("browser")
        if not isinstance(browser, dict):
            return {"launch_on_startup": False}
        return {"launch_on_startup": _as_bool(browser.get("launch_on_startup"))}

    def ensure_browser_settings(self) -> dict[str, Any]:
        """Write the default `browser` section when desktop.yml lacks one.

        A desktop.yml that cannot be parsed as a mapping is left untouched so a
        broken file is never replaced by the defaults.
        """
        data = _read_yaml_for_write(self.desktop_path)
        if data is None:
            return {"launch_on_startup": False}

        browser = data.get("browser")
        if not isinstance(browser, dict):
            browser = {}
        if "launch_on_startup" in browser:
            return {"launch_on_startup": _as_bool(browser.get("launch_on_startup"))}

        browser["launch_on_startup"] = False
        data["browser"] = browser
        try:
            _atomic_dump(self.desktop_path, data)
        except OSError:
            pass
        return {"launch_on_startup": False}

    def set_browser_launch_on_startup(self, enabled: bool) -> dict[str, Any]:
        """Persist the browser launch preference in desktop.yml.

        Raises ValueError instead of overwriting a desktop.yml that cannot be
        parsed as a mapping.
        """
        data = _read_yaml_for_write(self.desktop_path)
        if data is None:
            raise ValueError("desktop.yml is not valid YAML; refusing to overwrite it")

        browser = data.get("browser")
        if not isinstance(browser, dict):
            browser = {}
        browser["launch_on_startup"] = bool(enabled)
        data["browser"] = browser
        _atomic_dump(self.desktop_path, data)
        return {"launch_on_startup": bool(enabled)}

    def workspaces(self) -> list[dict[str, Any]]:
        """Configured folders in file order, with invalid entries still present."""
        folders = self._top_folders_from(self.desktop_path)
        if folders is None:
            folders = self._folders_from(self.global_path)
        if folders is None:
            folders = self._folders_from(self.project_path)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in folders if isinstance(folders, list) else []:
            entry = _normalize_entry(raw)
            if entry is None:
                continue
            key = os.path.realpath(entry["path"])
            if key in seen:
                continue
            seen.add(key)
            entries.append(entry)
        return entries

    def workspace_states(self) -> list[dict[str, Any]]:
        """Configured folders annotated with `valid`/`error`."""
        return [workspace_state(entry) for entry in self.workspaces()]

    def add_workspace(
        self,
        path: str,
        name: str | None = None,
        enable_on_startup: bool | None = None,
    ) -> dict[str, Any]:
        """Validate, persist and return one new folder entry."""
        entries = self.workspaces()
        entry = _normalize_entry(
            {
                "path": path,
                "name": name,
                "enable_on_startup": (
                    not entries if enable_on_startup is None else bool(enable_on_startup)
                ),
            }
        )
        if entry is None:
            raise ValueError("A workspace path is required")
        if not os.path.isdir(entry["path"]):
            raise ValueError(f"Workspace does not exist: {entry['path']}")

        entries = self.workspaces()
        real = os.path.realpath(entry["path"])
        existing = next((item for item in entries if os.path.realpath(item["path"]) == real), None)
        if existing is not None:
            if name:
                existing["name"] = entry["name"]
            if enable_on_startup is not None:
                existing["enable_on_startup"] = bool(enable_on_startup)
            self._write_workspaces(entries)
            return existing

        entries.append(entry)
        self._write_workspaces(entries)
        return entry

    def update_workspace(
        self,
        path: str,
        name: str | None = None,
        enable_on_startup: bool | None = None,
    ) -> dict[str, Any]:
        """Update one folder's name/startup flag, or raise when it is unknown."""
        real = os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
        entries = self.workspaces()
        entry = next((item for item in entries if os.path.realpath(item["path"]) == real), None)
        if entry is None:
            raise ValueError("Unknown workspace")
        if name is not None:
            normalized = _normalize_entry({"path": entry["path"], "name": name})
            entry["name"] = normalized["name"] if normalized else entry["name"]
        if enable_on_startup is not None:
            entry["enable_on_startup"] = bool(enable_on_startup)
        self._write_workspaces(entries)
        return entry

    def remove_workspace(self, path: str) -> bool:
        """Drop the folder whose real path matches ``path``; returns whether it existed."""
        real = os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
        entries = self.workspaces()
        kept = [item for item in entries if os.path.realpath(item["path"]) != real]
        if len(kept) == len(entries):
            return False
        self._write_workspaces(kept)
        return True

    def set_workspaces(self, entries: list[dict[str, Any]]) -> None:
        """Replace the folder list, preserving unrelated config keys."""
        self._write_workspaces(entries)

    def _write_workspaces(self, entries: list[dict[str, Any]]) -> None:
        """Persist exactly the given entries to `~/.cecli/desktop.yml`."""
        data = _read_yaml_for_write(self.desktop_path)
        if data is None:
            raise ValueError("desktop.yml is not valid YAML; refusing to overwrite it")
        data["folders"] = [
            {
                "path": item["path"],
                "name": item.get("name") or Path(item["path"]).name,
                "enable_on_startup": bool(item.get("enable_on_startup", True)),
            }
            for item in entries
        ]
        _atomic_dump(self.desktop_path, data)

    def _top_folders_from(self, path: Path) -> list[Any] | None:
        """The top-level `folders` list in desktop.yml, or None when absent."""
        folders = _read_yaml(path).get("folders")
        return folders if isinstance(folders, list) else None

    def _folders_from(self, path: Path) -> list[Any] | None:
        """The legacy `desktop.folders` list in a conf.yml, or None when absent."""
        desktop = _read_yaml(path).get("desktop")
        folders = desktop.get("folders") if isinstance(desktop, dict) else None
        return folders if isinstance(folders, list) else None


def _normalize_theme(value: Any) -> str | None:
    """Return `dark` or `light` for a stored theme value."""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("dark", "light"):
            return normalized
    return None


def _as_bool(value: Any) -> bool:
    """Interpret YAML/JSON truthy values without treating "false" as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _read_yaml_for_write(path: Path) -> dict[str, Any] | None:
    """Read the mapping an update will rewrite, or None when it is unusable."""
    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError):
        return None

    return data if isinstance(data, dict) else None
