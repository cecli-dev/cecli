"""``launch`` command parameters."""

from __future__ import annotations

import argparse

from ...models import LaunchResult
from .. import runtime

NAME = "launch"
HELP = "Launch an application and report its window."


def run(args: argparse.Namespace) -> int:
    client = runtime.make_client(args)
    result = client.launch(
        args.app,
        args.arg or [],
        cwd=args.cwd,
        wait_ms=args.wait_ms,
    )

    return runtime.emit(args, result.to_dict(), lambda: _print_result(result))


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("app", help="Executable name or path to launch.")
    parser.add_argument(
        "--arg",
        action="append",
        default=None,
        help="Argument passed to the application; repeat for several arguments.",
    )
    parser.add_argument("--cwd", default=None, help="Working directory for the launch.")
    parser.add_argument(
        "--wait-ms",
        type=int,
        default=None,
        help="How long the bridge may wait for the first window, in milliseconds.",
    )


def _print_result(result: LaunchResult) -> None:
    """Print a short human-readable launch summary."""

    pid = result.pid if result.pid is not None else "?"
    print(f"launched {result.app} (pid={pid})")

    if result.window is not None:
        print(f"window: {result.window.title or result.window.handle}")
