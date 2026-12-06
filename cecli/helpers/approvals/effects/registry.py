"""Command handler registry and effect post-processing."""

from typing import Callable, Dict, List

from cecli.helpers.approvals.effects import paths
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

Handler = Callable[[ResolvedCommand, EvalContext], List[Effect]]
_HANDLERS: Dict[str, Handler] = {}


def handler(*names: str):
    """Register a handler for one or more command basenames."""

    def decorator(func: Handler) -> Handler:
        for name in names:
            _HANDLERS[name] = func

        return func

    return decorator


def handlers() -> Dict[str, Handler]:
    return dict(_HANDLERS)


def emit(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Run the handler for a command and normalize path classes."""
    func = _HANDLERS.get(command.name)

    if func is None:
        return []

    effects = func(command, ctx) or []
    normalized = []

    for effect in effects:
        if effect.target is not None and effect.path_class is None:
            effect = effect.classify(paths.classify(effect.target, ctx))

        normalized.append(effect)

    return normalized


def clear() -> None:
    _HANDLERS.clear()
