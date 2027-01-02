"""Whole-screen, windowless computer-control helper over the app-harness bridge.

``Screen`` drives the desktop in physical screen pixels through the bridge's
serialized control lease and screen action endpoints.  It never needs a window
ID or window activation; callers observe the full screen and act on coordinates.
"""

from __future__ import annotations

import struct
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Callable

from cecli.helpers.computer_use.types import Point, ScreenFrame

from . import clipboard
from .client import AppHarnessError
from .models import ActionResult

CLIPBOARD_TIMEOUT_SECONDS = 2.0


class Screen:
    """Windowless whole-screen control backed by an :class:`AppClient`."""

    def __init__(
        self,
        client: Any,
        record: Callable[[ActionResult], Any] | None = None,
        capture_max_side: int | None = None,
        capture_quality: int | None = None,
    ) -> None:
        """Store the client and optional action-result recorder."""

        self.client = client
        self._record = record
        self.capture_max_side = capture_max_side
        self.capture_quality = capture_quality
        self.lease_id: str | None = None
        self.lease: dict[str, Any] = {}

    def acquire(
        self,
        owner: str = "agent",
        task_id: str | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        """Acquire the exclusive desktop control lease and remember its id."""

        data = self.client.control_lease(
            "acquire",
            owner=owner,
            task_id=task_id,
            ttl_ms=ttl_ms,
        )

        if not isinstance(data, dict) or not data.get("active") or not data.get("lease_id"):
            raise AppHarnessError("lease_denied", "the bridge did not grant a control lease")

        self.lease = data
        self.lease_id = str(data["lease_id"])
        return data

    def renew(
        self,
        lease_id: str | None = None,
        *,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        """Renew an active control lease and update the stored metadata."""

        resolved = lease_id or self._require_lease_id()
        data = self.client.control_lease("renew", lease_id=resolved, ttl_ms=ttl_ms)

        if not isinstance(data, dict):
            data = {}

        self.lease = data
        self.lease_id = str(data.get("lease_id") or resolved)
        return data

    def release(self, lease_id: str | None = None) -> dict[str, Any]:
        """Release the current control lease so another agent can drive the desktop."""

        resolved = lease_id or self.lease_id

        if not resolved:
            raise AppHarnessError("lease_required", "no control lease is active to release")

        data = self.client.control_lease("release", lease_id=resolved)

        if resolved == self.lease_id:
            self.lease_id = None
            self.lease = {}

        return data if isinstance(data, dict) else {}

    @contextmanager
    def session(
        self,
        owner: str = "agent",
        task_id: str | None = None,
        ttl_ms: int | None = None,
    ) -> Iterator[Screen]:
        """Acquire a lease for the block and release it when the block exits."""

        self.acquire(owner=owner, task_id=task_id, ttl_ms=ttl_ms)

        try:
            yield self
        finally:
            if self.lease_id:
                self.release()

    def observe(self) -> ScreenFrame:
        """Capture the whole screen and return a frame carrying its PNG and size."""

        png, metadata = self._capture()

        return _build_screen_frame(
            png,
            metadata,
            frame_prefix="screen",
            crop_box=None,
            fit_to_metadata_width=True,
        )

    def observe_crop(self, left: int, top: int, right: int, bottom: int) -> ScreenFrame:
        """Capture a native-resolution crop in physical screen pixels."""

        crop_box = (int(left), int(top), int(right), int(bottom))
        data, metadata = self._capture(crop_box)

        return _build_screen_frame(
            data,
            metadata,
            frame_prefix="screen-crop",
            crop_box=crop_box,
            fit_to_metadata_width=False,
        )

    def move(self, x: Any, y: int | None = None) -> ActionResult:
        """Move the pointer to a screen point using the bridge hover action."""

        return self._act("hover", point=_coerce_xy(x, y))

    def click(
        self,
        x: Any,
        y: int | None = None,
        button: str = "left",
        count: int = 1,
    ) -> ActionResult:
        """Click a screen point with the requested mouse button and count."""

        return self._act("click", point=_coerce_xy(x, y), button=button, count=count)

    def drag(self, from_xy: Any, to_xy: Any, duration_ms: int = 250) -> ActionResult:
        """Drag from one screen point to another over ``duration_ms``."""

        return self._act(
            "drag",
            point=_to_point(from_xy, "from_xy"),
            to_point=_to_point(to_xy, "to_xy"),
            duration_ms=duration_ms,
        )

    def select(self, from_xy: Any, to_xy: Any) -> ActionResult:
        """Select a range via click at ``from_xy`` followed by Shift+Click at ``to_xy``."""

        return self._act(
            "select",
            point=_to_point(from_xy, "from_xy"),
            to_point=_to_point(to_xy, "to_xy"),
        )

    def scroll(
        self,
        direction: str = "down",
        amount: int = 3,
        x: Any = None,
        y: int | None = None,
    ) -> ActionResult:
        """Scroll by ``amount`` in ``direction``, optionally anchored at ``(x, y)``."""

        kwargs: dict[str, Any] = {"direction": direction, "amount": amount}

        if x is not None or y is not None:
            kwargs["point"] = _coerce_xy(x, y)

        return self._act("scroll", **kwargs)

    def type_text(self, text: str) -> ActionResult:
        """Type literal text into the focused control."""

        return self._act("type_text", text=text)

    def key(self, keys: Any) -> ActionResult:
        """Send one key or key chord to the focused control."""

        if isinstance(keys, (list, tuple)):
            keys = "+".join(str(key) for key in keys)

        from .keys import canonicalize_sendkeys

        return self._act("keys", keys=canonicalize_sendkeys(str(keys)))

    def windows(self) -> list[Any]:
        """Return visible top-level windows from the underlying client."""

        list_windows = getattr(self.client, "windows", None)

        if not callable(list_windows):
            return []

        return list(list_windows())

    def activate(self, window: str) -> ActionResult:
        """Raise and focus ``window`` by handle, title, or bridge selector."""

        result = self.client.activate(window)
        return self._record_result(result)

    def clipboard_text(self) -> str | None:
        """Return the system clipboard text, or ``None`` when unavailable."""

        try:
            return clipboard.get_text(timeout=CLIPBOARD_TIMEOUT_SECONDS)
        except clipboard.ClipboardError:
            return None

    def set_clipboard_text(self, text: str) -> bool:
        """Write ``text`` to the system clipboard, returning False when unavailable."""

        try:
            clipboard.set_text(str(text), timeout=CLIPBOARD_TIMEOUT_SECONDS)
            return True
        except clipboard.ClipboardError:
            return False

    def wait(self, ms: int) -> ActionResult:
        """Pause for ``ms`` milliseconds between actions."""

        duration_ms = int(ms)

        if duration_ms < 0:
            raise AppHarnessError("invalid_request", "wait duration must be non-negative")

        time.sleep(duration_ms / 1000.0)
        result = ActionResult(action="wait", delivered=True, verified=True)
        return self._record_result(result)

    def _act(self, action: str, *, require_lease: bool = True, **kwargs: Any) -> ActionResult:
        """Send a screen action and record its result."""

        lease_id = self._require_lease_id() if require_lease else (self.lease_id or "")
        result = self.client.screen_action(action, lease_id, **kwargs)
        return self._record_result(result)

    def _record_result(self, result: ActionResult) -> ActionResult:
        """Forward an action result to the script recorder when configured."""

        if self._record is not None:
            self._record(result)

        return result

    def _require_lease_id(self) -> str:
        """Return the active lease id or raise a clear lease error."""

        if not self.lease_id:
            raise AppHarnessError(
                "lease_required",
                "screen control needs an active lease; call screen.acquire() or use "
                "'with screen.session():'",
            )

        return self.lease_id

    def _capture(
        self, crop_box: tuple[int, int, int, int] | None = None
    ) -> tuple[bytes, dict[str, Any]]:
        """Capture a screen image and its coordinate metadata."""

        capture = getattr(self.client, "capture_screen", None)

        if callable(capture):
            if crop_box is None:
                kwargs: dict[str, Any] = {}

                if self.capture_max_side is not None:
                    kwargs["max_side"] = int(self.capture_max_side)

                if self.capture_quality is not None:
                    kwargs["quality"] = int(self.capture_quality)

                return capture(**kwargs)

            return capture(fmt="jpeg", max_side=None, crop=crop_box)

        return self.client.screenshot(full_screen=True), {}


def _coerce_xy(x: Any, y: int | None) -> dict[str, int]:
    """Normalize either a point-like value or an explicit pair into ``{x, y}``."""

    if y is None:
        return _to_point(x, "point")

    if x is None:
        raise AppHarnessError("invalid_request", "a point needs both x and y")

    return {"x": int(x), "y": int(y)}


def _to_point(value: Any, name: str = "point") -> dict[str, int]:
    """Normalize ``Point``, ``(x, y)`` or ``{x, y}`` into a bridge point mapping."""

    if isinstance(value, Point):
        return {"x": int(value.x), "y": int(value.y)}

    if isinstance(value, dict) and "x" in value and "y" in value:
        return {"x": int(value["x"]), "y": int(value["y"])}

    if isinstance(value, (tuple, list)) and len(value) == 2:
        return {"x": int(value[0]), "y": int(value[1])}

    if hasattr(value, "x") and hasattr(value, "y"):
        return {"x": int(value.x), "y": int(value.y)}

    raise AppHarnessError(
        "invalid_request",
        f"unsupported {name} {value!r}; use Point, (x, y) or {{x, y}}",
    )


def _build_screen_frame(
    png: bytes,
    metadata: dict[str, Any],
    *,
    frame_prefix: str,
    crop_box: tuple[int, int, int, int] | None,
    fit_to_metadata_width: bool,
) -> ScreenFrame:
    width, height = _png_dimensions(png)

    if crop_box is None:
        origin_x = int(metadata.get("origin_x") or 0)
        origin_y = int(metadata.get("origin_y") or 0)
    else:
        origin_x = int(metadata.get("origin_x", crop_box[0]))
        origin_y = int(metadata.get("origin_y", crop_box[1]))

    scale = float(metadata.get("scale") or 1.0)

    if scale <= 0:
        scale = 1.0

    if fit_to_metadata_width:
        meta_width = int(metadata.get("width") or 0)

        if meta_width > 0 and width > 0 and meta_width != width:
            scale = scale * (width / meta_width)

    return ScreenFrame(
        frame_id=f"{frame_prefix}-{uuid.uuid4().hex}",
        png=png,
        width=width,
        height=height,
        origin_x=origin_x,
        origin_y=origin_y,
        scale=scale,
        captured_at=time.time(),
    )


def _png_dimensions(png: bytes) -> tuple[int, int]:
    """Read image dimensions from a PNG header, falling back to Pillow."""

    if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR":
        width, height = struct.unpack(">II", png[16:24])

        if width and height:
            return int(width), int(height)

    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(png)) as image:
            return int(image.width), int(image.height)
    except Exception as exc:
        raise AppHarnessError("invalid_request", f"could not read PNG dimensions: {exc}") from exc
