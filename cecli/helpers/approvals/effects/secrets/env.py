"""Environment variable and shell tracing secret handlers."""

import re
from typing import List

from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.effects.secrets.common import (
    _finish,
    _parse,
    _redirect_write_effects,
)
from cecli.helpers.approvals.effects.vocabulary import SECRET_READ_ENV
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

SECRET_NAME = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|CREDENTIAL|PRIVATE_KEY)", re.IGNORECASE
)


@handler("echo", "printf")
def echo_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Emit an environment read when an expansion names a secret variable."""
    effects = []

    for word in command.words[1:]:
        if word.dynamic and _looks_secret(word.value):
            effects.append(
                Effect(SECRET_READ_ENV, command.name, attributes={"name": _secret_name(word.value)})
            )

    effects.extend(_redirect_write_effects(command, ctx))
    return _finish(effects)


@handler("printenv")
def printenv_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """A bare printenv dumps the environment; named args must look secret."""
    names = [arg for arg in command.argv[1:] if not arg.startswith("-")]
    effects = []

    if not names:
        effects.append(Effect(SECRET_READ_ENV, command.name, attributes={"all_env": True}))
    else:
        for name in names:
            if _looks_secret(name):
                effects.append(
                    Effect(SECRET_READ_ENV, command.name, attributes={"name": _secret_name(name)})
                )

    effects.extend(_redirect_write_effects(command, ctx))
    return _finish(effects)


@handler("set")
def set_handler(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Shell tracing prints expanded values, including secrets."""
    args = _parse(command.argv[1:], short_value_flags=("-o",))
    tracing = args.has("-x", "--xtrace")
    tracing = tracing or (args.has("-o") and args.value("-o") == "xtrace")

    if not tracing:
        return []

    return [Effect(SECRET_READ_ENV, command.name, attributes={"trace": True})]


def _looks_secret(text: str) -> bool:
    return bool(SECRET_NAME.search(text or ""))


def _secret_name(text: str) -> str:
    match = re.search(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", text or "")

    if match:
        return match.group(1)

    return text
