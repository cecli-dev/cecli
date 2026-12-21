"""Target localization: LALC locator wrapper and coordinate helpers."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from PIL import Image

from cecli.helpers.computer_use.grounding.lalc import LookAndLookCloser
from cecli.helpers.computer_use.types import Point, ScreenFrame
from cecli.helpers.computer_use.utils.async_utils import run_awaitable_sync
from cecli.helpers.computer_use.utils.image_utils import decode_frame as _decode_frame
from cecli.helpers.computer_use.utils.image_utils import (
    draw_cursor_on_image as _draw_cursor_on_image,
)
from cecli.helpers.computer_use.utils.image_utils import (
    fit_decision_image as _fit_decision_image,
)

_REFINE_MIN_WIDTH = 1600
_REFINE_MIN_HEIGHT = 900
_REFINE_CROP_SIDE = 640
_INSPECT_CROP_SIDE = 480
_CURSOR_CROP_SIDE = 320


def _run_awaitable(value: Any) -> Any:
    return run_awaitable_sync(value, exceptions=Exception)


@dataclass(frozen=True)
class LocatedPoint:
    """Resolved target coordinates plus optional confidence."""

    x: float
    y: float
    confidence: Optional[float] = None
    raw: Any = None
    step1_xy: Optional[tuple[float, float]] = None
    guesses_executed: Optional[int] = None
    gate_triggered: Optional[bool] = None
    gate_reasons: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    mode_family: Optional[str] = None


class LalcLocator:
    """Session-cached wrapper around ``LookAndLookCloser``.

    A probe runs at most once per session before the first locate call. Tests
    can inject a synchronous ``locate_fn(frame, description)`` to avoid the
    decisions API and network access entirely.
    """

    def __init__(
        self,
        lalc: Optional[LookAndLookCloser] = None,
        locate_fn: Optional[Callable[[ScreenFrame, str], Any]] = None,
        session_id: str = "default",
        refine_crop_side: int = _REFINE_CROP_SIDE,
        probe_cache_key: Optional[tuple[Any, Any]] = None,
        probe_cache_path: Optional[Path] = None,
        crop_fn: Optional[Callable[[tuple[int, int, int, int]], ScreenFrame]] = None,
    ) -> None:
        self._lalc = lalc if lalc is not None else (None if locate_fn else LookAndLookCloser())
        self._locate_fn = locate_fn
        self.session_id = session_id
        self._refine_crop_side = max(0, int(refine_crop_side))
        self._probe_cache_key = probe_cache_key
        self._probe_cache_path = probe_cache_path
        self._crop_fn = crop_fn
        self._probed_sessions: set[str] = set()
        self._preset_mode = self._lalc.mode_family is not None if self._lalc is not None else False

    def locate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Resolve ``description`` against ``frame`` synchronously."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = _run_awaitable(
            self._alocate(
                frame,
                description,
                session_id or self.session_id,
                cursor_xy=cursor_xy,
                refine=refine,
                max_guesses=max_guesses,
            )
        )

        return _normalize_located(result)

    async def allocate(
        self,
        frame: ScreenFrame,
        description: str,
        *,
        session_id: Optional[str] = None,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> LocatedPoint:
        """Async variant of :meth:`locate`."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = await self._alocate(
            frame,
            description,
            session_id or self.session_id,
            cursor_xy=cursor_xy,
            refine=refine,
            max_guesses=max_guesses,
        )

        return _normalize_located(result)

    async def _alocate(
        self,
        frame: ScreenFrame,
        description: str,
        session_id: str,
        *,
        cursor_xy: Optional[tuple[float, float]] = None,
        refine: bool = True,
        max_guesses: Optional[int] = None,
    ) -> Any:
        if self._lalc is None:
            raise RuntimeError("LALC locator is not configured")

        raw_image = _decode_frame(frame)
        await self._ensure_probed(raw_image, session_id)

        locate_raw = (
            _draw_cursor_on_image(raw_image, cursor_xy) if cursor_xy is not None else raw_image
        )

        image, scale_x, scale_y = _fit_decision_image(locate_raw, self._lalc)
        frame_scale = frame.scale if frame.scale else 1.0
        use_native_crop = (
            refine
            and frame_scale < 1.0
            and self._crop_fn is not None
            and self._refine_crop_side > 0
        )
        should_refine = use_native_crop or (refine and self._should_refine(locate_raw))
        coarse = _normalize_located(
            _rescale_located(
                await self._locate(
                    image,
                    description,
                    max_guesses=1 if should_refine else max_guesses,
                ),
                scale_x,
                scale_y,
            )
        )

        if not should_refine:
            return coarse

        if use_native_crop and self._crop_fn is not None:
            phys_x = frame.origin_x + coarse.x / frame_scale
            phys_y = frame.origin_y + coarse.y / frame_scale
            phys_width = max(1, int(round(raw_image.width / frame_scale)))
            phys_height = max(1, int(round(raw_image.height / frame_scale)))
            phys_crop_box = _refinement_crop_box(
                (phys_x, phys_y),
                phys_width,
                phys_height,
                self._refine_crop_side,
            )

            try:
                crop_frame = self._crop_fn(phys_crop_box)
                crop_image = _decode_frame(crop_frame)
                refined = _normalize_located(
                    await self._lalc.locate(crop_image, description, auto_probe=True)
                )
            except Exception:
                return coarse

            return _combine_native_refined_located(coarse, refined, frame, crop_frame)

        crop_box = _refinement_crop_box(
            (coarse.x, coarse.y),
            locate_raw.width,
            locate_raw.height,
            self._refine_crop_side,
        )
        refined_crop = locate_raw.crop(crop_box)
        refined = _normalize_located(
            await self._lalc.locate(refined_crop, description, auto_probe=True)
        )

        return _combine_refined_located(coarse, refined, crop_box)

    def locate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        center_xy: tuple[float, float],
        *,
        crop_side: int = _CURSOR_CROP_SIDE,
        session_id: Optional[str] = None,
    ) -> LocatedPoint:
        """Resolve ``description`` in a tight native crop around ``center_xy``."""

        if self._locate_fn is not None:
            return _normalize_located(self._locate_fn(frame, description))

        result = _run_awaitable(
            self._alocate_near_point(
                frame,
                description,
                center_xy,
                crop_side=crop_side,
                session_id=session_id or self.session_id,
            )
        )

        return _normalize_located(result)

    async def _alocate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        center_xy: tuple[float, float],
        *,
        crop_side: int,
        session_id: str,
    ) -> LocatedPoint:
        if self._lalc is None:
            raise RuntimeError("LALC locator is not configured")

        raw_image = _decode_frame(frame)

        await self._ensure_probed(raw_image, session_id)

        crop_box = _refinement_crop_box(
            center_xy,
            raw_image.width,
            raw_image.height,
            crop_side,
        )
        crop_image = raw_image.crop(crop_box)
        crop_image = _draw_cursor_on_image(
            crop_image,
            (center_xy[0] - crop_box[0], center_xy[1] - crop_box[1]),
        )
        located = _normalize_located(
            await self._lalc.locate(crop_image, description, auto_probe=True)
        )

        return _shift_located(located, crop_box)

    def _should_refine(self, image: Image.Image) -> bool:
        if self._refine_crop_side <= 0:
            return False

        return (
            max(image.width, image.height) >= _REFINE_MIN_WIDTH
            and min(image.width, image.height) >= _REFINE_MIN_HEIGHT
            and min(image.width, image.height) > self._refine_crop_side
        )

    @property
    def probed_sessions(self) -> set[str]:
        """Return a copy of sessions whose probe has been cached."""

        return set(self._probed_sessions)

    async def _locate(
        self,
        image: Image.Image,
        description: str,
        *,
        max_guesses: Optional[int] = None,
    ) -> Any:
        locate = self._lalc.locate

        if max_guesses is None:
            return await locate(image, description, auto_probe=True)

        try:
            parameters = inspect.signature(locate).parameters
        except (TypeError, ValueError):
            parameters = {}

        accepts_max_guesses = "max_guesses" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )

        if not accepts_max_guesses:
            return await locate(image, description, auto_probe=True)

        try:
            return await locate(image, description, auto_probe=True, max_guesses=max_guesses)
        except TypeError:
            return await locate(image, description, auto_probe=True)

    async def _ensure_probed(self, raw_image: Image.Image, session_id: str) -> None:
        if session_id in self._probed_sessions:
            return

        if not self._preset_mode:
            probe_image, _, _ = _fit_decision_image(raw_image, self._lalc)
            await self._lalc.probe(probe_image)
            self._save_probe_cache()

        self._probed_sessions.add(session_id)

    async def _ensure_probed_async(
        self, frame: ScreenFrame, session_id: Optional[str] = None
    ) -> None:
        if self._locate_fn is not None:
            return

        if self._lalc is None:
            return

        raw_image = _decode_frame(frame)
        await self._ensure_probed(raw_image, session_id or self.session_id)

    def _save_probe_cache(self) -> None:
        if self._probe_cache_key is None:
            return

        if self._lalc is None:
            return

        try:
            from cecli.helpers.computer_use.grounding.probe_cache import (
                save_cached_mode_family,
            )

            api, model_name = self._probe_cache_key
            save_cached_mode_family(
                api,
                model_name,
                self._lalc.mode_family,
                cache_path=self._probe_cache_path,
            )
        except Exception:
            pass


