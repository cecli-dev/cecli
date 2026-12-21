"""Computer-use goal loop, screen backend, and lease primitives."""

from cecli.helpers.computer_use.config import (
    ComputerUseConfigError,
    ComputerUseSettings,
    resolve_computer_use_settings,
    select_vision_planner_model,
)
from cecli.helpers.computer_use.goal_loop import (
    GoalLoop,
    LalcLocator,
    LocatedPoint,
)
from cecli.helpers.computer_use.grounding.lalc import (
    LalcConfig,
    LocateResult,
    LookAndLookCloser,
    ProbeResult,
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
    "FakeScreenBackend",
    "GoalAlreadyRunning",
    "GoalLoop",
    "GoalRequest",
    "GoalResult",
    "GoalState",
    "GoalStepResult",
    "InMemoryControlLease",
    "LalcConfig",
    "LalcLocator",
    "LeaseInfo",
    "LocatedPoint",
    "LocateResult",
    "LookAndLookCloser",
    "ManagedGoal",
    "Planner",
    "PlannerCallable",
    "Point",
    "ProbeResult",
    "ScreenBackend",
    "ScreenFrame",
    "get_goal_manager",
    "resolve_computer_use_settings",
    "select_vision_planner_model",
]
