"""Local OCR helpers backed by RapidOCR."""

from cecli.helpers.ocr.engine import (
    OcrResult,
    extract_text,
    extract_text_from_box,
    get_ocr_engine,
)

__all__ = [
    "OcrResult",
    "extract_text",
    "extract_text_from_box",
    "get_ocr_engine",
]
