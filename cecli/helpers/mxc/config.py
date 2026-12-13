"""Parsing for the ``security-config.mxc`` section."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from .errors import MxcError


@dataclass(frozen=True)
class MxcConfig:
    """Parsed ``security-config.mxc`` section."""

    enabled: bool
    executable: str | None
    request: dict | None
    request_path: str | None
    bootstrap: bool = True
    version: str | None = None


def load_security_config(value) -> dict:
    """Normalize a security-config mapping or JSON string to a dict."""
    if isinstance(value, Mapping):
        return dict(value)

    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}

        if isinstance(parsed, Mapping):
            return dict(parsed)

    return {}


def parse_mxc_config(security_config) -> MxcConfig | None:
    """Return the parsed MXC config, or ``None`` when MXC is not enabled.

    Raises :class:`MxcError` for structurally invalid sections that are
    enabled, so misconfiguration fails closed rather than silently running
    commands on the host.
    """
    if isinstance(security_config, str):
        security_config = load_security_config(security_config)

    if not isinstance(security_config, Mapping):
        return None

    section = security_config.get("mxc")

    if section is None or section is False:
        return None

    if section is True:
        raise MxcError(
            "security-config.mxc must be a mapping with 'enabled', 'request' or "
            "'request_path'; a bare boolean is not supported."
        )

    if not isinstance(section, Mapping):
        raise MxcError("security-config.mxc must be a mapping.")

    enabled = section.get("enabled", False)

    if not enabled:
        return None

    executable = section.get("executable")

    if executable is not None and not isinstance(executable, str):
        raise MxcError("mxc.executable must be a string path or null.")

    request = section.get("request")
    request_path = section.get("request_path", section.get("request-path"))

    if request is not None and request_path is not None:
        raise MxcError("mxc.request and mxc.request_path are mutually exclusive; set only one.")

    if request is None and request_path is None:
        raise MxcError("mxc.enabled is true but neither mxc.request nor mxc.request_path is set.")

    if request is not None and not isinstance(request, Mapping):
        raise MxcError("mxc.request must be a mapping (an MXC container request).")

    if request_path is not None and not isinstance(request_path, str):
        raise MxcError("mxc.request_path must be a string path.")

    bootstrap = section.get("bootstrap", True)

    if not isinstance(bootstrap, bool):
        raise MxcError("mxc.bootstrap must be a boolean.")

    version = section.get("version")

    if version is not None and not isinstance(version, str):
        raise MxcError("mxc.version must be a string or null.")

    return MxcConfig(
        enabled=True,
        executable=executable,
        request=dict(request) if request is not None else None,
        request_path=request_path,
        bootstrap=bootstrap,
        version=version,
    )
