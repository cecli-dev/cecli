"""``snapshot`` command parameters."""

from __future__ import annotations

import argparse

from ...locator import select
from ...models import Element, Snapshot
from .. import runtime

NAME = "snapshot"
HELP = "Print the accessibility tree for a window."


def run(args: argparse.Namespace) -> int:
    window = runtime.require_window(args)

    if window is None:
        return runtime.refuse(args, "missing --window")

    client = runtime.make_client(args)
    snapshot = client.snapshot(
        window,
        args.max_depth,
        args.max_elements,
        args.exclude_role,
        actionable=args.actionable,
        collapse=args.collapse,
    )
    root, error = _resolve_root(snapshot, args.root)

    if error is not None:
        return runtime.refuse(args, error)

    elements = snapshot.elements if root is None else snapshot.subtree(root, args.subtree_depth)
    elements = runtime.filter_elements(elements, args.name, args.role)
    fmt = "json" if args.json else args.format
    lean = not args.verbose and fmt != "json"
    payload = snapshot.to_dict(lean=lean)

    if args.name or args.role or root is not None:
        payload["elements"] = [element.to_dict(lean=lean) for element in elements]

    if root is not None:
        payload["root"] = {
            "id": root.id,
            "control_type": root.control_type,
            "name": root.name,
            "path": root.path,
        }

    if snapshot.notes:
        payload["notes"] = list(snapshot.notes)

    return runtime.emit(
        args,
        payload,
        lambda: runtime.print_snapshot(snapshot, elements, root=root),
        format=fmt,
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-depth", type=int, default=None, help="Maximum tree depth.")
    parser.add_argument("--max-elements", type=int, default=None, help="Maximum elements.")
    parser.add_argument(
        "--root",
        default=None,
        metavar="SELECTOR",
        help="Only show this element's subtree, e.g. \"Pane[name='Sheet1']\".",
    )
    parser.add_argument(
        "--subtree-depth",
        type=int,
        default=None,
        metavar="N",
        help="Depth below --root to include (0 = root only); default keeps all.",
    )
    parser.add_argument("--name", default=None, help="Only show elements with this name.")
    parser.add_argument("--role", default=None, help="Only show elements with this role.")
    parser.add_argument(
        "--exclude-role",
        action="append",
        default=[],
        metavar="ROLE",
        help="Skip whole subtrees with this role (repeatable), e.g. --exclude-role Menu.",
    )
    parser.add_argument(
        "--actionable",
        action="store_true",
        help="Prune anonymous containers and reparent their children.",
    )
    parser.add_argument(
        "--collapse",
        action="store_true",
        help="With --actionable, collapse single-child non-landmark wrappers.",
    )
    parser.add_argument(
        "--format",
        choices=("toon", "json", "lines"),
        default="toon",
        help="Output format: TOON (default, compact tabular record), JSON, or a tree.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Include geometry, runtime ids, pattern lists and paths.",
    )


def _resolve_root(snapshot: Snapshot, selector: str | None) -> tuple[Element | None, str | None]:
    """Resolve ``--root`` against the snapshot, returning an error message on failure."""

    if selector is None:
        return None, None

    try:
        matches = select(snapshot.elements, selector)
    except ValueError as exc:
        return None, f"bad --root selector {selector!r}: {exc}"

    if not matches:
        return None, f"no element matches --root {selector!r}"

    if len(matches) > 1:
        ids = ", ".join(str(element.id) for element in matches)
        return None, f"--root {selector!r} matched {len(matches)} elements (ids: {ids})"

    return matches[0], None
