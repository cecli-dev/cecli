"""Raw RapidOCR wrapper for extracting text from screenshots or cropped boxes."""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

_ENGINE_LOCK = threading.Lock()
_ENGINE: Any = None


@dataclass(frozen=True)
class OcrResult:
    """Extracted text and metadata from one OCR pass."""

    text: str
    lines: tuple[str, ...] = ()
    boxes: tuple[Any, ...] = ()
    elapsed_ms: float = 0.0


def get_ocr_engine() -> Any:
    """Return a lazily initialized, thread-safe RapidOCR engine singleton."""

    global _ENGINE

    if _ENGINE is not None:
        return _ENGINE

    with _ENGINE_LOCK:
        if _ENGINE is None:
            from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

            _ENGINE = RapidOCR(
                params={
                    "Rec.lang_type": LangRec.EN,
                    "Rec.ocr_version": OCRVersion.PPOCRV4,
                    "Rec.model_type": ModelType.MOBILE,
                }
            )

    return _ENGINE


def extract_text(image_input: Any, *, engine: Optional[Any] = None) -> OcrResult:
    """Run RapidOCR on PNG/JPEG bytes, a PIL Image, or a numpy RGB array."""

    import numpy as np
    from PIL import Image

    started = time.monotonic()
    ocr = engine if engine is not None else get_ocr_engine()

    if isinstance(image_input, (bytes, bytearray)):
        with Image.open(io.BytesIO(image_input)) as img:
            array = np.array(img.convert("RGB"))
    elif hasattr(image_input, "convert"):
        array = np.array(image_input.convert("RGB"))
    else:
        array = image_input

    output = ocr(array)
    raw_txts = getattr(output, "txts", None) or ()
    raw_boxes = getattr(output, "boxes", None)
    lines = tuple(str(line).strip() for line in raw_txts if line and str(line).strip())
    boxes = tuple(raw_boxes) if raw_boxes is not None else ()
    elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)

    return OcrResult(
        text="\n".join(lines),
        lines=lines,
        boxes=boxes,
        elapsed_ms=elapsed_ms,
    )


def extract_text_from_box(
    frame_png: bytes,
    box_norm1000: Sequence[float],
    *,
    engine: Optional[Any] = None,
) -> OcrResult:
    """Crop a normalized 0..1000 [x1, y1, x2, y2] region from ``frame_png`` and OCR it."""

    from PIL import Image, ImageOps

    if len(box_norm1000) != 4:
        raise ValueError("box_norm1000 must contain 4 numbers: [x1, y1, x2, y2]")

    x1_n, y1_n, x2_n, y2_n = (float(v) for v in box_norm1000)

    if x1_n > x2_n:
        x1_n, x2_n = x2_n, x1_n

    if y1_n > y2_n:
        y1_n, y2_n = y2_n, y1_n

    with Image.open(io.BytesIO(frame_png)) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size
        left = _clamp_coord(x1_n, width)
        top = _clamp_coord(y1_n, height)
        right = _clamp_coord(x2_n, width)
        bottom = _clamp_coord(y2_n, height)

        if right <= left or bottom <= top:
            return OcrResult(text="")

        crop = rgb.crop((left, top, right, bottom))

        crop = ImageOps.expand(crop, border=16, fill=crop.getpixel((0, 0)))

    return extract_text(crop, engine=engine)


def _clamp_coord(norm_value: float, size: int) -> int:
    """Convert a normalized 0..1000 coordinate to a clamped pixel index."""

    scaled = int(round((norm_value / 1000.0) * float(size)))

    return max(0, min(size, scaled))
