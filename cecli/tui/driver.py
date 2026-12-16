"""Driver-level mouse gating for the cecli TUI.

JetBrains' JediTerm splits SGR mouse-report sequences (YouTrack IJPL-232482),
which Textual's parser then reissues as garbage keyboard input. The TUI
disables mouse reporting in JetBrains terminals to avoid that failure mode.
"""

import os

from textual.driver import Driver


def jetbrains_terminal() -> bool:
    """Return True when running inside a JetBrains IDE terminal.

    JetBrains terminals set ``TERMINAL_EMULATOR`` to a value like
    ``JetBrains-JediTerm`` (the marker JetBrains' own IJPL-232482
    workaround snippet checks).
    """
    return "jetbrains" in os.environ.get("TERMINAL_EMULATOR", "").lower()


def mouse_safe_driver_class(base: type[Driver], mouse_enabled: bool) -> type[Driver]:
    """Return a subclass of *base* that gates mouse-report escape sequences.

    When ``mouse_enabled`` is False, ``_enable_mouse_support`` and
    ``_disable_mouse_support`` become no-ops so no mouse-mode sequences are
    ever emitted and nothing needs restoring on exit. When True, both methods
    delegate to the base driver, preserving stock behavior byte-for-byte.
    """

    # Dynamic subclass of the platform driver Textual selected (WindowsDriver,
    # LinuxDriver, ...). mypy cannot verify a base it does not know statically.
    class CecliDriver(base):  # type: ignore[misc]
        """The platform driver with cecli's mouse gating applied."""

        def _enable_mouse_support(self) -> None:
            if not mouse_enabled:
                return
            super()._enable_mouse_support()

        def _disable_mouse_support(self) -> None:
            if not mouse_enabled:
                return
            super()._disable_mouse_support()

    return CecliDriver
