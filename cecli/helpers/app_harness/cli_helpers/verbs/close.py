"""``close`` verb parameters."""

from __future__ import annotations

import argparse

from .. import runtime

NAME = "close"
HELP = "Close a window through its close action."


def run(args: argparse.Namespace) -> int:
    window = runtime.require_window(args)

    if window is None:
        return runtime.refuse(args, "missing --window")

    client = runtime.make_client(args)
    result = client.close(window)
    code = runtime.action_exit(result)

    return runtime.emit(args, result.to_dict(), lambda: runtime.print_action(result), code=code)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    del parser
