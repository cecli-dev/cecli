"""Shared FrameBundle cache and unified frame-diff scoring helpers."""

from __future__ import annotations

import hashlib
import io
from typing import Any, Optional

from cecli.helpers.computer_use.types import ScreenFrame


class FrameBundle:
    """Lazy single-decode wrapper around a ``ScreenFrame``."""

    def __init__(self, frame: ScreenFrame) -> None:
        self.frame = frame
        self._digest: Optional[bytes] = None
        self._image: Any = None
        self._thumb_rgb64: Any = None
        self._thumb_gray64: Any = None

    @property
    def png(self) -> bytes:
        return self.frame.png

    @property
    def digest(self) -> bytes:
        if self._digest is None:
            self._digest = hashlib.sha256(self.frame.png).digest()

        return self._digest

    @property
    def image(self):
        if self._image is None:
            from PIL import Image

            self._image = Image.open(io.BytesIO(self.frame.png)).convert("RGB")

        return self._image

    @property
    def thumb_rgb64(self):
        if self._thumb_rgb64 is None:
            self._thumb_rgb64 = self.image.resize((64, 64))

        return self._thumb_rgb64

    @property
    def thumb_gray64(self):
        if self._thumb_gray64 is None:
            self._thumb_gray64 = self.thumb_rgb64.convert("L")

        return self._thumb_gray64


def perceptual_hash_image(image: Any) -> bytes:
    """Return a compact 64-bit perceptual dHash for a decoded image."""

    from PIL import Image

    gray = image.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = gray.tobytes()
    bits = 0

    for row in range(8):
        offset = row * 9

        for col in range(8):
            bits = (bits << 1) | int(pixels[offset + col] > pixels[offset + col + 1])

    return bits.to_bytes(8, "big")


def frame_perceptual_digest(png: Optional[bytes]) -> bytes:
    """Return a perceptual dHash for PNG/JPEG bytes, with exact-hash fallback."""

    if not png:
        return b""

    from PIL import Image

    try:
        with Image.open(io.BytesIO(png)) as image:
            return perceptual_hash_image(image)
    except Exception:
        return hashlib.sha256(png).digest()


def frame_fingerprints_match(
    first: Optional[bytes],
    second: Optional[bytes],
    *,
    max_bit_diff: int = 2,
) -> bool:
    """Return True when two perceptual frame hashes are effectively identical."""

    if not first or not second or len(first) != len(second):
        return False

    if first == second:
        return True

    return _hamming_distance(first, second) <= max(0, int(max_bit_diff))


def frame_rgb_change_score(prev_png: Optional[bytes], next_png: Optional[bytes]) -> float:
    """Return median per-pixel RGB diff (0-255) on 64x64 thumbnails of two PNG frames.

    Using the median ignores localized changes (GIFs, videos, spinners, ads) that
    skew a whole-frame mean while still firing on page loads, scrolls, and window switches.
    """

    if not prev_png or not next_png or prev_png == next_png:
        return 0.0

    from PIL import Image, ImageChops

    try:
        prev_img = Image.open(io.BytesIO(prev_png)).convert("RGB").resize((64, 64))
        next_img = Image.open(io.BytesIO(next_png)).convert("RGB").resize((64, 64))
        diff_bytes = ImageChops.difference(prev_img, next_img).tobytes()
        pixel_diffs = sorted(
            (diff_bytes[i] + diff_bytes[i + 1] + diff_bytes[i + 2]) / 3.0
            for i in range(0, len(diff_bytes), 3)
        )
        return pixel_diffs[len(pixel_diffs) // 2]
    except Exception:
        return 0.0


def frame_gray_diff_score(prev_png: Optional[bytes], next_png: Optional[bytes]) -> float:
    """Return mean absolute grayscale diff (0-255) on 64x64 thumbnails."""

    if not prev_png or not next_png or prev_png == next_png:
        return 0.0

    from PIL import Image

    try:
        prev_img = Image.open(io.BytesIO(prev_png)).convert("L").resize((64, 64))
        curr_img = Image.open(io.BytesIO(next_png)).convert("L").resize((64, 64))
        prev_bytes = prev_img.tobytes()
        curr_bytes = curr_img.tobytes()
        return sum(abs(a - b) for a, b in zip(prev_bytes, curr_bytes)) / len(prev_bytes)
    except Exception:
        return 255.0 if prev_png != next_png else 0.0


def frame_roi_change_score(
    prev_png: Optional[bytes],
    next_png: Optional[bytes],
    cursor_xy: tuple[float, float],
    *,
    frame_size: Optional[tuple[int, int]] = None,
    radius_px: int = 120,
) -> float:
    """Return mean absolute RGB diff (0-255) in a square ROI around ``cursor_xy``."""

    if not prev_png or not next_png or prev_png == next_png:
        return 0.0

    from PIL import Image, ImageChops, ImageStat

    try:
        prev_img = Image.open(io.BytesIO(prev_png)).convert("RGB")
        next_img = Image.open(io.BytesIO(next_png)).convert("RGB")
        w, h = prev_img.size

        if next_img.size != prev_img.size:
            next_img = next_img.resize((w, h))

        cx, cy = float(cursor_xy[0]), float(cursor_xy[1])

        if frame_size and frame_size[0] > 0 and frame_size[1] > 0:
            cx = cx * w / float(frame_size[0])
            cy = cy * h / float(frame_size[1])

        r = max(1, int(radius_px))
        box = (
            max(0, int(cx - r)),
            max(0, int(cy - r)),
            min(w, int(cx + r)),
            min(h, int(cy + r)),
        )

        if box[2] <= box[0] or box[3] <= box[1]:
            return 0.0

        diff = ImageChops.difference(prev_img.crop(box), next_img.crop(box))
        stat = ImageStat.Stat(diff)
        return sum(stat.mean) / len(stat.mean)
    except Exception:
        return 0.0


def _hamming_distance(first: bytes, second: bytes) -> int:
    return sum((left ^ right).bit_count() for left, right in zip(first, second))