def _normalize_located(value: Any) -> LocatedPoint:
    if isinstance(value, LocatedPoint):
        return value

    if isinstance(value, Point):
        return LocatedPoint(float(value.x), float(value.y), raw=value)

    metadata = _located_metadata(value)

    if isinstance(value, Mapping):
        return LocatedPoint(
            float(value.get("x", 0.0)),
            float(value.get("y", 0.0)),
            raw=value,
            **metadata,
        )

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return LocatedPoint(float(value[0]), float(value[1]), raw=value)

    if hasattr(value, "x") and hasattr(value, "y"):
        return LocatedPoint(
            float(value.x),
            float(value.y),
            raw=value,
            **metadata,
        )

    raise TypeError(f"unsupported locate result: {value!r}")


def _located_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        getter = value.get
    else:

        def getter(key: str, default: Any = None) -> Any:
            return getattr(value, key, default)

    step1 = getter("step1_xy")
    step1_xy = None

    if isinstance(step1, (tuple, list)) and len(step1) >= 2:
        step1_xy = (float(step1[0]), float(step1[1]))

    guesses = getter("guesses_executed")
    gate_triggered = getter("gate_triggered")
    gate_reasons = getter("gate_reasons") or ()
    input_tokens = getter("input_tokens", 0) or 0
    output_tokens = getter("output_tokens", 0) or 0
    mode_family = getter("mode_family")

    return {
        "confidence": _optional_float(getter("confidence")),
        "step1_xy": step1_xy,
        "guesses_executed": int(guesses) if guesses is not None else None,
        "gate_triggered": bool(gate_triggered) if gate_triggered is not None else None,
        "gate_reasons": tuple(str(reason) for reason in gate_reasons),
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        "mode_family": str(mode_family) if mode_family is not None else None,
    }


