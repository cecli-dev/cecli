"""Computer-use goal loop, screen backend, and lease primitives."""

from cecli.helpers.computer_use.config import (
    ComputerUseConfigError,
    ComputerUseSettings,
    resolve_computer_use_settings,
    select_vision_planner_model,
)
from cecli.helpers.computer_use.goal_loop import GoalLoop
from cecli.helpers.computer_use.grounding.direct_vlm import (
    DirectVlmLocator,
    LocatedPoint,
    parse_norm1000_xy,
)
from cecli.helpers.computer_use.grounding.screen import FakeScreenBackend
from cecli.helpers.computer_use.lease import (
    ControlBusy,
    InMemoryControlLease,
    LeaseInfo,
)
from cecli.helpers.computer_use.manager import (
    ComputerGoalManager,
    GoalAlreadyRunning,
    ManagedGoal,
    get_goal_manager,
)
from cecli.helpers.computer_use.planner.coder import ComputerCoderPlanner
from cecli.helpers.computer_use.types import (
    BackendResult,
    ControlLease,
    GoalRequest,
    GoalResult,
    GoalState,
    GoalStepResult,
    Planner,
    PlannerCallable,
    Point,
    ScreenBackend,
    ScreenFrame,
)

__all__ = [
    "BackendResult",
    "ComputerGoalManager",
    "ComputerCoderPlanner",
    "ComputerUseConfigError",
    "ComputerUseSettings",
    "ControlBusy",
    "ControlLease",
    "DirectVlmLocator",
    "FakeScreenBackend",
    "GoalAlreadyRunning",
    "GoalLoop",
    "GoalRequest",
    "GoalResult",
    "GoalState",
    "GoalStepResult",
    "InMemoryControlLease",
    "LeaseInfo",
    "LocatedPoint",
    "ManagedGoal",
    "parse_norm1000_xy",
    "Planner",
    "PlannerCallable",
    "Point",
    "ScreenBackend",
    "ScreenFrame",
    "get_goal_manager",
    "resolve_computer_use_settings",
    "select_vision_planner_model",
]
