"""Lightweight test double replacing removed ``LalcLocator`` in unit tests."""

from __future__ import annotations

from typing import Any, Callable, Optional

from cecli.helpers.computer_use.grounding.direct_vlm import LocatedPoint
from cecli.helpers.computer_use.types import ScreenFrame


class FakeLocator:
    """Minimal locator stub supporting ``locate_fn`` and optional ``decision_client``."""

    def __init__(
        self,
        *,
        locate_fn: Optional[Callable[[ScreenFrame, str], Any]] = None,
        lalc: Any = None,
        decision_client: Any = None,
        session_id: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        self._locate_fn = locate_fn
        self._lalc = lalc
        self.decision_client = (
            decision_client if decision_client is not None else getattr(lalc, "client", None)
        )
        self.session_id = session_id
        self.calls: list[tuple[str, str]] = []
        self.crop_fn: Any = None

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
        self.calls.append((frame.frame_id, description))

        if self._locate_fn is None:
            raise RuntimeError("FakeLocator requires locate_fn")

        result = self._locate_fn(frame, description)

        if isinstance(result, LocatedPoint):
            return result

        if isinstance(result, tuple) and len(result) == 2:
            return LocatedPoint(x=float(result[0]), y=float(result[1]))

        if isinstance(result, dict):
            return LocatedPoint(
                x=float(result["x"]),
                y=float(result["y"]),
                confidence=result.get("confidence"),
            )

        return LocatedPoint(x=float(result.x), y=float(result.y))

    def locate_near_point(
        self,
        frame: ScreenFrame,
        description: str,
        cursor_xy: tuple[float, float],
        **kwargs: Any,
    ) -> LocatedPoint:
        return self.locate(frame, description, cursor_xy=cursor_xy, **kwargs)