def _optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None

    return float(value)


def _refinement_crop_box(
    center: tuple[float, float],
    width: int,
    height: int,
    crop_side: int,
) -> tuple[int, int, int, int]:
    side = max(1, min(width, height, crop_side))
    half = side / 2.0
    left = max(0, min(width - side, round(center[0] - half)))
    top = max(0, min(height - side, round(center[1] - half)))

    return int(left), int(top), int(left + side), int(top + side)


def _combine_refined_located(
    coarse: LocatedPoint,
    refined: LocatedPoint,
    crop_box: tuple[int, int, int, int],
) -> LocatedPoint:
    left, top, _right, _bottom = crop_box
    guesses = None

    if coarse.guesses_executed is not None or refined.guesses_executed is not None:
        guesses = (coarse.guesses_executed or 0) + (refined.guesses_executed or 0)

    gate_triggered = None

    if coarse.gate_triggered is not None or refined.gate_triggered is not None:
        gate_triggered = bool(coarse.gate_triggered or refined.gate_triggered)

    return LocatedPoint(
        x=left + refined.x,
        y=top + refined.y,
        confidence=refined.confidence if refined.confidence is not None else coarse.confidence,
        raw={"coarse": coarse.raw, "refined": refined.raw, "crop_box": list(crop_box)},
        step1_xy=(coarse.x, coarse.y),
        guesses_executed=guesses,
        gate_triggered=gate_triggered,
        gate_reasons=tuple(coarse.gate_reasons) + tuple(refined.gate_reasons),
        input_tokens=coarse.input_tokens + refined.input_tokens,
        output_tokens=coarse.output_tokens + refined.output_tokens,
        mode_family=refined.mode_family or coarse.mode_family,
    )


