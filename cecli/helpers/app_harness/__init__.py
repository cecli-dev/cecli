"""Python client for the ``ce-underscore`` app-harness bridge.

``EXPECTED_BRIDGE_VERSION`` must match the Cargo workspace version, so bump
both together or the client rejects the bridge.
"""

import shutil

from .client import (
    EXPECTED_BRIDGE_VERSION,
    AppClient,
    AppHarnessError,
    BridgeFile,
    BridgeUnavailable,
    VersionMismatch,
    _find_binary,
    discover_bridge_file,
    load_bridge_file,
)
from .keys import chord_to_sendkeys, chords_to_sendkeys
from .models import (
    ActionResult,
    CheckResult,
    DoctorReport,
    Element,
    LaunchResult,
    Rect,
    Snapshot,
    StateInfo,
    Window,
)


def is_app_harness_available():
    """Return True when the app-harness CLI or bridge is available."""

    return (
        shutil.which("app-harness") is not None
        or _find_binary() is not None
        or discover_bridge_file() is not None
    )


__all__ = [
    "EXPECTED_BRIDGE_VERSION",
    "ActionResult",
    "AppClient",
    "AppHarnessError",
    "BridgeFile",
    "BridgeUnavailable",
    "CheckResult",
    "DoctorReport",
    "Element",
    "LaunchResult",
    "Rect",
    "Snapshot",
    "StateInfo",
    "VersionMismatch",
    "Window",
    "chord_to_sendkeys",
    "chords_to_sendkeys",
    "discover_bridge_file",
    "is_app_harness_available",
    "load_bridge_file",
]
