"""``keys`` verb parameters."""

from __future__ import annotations

import argparse
from typing import Any

from ...client import AppClient, _target_for
from ...models import ActionResult
from .. import runtime
from ..common import add_selector_option, add_target_options

NAME = "keys"
HELP = "Send keystrokes to a window or element."


def run(args: argparse.Namespace) -> int:
    return runtime.run_verb(execute, args, execute_locator)


def execute(
    args: argparse.Namespace,
    client: AppClient,
    window: str,
    target: dict[str, Any] | None,
    point: dict[str, int] | None,
    delivery_mode: str | None,
) -> ActionResult:
    return client.keys(
        window,
        args.keys,
        target,
        chord=args.chord,
        chords=args.chords,
        delivery_mode=delivery_mode,
    )


def execute_locator(
    locator, args: argparse.Namespace, client: AppClient, window: str
) -> ActionResult:
    return client.keys(
        window,
        args.keys,
        _target_for(locator.wait()),
        chord=args.chord,
        chords=args.chords,
        delivery_mode=getattr(args, "delivery_mode", None),
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    add_target_options(parser)
    add_selector_option(parser)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--keys",
        help=(
            "SendKeys specification: ^ ctrl, ! alt, + shift, ~ meta (e.g. ^s); "
            "named keys in braces ({ENTER}, {TAB}, {F5}); {+} {!} {^} {~} type "
            "those characters literally."
        ),
    )
    group.add_argument(
        "--chord",
        help="One human-readable chord, e.g. Ctrl+Shift+S or Alt+F4.",
    )
    group.add_argument(
        "--chords",
        nargs="+",
        help="Several human-readable chords sent in order.",
    )
