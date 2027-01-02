"""Fake screen backend for tests and mockup runs."""

from __future__ import annotations

import io
import time
from typing import Any, Optional, Union

from PIL import Image, ImageDraw

from cecli.helpers.computer_use.types import BackendResult, Point, ScreenFrame

PointLike = Union[Point, dict[str, int], tuple[int, int], list[int]]


class FakeScreenBackend:
    """In-memory screen backend that renders Pillow frames and logs actions."""

    def __init__(self, width: int = 1280, height: int = 720) -> None:
        self.width = width
        self.height = height
        self.actions: list[dict[str, Any]] = []
        self.observe_count = 0

    def observe(self) -> ScreenFrame:
        """Render a fresh Pillow PNG and return a new frame identifier."""

        self.observe_count += 1
        frame_id = f"frame-{self.observe_count}"
        image = Image.new("RGB", (self.width, self.height), (245, 247, 250))
        draw = ImageDraw.Draw(image)
        margin = max(1, min(8, min(self.width, self.height) // 8))
        right = max(margin + 1, self.width - 1 - margin)
        bottom = max(margin + 1, self.height - 1 - margin)
        draw.rectangle((margin, margin, right, bottom), outline=(60, 70, 90), width=1)
        marker_size = max(1, min(12, max(1, self.width // 10), max(1, self.height // 10)))
        span_x = max(1, self.width - 2 * margin - marker_size)
        span_y = max(1, self.height - 2 * margin - marker_size)
        marker_x = margin + (self.observe_count * 7) % span_x
        marker_y = margin + (self.observe_count * 5) % span_y
        marker_color = (
            40 + (self.observe_count * 53) % 180,
            60 + (self.observe_count * 97) % 160,
            100 + (self.observe_count * 31) % 140,
        )
        draw.rectangle(
            (marker_x, marker_y, marker_x + marker_size, marker_y + marker_size),
            fill=marker_color,
        )

        if self.width >= 48 and self.height >= 32:
            draw.text((margin + 2, margin + 2), frame_id, fill=(20, 24, 32))

        buffer = io.BytesIO()
        image.save(buffer, format="PNG")

        return ScreenFrame(
            frame_id=frame_id,
            png=buffer.getvalue(),
            width=self.width,
            height=self.height,
            captured_at=time.time(),
        )

    def click(self, point: PointLike, button: str = "left", count: int = 1) -> BackendResult:
        """Record a click at ``point``."""

        resolved = _as_point(point)
        self.actions.append(
            {
                "type": "click",
                "point": resolved.to_dict(),
                "button": button,
                "count": count,
            }
        )

        return _ok("click", f"clicked {resolved.to_dict()} with {button} x{count}")

    def move(self, point: PointLike) -> BackendResult:
        """Record a pointer move to ``point``."""

        resolved = _as_point(point)
        self.actions.append({"type": "move", "point": resolved.to_dict()})

        return _ok("move", f"moved to {resolved.to_dict()}")

    def drag(
        self,
        start: PointLike,
        end: PointLike,
        duration_ms: int = 250,
    ) -> BackendResult:
        """Record a drag from ``start`` to ``end``."""

        start_point = _as_point(start)
        end_point = _as_point(end)
        self.actions.append(
            {
                "type": "drag",
                "start": start_point.to_dict(),
                "end": end_point.to_dict(),
                "duration_ms": duration_ms,
            }
        )

        return _ok("drag", f"dragged {start_point.to_dict()} -> {end_point.to_dict()}")

    def select(self, start: PointLike, end: PointLike) -> BackendResult:
        """Record a click + Shift+Click range selection from ``start`` to ``end``."""

        start_point = _as_point(start)
        end_point = _as_point(end)
        self.actions.append(
            {
                "type": "select",
                "start": start_point.to_dict(),
                "end": end_point.to_dict(),
            }
        )

        return _ok("select", f"selected {start_point.to_dict()} -> {end_point.to_dict()}")

    def scroll(
        self,
        direction: str,
        amount: Any,
        point: Optional[PointLike] = None,
    ) -> BackendResult:
        """Record a scroll action."""

        resolved = _as_point(point) if point is not None else None
        self.actions.append(
            {
                "type": "scroll",
                "direction": direction,
                "amount": amount,
                "point": resolved.to_dict() if resolved is not None else None,
            }
        )

        return _ok("scroll", f"scrolled {direction} by {amount}")

    def type_text(self, text: str) -> BackendResult:
        """Record typed text."""

        self.actions.append({"type": "type_text", "text": text})

        return _ok("type_text", f"typed {len(text)} chars")

    def key(self, keys: Any) -> BackendResult:
        """Record a key press or chord."""

        self.actions.append({"type": "key", "keys": keys})

        return _ok("key", f"pressed {keys}")


def _ok(action: str, message: str) -> BackendResult:
    return BackendResult(
        action=action,
        delivered=True,
        verified=True,
        message=message,
    )


def _as_point(value: PointLike) -> Point:
    if isinstance(value, Point):
        return value

    if isinstance(value, dict):
        return Point(int(value.get("x", 0)), int(value.get("y", 0)))

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return Point(int(value[0]), int(value[1]))

    raise TypeError(f"unsupported point value: {value!r}")