def _combine_native_refined_located(
    coarse: LocatedPoint,
    refined: LocatedPoint,
    frame: ScreenFrame,
    crop_frame: ScreenFrame,
) -> LocatedPoint:
    frame_scale = frame.scale if frame.scale else 1.0
    crop_scale = crop_frame.scale if crop_frame.scale else 1.0
    phys_x = crop_frame.origin_x + refined.x / crop_scale
    phys_y = crop_frame.origin_y + refined.y / crop_scale
    frame_x = (phys_x - frame.origin_x) * frame_scale
    frame_y = (phys_y - frame.origin_y) * frame_scale
    guesses = None

    if coarse.guesses_executed is not None or refined.guesses_executed is not None:
        guesses = (coarse.guesses_executed or 0) + (refined.guesses_executed or 0)

    gate_triggered = None

    if coarse.gate_triggered is not None or refined.gate_triggered is not None:
        gate_triggered = bool(coarse.gate_triggered or refined.gate_triggered)

    crop_box = [
        crop_frame.origin_x,
        crop_frame.origin_y,
        crop_frame.origin_x + int(round(crop_frame.width / crop_scale)),
        crop_frame.origin_y + int(round(crop_frame.height / crop_scale)),
    ]

    return LocatedPoint(
        x=frame_x,
        y=frame_y,
        confidence=refined.confidence if refined.confidence is not None else coarse.confidence,
        raw={"coarse": coarse.raw, "refined": refined.raw, "crop_box": crop_box, "native": True},
        step1_xy=(coarse.x, coarse.y),
        guesses_executed=guesses,
        gate_triggered=gate_triggered,
        gate_reasons=tuple(coarse.gate_reasons) + tuple(refined.gate_reasons),
        input_tokens=coarse.input_tokens + refined.input_tokens,
        output_tokens=coarse.output_tokens + refined.output_tokens,
        mode_family=refined.mode_family or coarse.mode_family,
    )


def _shift_located(
    located: LocatedPoint,
    crop_box: tuple[int, int, int, int],
) -> LocatedPoint:
    left, top, _right, _bottom = crop_box
    step1_xy = (
        (left + located.step1_xy[0], top + located.step1_xy[1])
        if located.step1_xy is not None
        else None
    )

    return LocatedPoint(
        x=left + located.x,
        y=top + located.y,
        confidence=located.confidence,
        raw={"located": located.raw, "crop_box": list(crop_box)},
        step1_xy=step1_xy,
        guesses_executed=located.guesses_executed,
        gate_triggered=located.gate_triggered,
        gate_reasons=located.gate_reasons,
        input_tokens=located.input_tokens,
        output_tokens=located.output_tokens,
        mode_family=located.mode_family,
    )


def _rescale_located(value: Any, scale_x: float, scale_y: float) -> Any:
    if scale_x == 1.0 and scale_y == 1.0:
        return value

    if isinstance(value, Mapping):
        scaled = dict(value)
        scaled["x"] = float(value.get("x", 0.0)) * scale_x
        scaled["y"] = float(value.get("y", 0.0)) * scale_y
        step1 = value.get("step1_xy")

        if isinstance(step1, (tuple, list)) and len(step1) >= 2:
            scaled["step1_xy"] = (
                float(step1[0]) * scale_x,
                float(step1[1]) * scale_y,
            )

        return scaled

    if hasattr(value, "x") and hasattr(value, "y"):
        metadata = _located_metadata(value)
        step1_xy = metadata["step1_xy"]

        if step1_xy is not None:
            metadata["step1_xy"] = (step1_xy[0] * scale_x, step1_xy[1] * scale_y)

        return LocatedPoint(
            float(value.x) * scale_x,
            float(value.y) * scale_y,
            raw=value,
            **metadata,
        )

    return value
