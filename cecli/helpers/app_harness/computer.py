"""Adapters connecting the computer-use goal loop to the app-harness screen API."""

from __future__ import annotations

from typing import Any, Callable, Optional

from cecli.helpers.computer_use.goal_loop import GoalLoop
from cecli.helpers.computer_use.lease import ControlBusy
from cecli.helpers.computer_use.types import BackendResult, Point, ScreenFrame

from .client import AppHarnessError
from .screen import Screen

_LEASE_ERROR_KINDS = ("control_busy", "control_lease_required")


class ScreenControlLease:
    """Control lease backed by the bridge's serialized screen lease."""

    def __init__(self, screen: Screen) -> None:
        """Store the screen helper whose bridge lease will be used."""

        self.screen = screen

    def acquire(self, owner: str, task_id: str, ttl_ms: int) -> dict[str, Any]:
        """Acquire the bridge lease, translating busy errors to ``ControlBusy``."""

        try:
            return self.screen.acquire(owner=owner, task_id=task_id, ttl_ms=ttl_ms)
        except AppHarnessError as exc:
            raise _lease_error(exc) from exc

    def renew(self, lease_id: Any, ttl_ms: Optional[int] = None) -> dict[str, Any]:
        """Renew the bridge lease."""

        try:
            return self.screen.renew(_lease_key(lease_id))
        except AppHarnessError as exc:
            raise _lease_error(exc) from exc

    def release(self, lease_id: Any) -> bool:
        """Release the bridge lease; return whether it was active."""

        try:
            self.screen.release(_lease_key(lease_id))
        except AppHarnessError as exc:
            if exc.kind in _LEASE_ERROR_KINDS:
                return False

            raise _lease_error(exc) from exc

        return True


class AppHarnessScreenBackend:
    """Screen backend that dispatches physical-pixel actions through ``Screen``."""

    def __init__(self, screen: Screen) -> None:
        """Store the screen helper."""

        self.screen = screen

    def observe(self) -> ScreenFrame:
        """Capture a fresh whole-screen frame."""

        return self.screen.observe()

    def observe_crop(self, crop_box: tuple[int, int, int, int]) -> ScreenFrame:
        """Capture a native-resolution crop in physical screen pixels."""

        left, top, right, bottom = (int(value) for value in crop_box)

        return self.screen.observe_crop(left, top, right, bottom)

    def click(self, point: Point, button: str = "left", count: int = 1) -> BackendResult:
        """Click ``point`` through the bridge."""

        result = self.screen.click(point, button=button, count=count)

        return _backend_result("click", result)

    def move(self, point: Point) -> BackendResult:
        """Move the pointer to ``point`` through the bridge."""

        result = self.screen.move(point)

        return _backend_result("move", result)

    def drag(self, start: Point, end: Point, duration_ms: int = 250) -> BackendResult:
        """Drag from ``start`` to ``end`` through the bridge."""

        result = self.screen.drag(start, end, duration_ms=duration_ms)

        return _backend_result("drag", result)

    def scroll(
        self, direction: str, amount: Any, point: Optional[Point] = None
    ) -> BackendResult:
        """Scroll through the bridge, optionally anchored at ``point``."""

        kwargs: dict[str, Any] = {}

        if point is not None:
            kwargs["x"] = point

        result = self.screen.scroll(direction, amount=amount, **kwargs)

        return _backend_result("scroll", result)

    def type_text(self, text: str) -> BackendResult:
        """Type literal text through the bridge."""

        result = self.screen.type_text(text)

        return _backend_result("type_text", result)

    def key(self, keys: Any) -> BackendResult:
        """Press a key or chord through the bridge."""

        result = self.screen.key(keys)

        return _backend_result("key", result)

    def clipboard_text(self) -> Optional[str]:
        """Return the system clipboard text when available."""

        return self.screen.clipboard_text()

    def windows(self) -> list[Any]:
        """Return visible top-level windows from the underlying screen."""

        return self.screen.windows()

    def activate(self, window: str) -> BackendResult:
        """Raise and focus ``window`` through the underlying screen."""

        result = self.screen.activate(window)

        return _backend_result("focus_window", result)


def create_goal_loop(
    client: Any = None,
    planner: Any = None,
    *,
    screen: Optional[Screen] = None,
    locator: Any = None,
    owner: str = "cecli",
    task_id: str = "goal",
    lease_ttl_ms: int = 60000,
    debug: bool = False,
    record: Optional[Callable[[Any], Any]] = None,
    **goal_loop_kwargs: Any,
) -> GoalLoop:
    """Create a ``GoalLoop`` wired to an app-harness ``Screen`` and its lease."""

    if screen is None:
        if client is None:
            raise ValueError("create_goal_loop requires a client or a screen")

        screen = Screen(client, record=record)

    return GoalLoop(
        backend=AppHarnessScreenBackend(screen),
        planner=planner,
        locator=locator,
        lease=ScreenControlLease(screen),
        owner=owner,
        task_id=task_id,
        lease_ttl_ms=lease_ttl_ms,
        debug=debug,
        **goal_loop_kwargs,
    )


def _lease_error(exc: AppHarnessError) -> Exception:
    if exc.kind in _LEASE_ERROR_KINDS:
        return ControlBusy(str(exc))

    return exc


def _lease_key(lease_id: Any) -> str:
    if isinstance(lease_id, str):
        return lease_id

    if isinstance(lease_id, dict):
        return str(lease_id.get("lease_id") or "")

    if hasattr(lease_id, "lease_id"):
        return str(lease_id.lease_id)

    return str(lease_id)


def _backend_result(action: str, result: Any) -> BackendResult:
    return BackendResult(
        action=str(getattr(result, "action", "") or action),
        delivered=bool(getattr(result, "delivered", False)),
        verified=bool(getattr(result, "verified", False)),
        uncertain=bool(getattr(result, "uncertain", False)),
        value=getattr(result, "value", None),
        message=getattr(result, "message", None),
        outcome=getattr(result, "outcome", None),
    )
