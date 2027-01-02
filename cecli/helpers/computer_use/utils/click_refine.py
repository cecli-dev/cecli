"""Local contrast refinement for click coordinates.

Given a predicted click point, inspect a small square crop around it and snap
the point just past the strongest edge in the direction of the contrast. This
keeps clicks off anti-aliased boundary pixels while still landing inside the
target text or border.
"""

from __future__ import annotations

from dataclasses import dataclass

from cecli.helpers.computer_use.types import ScreenFrame
from cecli.helpers.computer_use.utils.image_utils import decode_frame

DEFAULT_CLICK_REFINE_WINDOW = 10
DEFAULT_CLICK_REFINE_OFFSET = 1.0
DEFAULT_CLICK_REFINE_MIN_GRADIENT = 16.0
DEFAULT_CLICK_REFINE_MIN_DOMINANCE = 1.5


@dataclass(frozen=True)
class RefinedPoint:
    """Result of refining a predicted click point against local contrast."""

    x: float
    y: float
    applied: bool = False
    gradient: float = 0.0
    shift_x: float = 0.0
    shift_y: float = 0.0

    def to_metadata(self) -> dict[str, float]:
        """Return a compact JSON-friendly summary for action logs."""

        return {
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "shift_x": round(self.shift_x, 2),
            "shift_y": round(self.shift_y, 2),
            "gradient": round(self.gradient, 2),
        }


def refine_click_point(
    frame: ScreenFrame,
    x: float,
    y: float,
    *,
    window: int = DEFAULT_CLICK_REFINE_WINDOW,
    offset: float = DEFAULT_CLICK_REFINE_OFFSET,
    min_gradient: float = DEFAULT_CLICK_REFINE_MIN_GRADIENT,
    min_dominance: float = DEFAULT_CLICK_REFINE_MIN_DOMINANCE,
) -> RefinedPoint:
    """Snap ``(x, y)`` just past the strongest local edge when one is dominant.

    Coordinates are frame-local pixels. When no dominant edge is present the
    original point is returned unchanged with ``applied=False``.
    """

    original = RefinedPoint(x=float(x), y=float(y))

    if not frame.png or window < 3 or offset <= 0:
        return original

    try:
        image = decode_frame(frame).convert("L")
    except Exception:
        return original

    pixel_x = int(round(x))
    pixel_y = int(round(y))
    left = max(0, min(image.width - window, pixel_x - window // 2))
    top = max(0, min(image.height - window, pixel_y - window // 2))
    right = min(image.width, left + window)
    bottom = min(image.height, top + window)

    if right - left < 3 or bottom - top < 3:
        return original

    crop = image.crop((left, top, right, bottom))
    width, height = crop.size
    pixels = list(crop.getdata())
    best = _find_strongest_edge(
        pixels,
        width,
        height,
        target_x=pixel_x - left,
        target_y=pixel_y - top,
        min_gradient=min_gradient,
        min_dominance=min_dominance,
    )

    if best is None:
        return original

    peak_x, peak_y, gradient_x, gradient_y, magnitude = best
    norm = (gradient_x * gradient_x + gradient_y * gradient_y) ** 0.5

    if norm <= 0.0:
        return original

    refined_x = left + peak_x + (gradient_x / norm) * offset
    refined_y = top + peak_y + (gradient_y / norm) * offset
    refined_x = max(0.0, min(float(image.width - 1), refined_x))
    refined_y = max(0.0, min(float(image.height - 1), refined_y))

    return RefinedPoint(
        x=refined_x,
        y=refined_y,
        applied=True,
        gradient=magnitude,
        shift_x=refined_x - float(x),
        shift_y=refined_y - float(y),
    )


def _find_strongest_edge(
    pixels: list[int],
    width: int,
    height: int,
    *,
    target_x: float,
    target_y: float,
    min_gradient: float,
    min_dominance: float,
):
    """Return ``(x, y, gx, gy, magnitude)`` for the dominant edge pixel."""

    candidates = []
    total = 0.0

    for y in range(1, height - 1):
        row_above = (y - 1) * width
        row = y * width
        row_below = (y + 1) * width

        for x in range(1, width - 1):
            gx = (
                pixels[row_above + x + 1]
                + 2 * pixels[row + x + 1]
                + pixels[row_below + x + 1]
                - pixels[row_above + x - 1]
                - 2 * pixels[row + x - 1]
                - pixels[row_below + x - 1]
            ) / 4.0
            gy = (
                pixels[row_below + x - 1]
                + 2 * pixels[row_below + x]
                + pixels[row_below + x + 1]
                - pixels[row_above + x - 1]
                - 2 * pixels[row_above + x]
                - pixels[row_above + x + 1]
            ) / 4.0
            magnitude = (gx * gx + gy * gy) ** 0.5
            total += magnitude
            candidates.append((x, y, gx, gy, magnitude))

    if not candidates:
        return None

    peak = max(candidate[4] for candidate in candidates)
    mean = total / len(candidates)

    if peak < min_gradient or peak < min_dominance * mean:
        return None

    near = max(1e-6, peak * 0.01)

    return min(
        (candidate for candidate in candidates if candidate[4] >= peak - near),
        key=lambda candidate: (
            (candidate[0] - target_x) ** 2 + (candidate[1] - target_y) ** 2,
            candidate[0],
            candidate[1],
        ),
    )
