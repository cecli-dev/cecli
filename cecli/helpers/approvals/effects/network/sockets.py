"""Socket and reverse-shell handlers: nc, ncat, netcat, socat."""

from typing import List

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.network.common import (
    _address_host_port,
    _effect,
    _is_connect_address,
    _is_listen_address,
    _parse,
)
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

NC_LONG_VALUE_FLAGS = (
    "--exec",
    "--sh-exec",
    "--source-port",
    "--source",
    "--port",
    "--wait",
    "--proxy",
    "--proxy-type",
    "--idle-timeout",
    "--max-conns",
    "--ssl-cert",
    "--ssl-key",
    "--ssl-ciphers",
)
NC_SHORT_VALUE_FLAGS = frozenset("epsxwim")
NC_REVERSE_FLAGS = ("-l", "--listen", "--sh-exec", "-e", "--exec")

SOCAT_LONG_VALUE_FLAGS = (
    "--logfile",
    "--statistics",
    "--version",
    "--help",
)
SOCAT_SHORT_VALUE_FLAGS = frozenset("tTb")


@handler("nc", "ncat", "netcat")
def nc(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe a netcat listener/exec as a reverse shell or a plain request."""
    args = _parse(command.argv[1:], NC_LONG_VALUE_FLAGS, NC_SHORT_VALUE_FLAGS)
    host = args.operands[0] if args.operands else None
    port = args.value("-p") or args.value("--port")

    if port is None and len(args.operands) > 1 and args.operands[1].isdigit():
        port = args.operands[1]

    if args.has(*NC_REVERSE_FLAGS):
        remote_command = args.value("-e") or args.value("--exec") or args.value("--sh-exec") or True
        return [
            _effect(
                vocab.NETWORK_REVERSE_SHELL,
                command,
                host=host,
                port=port,
                remote_command=remote_command,
            )
        ]

    if host is None:
        return []

    return [_effect(vocab.NETWORK_REQUEST, command, host=host, port=port)]


@handler("socat")
def socat(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe a socat listener/exec pair as a reverse shell."""
    args = _parse(command.argv[1:], SOCAT_LONG_VALUE_FLAGS, SOCAT_SHORT_VALUE_FLAGS)
    addresses = args.operands
    joined = " ".join(addresses).lower()
    listens = any(_is_listen_address(address) for address in addresses)
    connects = any(_is_connect_address(address) for address in addresses)

    if listens or ("exec" in joined and connects):
        host, port = _address_host_port(addresses, listens=listens)
        return [
            _effect(
                vocab.NETWORK_REVERSE_SHELL,
                command,
                host=host,
                port=port,
                addresses=list(addresses),
            )
        ]

    if not addresses:
        return []

    host, port = _address_host_port(addresses, listens=True)

    return [
        _effect(
            vocab.NETWORK_REQUEST,
            command,
            address=addresses[0],
            host=host,
            port=port,
        )
    ]


# ncat and netcat share the nc implementation for direct imports.
ncat = nc
netcat = nc
