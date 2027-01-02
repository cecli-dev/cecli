"""Core data types and protocols for the computer-use goal loop."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Union


@dataclass(frozen=True)
class Point:
    """A screen-space point in physical pixels."""

    x: int = 0
    y: int = 0

    def to_dict(self) -> dict[str, int]:
        """Return a JSON-serializable representation."""

        return {"x": self.x, "y": self.y}


@dataclass
class ScreenFrame:
    """One captured screen image plus its coordinate metadata."""

    frame_id: str
    png: bytes
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    scale: float = 1.0
    captured_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return frame metadata without embedding the image bytes."""

        return {
            "frame_id": self.frame_id,
            "width": self.width,
            "height": self.height,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
            "scale": self.scale,
            "captured_at": self.captured_at,
        }


@dataclass
class BackendResult:
    """Outcome of one backend action, mirroring app-harness conventions."""

    action: str = ""
    delivered: bool = False
    verified: bool = False
    uncertain: bool = False
    value: Optional[str] = None
    message: Optional[str] = None
    outcome: Optional[str] = None

    @property
    def ok(self) -> bool:
        """True when the action was delivered and confirmed."""

        return self.delivered and self.verified and not self.uncertain

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        return asdict(self)


@dataclass
class GoalRequest:
    """Input for one ephemeral goal loop run."""

    goal: str
    success_criteria: str
    app: Optional[str] = None
    inputs: Optional[Any] = None
    max_steps: int = 4096
    timeout_s: Optional[float] = None


@dataclass
class GoalState:
    """Compact state passed to the planner on each step.

    Only the current frame is included; previous frames are never retained.
    """

    goal: str
    success_criteria: str
    app: Optional[str]
    inputs: Optional[Any]
    step: int
    max_steps: int
    scratchpad: list[str] = field(default_factory=list)
    last_action: Optional[dict[str, Any]] = None
    frame: Optional[ScreenFrame] = None
    inspect_frame: Optional[ScreenFrame] = None
    inspect_label: Optional[str] = None
    cursor_xy: Optional[tuple[float, float]] = None
    windows: Optional[list[str]] = None
    active_window: Optional[str] = None
    active_window_is_dialog: bool = False
    steering: list[str] = field(default_factory=list)
    elapsed_since_last_action_ms: Optional[int] = None
    clipboard_preview: Optional[str] = None

    @property
    def frame_id(self) -> Optional[str]:
        """Current frame identifier, if a frame is attached."""

        return self.frame.frame_id if self.frame is not None else None

    @property
    def png(self) -> Optional[bytes]:
        """Current frame image bytes, if a frame is attached."""

        return self.frame.png if self.frame is not None else None

    @property
    def width(self) -> Optional[int]:
        """Current frame width, if a frame is attached."""

        return self.frame.width if self.frame is not None else None

    @property
    def height(self) -> Optional[int]:
        """Current frame height, if a frame is attached."""

        return self.frame.height if self.frame is not None else None

    @property
    def origin_x(self) -> int:
        """Current frame horizontal origin."""

        return self.frame.origin_x if self.frame is not None else 0

    @property
    def origin_y(self) -> int:
        """Current frame vertical origin."""

        return self.frame.origin_y if self.frame is not None else 0

    @property
    def scale(self) -> float:
        """Current frame pixel scale."""

        return self.frame.scale if self.frame is not None else 1.0

    @property
    def captured_at(self) -> float:
        """Current frame capture timestamp."""

        return self.frame.captured_at if self.frame is not None else 0.0

    @property
    def current_frame(self) -> Optional[ScreenFrame]:
        """Alias for ``frame``."""

        return self.frame


@dataclass
class GoalStepResult:
    """Compact record of one planner action and its execution outcome."""

    step: int
    action: str
    status: str
    target: Optional[str] = None
    resolved_point: Optional[Point] = None
    confidence: Optional[float] = None
    result: Optional[dict[str, Any]] = None
    frame_id: Optional[str] = None
    message: Optional[str] = None
    action_input: Optional[dict[str, Any]] = None
    location: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation."""

        data = asdict(self)

        if self.resolved_point is not None:
            data["resolved_point"] = self.resolved_point.to_dict()

        return data


@dataclass
class GoalResult:
    """Compact result of a goal loop run without frame history."""

    status: str
    summary: str
    steps: list[GoalStepResult] = field(default_factory=list)
    final_frame: Optional[ScreenFrame] = None
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """True when the goal loop completed successfully."""

        return self.status == "completed"

    def to_dict(self) -> dict[str, Any]:
        """Return a compact JSON-serializable representation."""

        return {
            "status": self.status,
            "summary": self.summary,
            "steps": [step.to_dict() for step in self.steps],
            "final_frame": self.final_frame.to_dict() if self.final_frame is not None else None,
            "usage": dict(self.usage),
        }


class Planner(Protocol):
    """Produces the next action mapping given the current compact state."""

    def next_action(self, state: GoalState) -> Mapping[str, Any]:
        """Return an action mapping for the current state."""

        ...


class ScreenBackend(Protocol):
    """Synchronous screen capture and OS-level input backend."""

    def observe(self) -> ScreenFrame:
        """Capture a fresh screen frame."""

        ...

    def click(self, point: Point, button: str = "left", count: int = 1) -> Any:
        """Click at ``point``."""

        ...

    def move(self, point: Point) -> Any:
        """Move the pointer to ``point``."""

        ...

    def drag(self, start: Point, end: Point, duration_ms: int = 250) -> Any:
        """Drag from ``start`` to ``end``."""

        ...

    def scroll(self, direction: str, amount: Any, point: Optional[Point] = None) -> Any:
        """Scroll in ``direction`` by ``amount``."""

        ...

    def type_text(self, text: str) -> Any:
        """Type ``text``."""

        ...

    def key(self, keys: Any) -> Any:
        """Press a key or key chord."""

        ...


class ControlLease(Protocol):
    """Exclusive control lease shared by computer-use owners."""

    def acquire(self, owner: str, task_id: str, ttl_ms: int) -> Any:
        """Acquire the lease or raise a busy error."""

        ...

    def renew(self, lease_id: Any) -> Any:
        """Extend an active lease."""

        ...

    def release(self, lease_id: Any) -> Any:
        """Release a held lease."""

        ...


PlannerCallable = Callable[[GoalState], Mapping[str, Any]]
LocatorResult = Union[Any, Mapping[str, Any], Point]


def point_from(value: Any) -> Point:
    """Coerce a point mapping, sequence, or ``Point`` into a ``Point``."""

    if isinstance(value, Point):
        return value

    if isinstance(value, Mapping):
        if "x" not in value or "y" not in value:
            raise ValueError(f"point mapping requires x and y: {value!r}")

        return Point(int(round(float(value["x"]))), int(round(float(value["y"]))))

    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return Point(int(round(float(value[0]))), int(round(float(value[1]))))

    raise ValueError(f"unsupported point value: {value!r}")


def frame_point(frame: ScreenFrame, x: float, y: float) -> Point:
    """Convert frame-local coordinates into physical screen coordinates."""

    scale = frame.scale if frame.scale else 1.0

    return Point(
        int(round(frame.origin_x + x / scale)),
        int(round(frame.origin_y + y / scale)),
    )


def point_to_frame_xy(frame: ScreenFrame, point: Point) -> tuple[float, float]:
    """Convert a physical screen point into frame-local coordinates."""

    scale = frame.scale if frame.scale else 1.0

    return (
        float(point.x - frame.origin_x) * scale,
        float(point.y - frame.origin_y) * scale,
    )
