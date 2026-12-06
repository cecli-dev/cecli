"""Effect handlers for container runtimes and cluster tooling."""

from typing import List, Sequence, Set

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.flags import ParsedArgs, parse
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

CONTAINER_VALUE_FLAGS = (
    "--config",
    "--context",
    "--host",
    "--log-level",
    "--filter",
    "--format",
    "--until",
    "--keep-storage",
    "--label",
    "--platform",
)
CONTAINER_SHORT_VALUE_FLAGS = frozenset("H")

KUBECTL_VALUE_FLAGS = (
    "--kubeconfig",
    "--context",
    "--namespace",
    "--cluster",
    "--user",
    "--server",
    "--token",
    "--as",
    "--as-group",
    "--request-timeout",
    "--certificate-authority",
    "--client-certificate",
    "--client-key",
    "--output",
    "--raw",
    "--selector",
    "--field-selector",
    "--grace-period",
    "--timeout",
    "--cascade",
    "--dry-run",
    "--filename",
)
KUBECTL_SHORT_VALUE_FLAGS = frozenset("nsofl")

CLUSTER_DELETE_RESOURCES = {
    "namespace",
    "namespaces",
    "ns",
    "pv",
    "persistentvolume",
    "persistentvolumes",
}


@handler("docker")
def docker(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe docker prune operations."""
    return _engine_effects(command)


@handler("podman")
def podman(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe podman prune and reset operations."""
    return _engine_effects(command)


@handler("nerdctl")
def nerdctl(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe nerdctl prune operations."""
    return _engine_effects(command)


@handler("crictl")
def crictl(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe crictl image pruning."""
    args = _parse(command.argv[1:], CONTAINER_VALUE_FLAGS, CONTAINER_SHORT_VALUE_FLAGS)
    tokens = [operand.lower() for operand in args.operands]

    if tokens and tokens[0] in {"rmi", "rmp"} and args.has("--prune"):
        return [_effect(vocab.CONTAINER_PRUNE, command)]

    return []


@handler("kubectl")
def kubectl_effects(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe cluster-wide kubectl deletes (namespaces, PVs, --all, --raw)."""
    args = _parse(command.argv[1:], KUBECTL_VALUE_FLAGS, KUBECTL_SHORT_VALUE_FLAGS)
    tokens = [operand.lower() for operand in args.operands]

    if "delete" not in tokens:
        return []

    delete_index = tokens.index("delete")
    resources = tokens[delete_index + 1 :]
    all_resources = args.has("--all")

    if args.has("--raw") or all_resources:
        return [
            _effect(
                vocab.CONTAINER_CLUSTER_DELETE,
                command,
                all=all_resources,
                raw=args.has("--raw"),
            )
        ]

    for resource in resources:
        if resource in CLUSTER_DELETE_RESOURCES:
            return [
                _effect(
                    vocab.CONTAINER_CLUSTER_DELETE,
                    command,
                    resource=resource,
                    name=_name_after(resources, resource),
                )
            ]

    return []


def _engine_effects(command: ResolvedCommand) -> List[Effect]:
    args = _parse(command.argv[1:], CONTAINER_VALUE_FLAGS, CONTAINER_SHORT_VALUE_FLAGS)
    tokens = [operand.lower() for operand in args.operands]

    if not tokens:
        return []

    if tokens[:2] in (
        ["system", "reset"],
        ["machine", "reset"],
        ["system", "prune"],
        ["container", "prune"],
        ["image", "prune"],
        ["builder", "prune"],
    ):
        effects = [_effect(vocab.CONTAINER_PRUNE, command, target=tokens[0])]

        if tokens[0] == "system" and args.has("--volumes", "-v"):
            effects.append(
                _effect(
                    vocab.CONTAINER_VOLUME_PRUNE,
                    command,
                    all=args.has("--all", "-a"),
                    target="system",
                )
            )

        return effects

    if tokens[:2] == ["volume", "prune"]:
        return [
            _effect(
                vocab.CONTAINER_VOLUME_PRUNE,
                command,
                all=args.has("--all", "-a"),
            )
        ]

    return []


def _name_after(resources: Sequence[str], resource: str) -> str:
    names = [token for token in resources if not token.startswith("-")]

    try:
        index = names.index(resource)
    except ValueError:
        return ""

    if index + 1 < len(names):
        return names[index + 1]

    return ""


def _parse(
    argv: Sequence[str],
    value_flags: Sequence[str] = (),
    short_value_flags: Set[str] = frozenset(),
) -> ParsedArgs:
    short_value_flags = set(short_value_flags)

    return parse(argv, value_flags=value_flags, short_value_flags=short_value_flags)


def _effect(kind: str, command: ResolvedCommand, **attributes) -> Effect:
    return Effect(kind, command.name, attributes=attributes)
