"""Shared image decode, resize, cursor, and data-URL helpers."""

from __future__ import annotations

import base64
import io
from typing import Any, Dict, List

from PIL import Image, ImageDraw

from cecli.helpers.computer_use.types import ScreenFrame

MAX_DECISION_IMAGE_SIDE = 1560


def decode_frame(frame: ScreenFrame) -> Image.Image:
    """Decode a screen frame's PNG bytes into a PIL image without mode conversion."""

    image = Image.open(io.BytesIO(frame.png))
    image.load()

    return image


def decode_rgb_image(png: bytes) -> Image.Image:
    """Decode PNG bytes into an RGB image."""

    return Image.open(io.BytesIO(png)).convert("RGB")


def resize_image_to_max_side(image: Image.Image, max_side: int) -> Image.Image:
    """Downscale ``image`` proportionally so its longest side is at most ``max_side``."""

    if max_side > 0 and max(image.width, image.height) > max_side:
        scale = max_side / max(image.width, image.height)
        size = (
            max(1, int(round(image.width * scale))),
            max(1, int(round(image.height * scale))),
        )
        return image.resize(size, Image.Resampling.LANCZOS)

    return image


def draw_cursor_on_image(image: Image.Image, cursor_xy: tuple[float, float]) -> Image.Image:
    """Return a copy of ``image`` with a non-occluding cursor crosshair at ``cursor_xy``."""

    annotated = image.convert("RGB").copy()
    cx = max(0, min(annotated.width - 1, int(round(cursor_xy[0]))))
    cy = max(0, min(annotated.height - 1, int(round(cursor_xy[1]))))
    draw = ImageDraw.Draw(annotated)
    radius = 10
    arm = 16
    gap = 4

    draw.ellipse(
        (cx - radius - 1, cy - radius - 1, cx + radius + 1, cy + radius + 1),
        outline=(0, 0, 0),
        width=3,
    )
    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        outline=(255, 0, 128),
        width=2,
    )

    for segment in (
        (cx - arm, cy, cx - gap, cy),
        (cx + gap, cy, cx + arm, cy),
        (cx, cy - arm, cx, cy - gap),
        (cx, cy + gap, cx, cy + arm),
    ):
        draw.line(segment, fill=(0, 0, 0), width=3)
        draw.line(segment, fill=(255, 0, 128), width=1)

    return annotated


def fit_decision_image(image: Image.Image, lalc: Any) -> tuple[Image.Image, float, float]:
    """Fit ``image`` to the decision-model content budget and return scale factors."""

    config = getattr(lalc, "config", None)
    margin = int(getattr(config, "canvas_margin_px", 0))
    max_content = max(1, MAX_DECISION_IMAGE_SIDE - 2 * margin)

    if image.width <= max_content and image.height <= max_content:
        return image, 1.0, 1.0

    scale = max_content / max(image.width, image.height)
    new_size = (
        max(1, round(image.width * scale)),
        max(1, round(image.height * scale)),
    )
    resized = image.resize(new_size, Image.Resampling.LANCZOS)

    return resized, image.width / new_size[0], image.height / new_size[1]


def encode_png_data_url(image: Image.Image) -> str:
    """Encode a PIL image as a PNG data URL."""

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def png_bytes_data_url(png: bytes) -> str:
    """Encode PNG bytes as a PNG data URL."""

    mime = "image/jpeg" if png.startswith(b"\xff\xd8\xff") else "image/png"

    return f"data:{mime};base64," + base64.b64encode(png).decode("ascii")


def image_state(image: Image.Image, text: str, image_name: str) -> List[Dict[str, Any]]:
    """Build a single-image decision-model state mapping."""

    return data_url_state(encode_png_data_url(image), text, image_name)


def data_url_state(data_url: str, text: str, image_name: str) -> List[Dict[str, Any]]:
    """Build a single-image decision-model state from a data URL."""

    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
            ],
            "image_file": image_name,
        }
    ]
