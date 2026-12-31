"""Repeated decision-model evaluation helpers for the goal loop."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from cecli.helpers.computer_use.types import ScreenFrame
from cecli.helpers.computer_use.utils.image_utils import (
    decode_frame,
    decode_rgb_image,
    fit_decision_image,
    image_state,
    resize_image_to_max_side,
)


def locator_decision_client(locator: Any) -> tuple[Any, Any]:
    """Return ``(client, lalc)`` from a locator, with either possibly ``None``."""

    direct_client = getattr(locator, "decision_client", None)

    if direct_client is not None:
        return direct_client, None

    lalc = getattr(locator, "_lalc", None)

    return getattr(lalc, "client", None), lalc


def decision_state_for_frame(
    frame: ScreenFrame, lalc: Any, text: str, image_name: str
) -> List[Dict[str, Any]]:
    """Decode and fit ``frame`` into a decision-model image state."""

    raw_image = decode_frame(frame)
    image, _, _ = fit_decision_image(raw_image, lalc)

    return image_state(image, text, image_name)


def decision_state_from_png(
    png: bytes,
    text: str,
    image_name: str,
    *,
    max_side: int = 1280,
) -> List[Dict[str, Any]]:
    """Decode RGB PNG bytes, resize for decisions, and build an image state."""

    image = decode_rgb_image(png)
    image = resize_image_to_max_side(image, max_side)

    return image_state(image, text, image_name)


def answer_probability(answer: Any, default: float = 0.0) -> float:
    """Read an answer's probability, falling back to ``default``."""

    return float(getattr(answer, "probability", default) or 0.0)


def extract_usage(usage: Optional[Mapping[str, Any]]) -> Tuple[int, int]:
    """Extract ``(input_tokens, output_tokens)`` from a decisions response usage mapping."""

    if not usage:
        return 0, 0

    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)

    return inp, out
