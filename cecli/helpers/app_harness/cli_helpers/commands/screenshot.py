"""``screenshot`` command parameters."""

from __future__ import annotations

import argparse
import struct
from io import BytesIO
from pathlib import Path

from ...client import AppHarnessError
from ...models import Window
from .. import runtime
from ..common import add_selector_option, add_target_options

NAME = "screenshot"
HELP = "Capture a window to a PNG file."


def run(args: argparse.Namespace) -> int:
    full_screen = bool(getattr(args, "full_screen", False))
    window = runtime.require_window(args)

    if full_screen:
        conflict = _full_screen_conflict(args)

        if conflict is not None:
            return runtime.refuse(args, conflict)

        window = window or ""
    elif window is None:
        return runtime.refuse(args, "missing --window")

    selector = getattr(args, "selector", None)
    target = runtime.target_from_options(args)

    if selector is not None:
        conflict = runtime.selector_conflict(args)

        if conflict is not None:
            return runtime.refuse(args, conflict)

    if not full_screen and target is None and _point_flags(args):
        return runtime.refuse(args, "--x and --y are not valid for screenshot")

    client = runtime.make_client(args)
    data = client.screenshot(window, target=target, selector=selector, full_screen=full_screen)

    if not data:
        return runtime.fail(
            args, AppHarnessError("backend_error", "the bridge returned an empty image"), 1
        )

    try:
        windows = client.windows()
    except AppHarnessError:
        windows = []

    info = _match_window(windows, window)
    width, height = _png_size(data)
    payload: dict[str, object] = {
        "path": str(Path(args.out).expanduser()),
        "bytes": len(data),
        "image_width": width,
        "image_height": height,
        "window": _window_summary(info),
    }

    if info is not None and info.bounds is not None and info.bounds.width and info.bounds.height:
        if width and height:
            payload["scale_x"] = width / info.bounds.width
            payload["scale_y"] = height / info.bounds.height

    if args.rescale:
        if info is None or info.bounds is None:
            return runtime.fail(
                args,
                AppHarnessError("unsupported", "cannot rescale: no window bounds from the bridge"),
                1,
            )

        data, error = _rescale(data, info.bounds.width, info.bounds.height)

        if error is not None:
            return runtime.fail(args, AppHarnessError("unsupported", error), 1)

        payload["original_width"] = width
        payload["original_height"] = height
        payload["original_scale_x"] = payload.get("scale_x")
        payload["original_scale_y"] = payload.get("scale_y")
        payload["rescaled"] = True
        payload["bytes"] = len(data)
        payload["image_width"] = info.bounds.width
        payload["image_height"] = info.bounds.height
        payload["scale_x"] = 1.0
        payload["scale_y"] = 1.0

    out_path = Path(args.out).expanduser()
    out_path.write_bytes(data)
    return runtime.emit(args, payload, lambda: _print_payload(payload))


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", default="screenshot.png", help="Output PNG path.")
    parser.add_argument(
        "--rescale",
        action="store_true",
        help="Resize the image to the window bounds so pixels map to screen units.",
    )
    parser.add_argument(
        "--full-screen",
        dest="full_screen",
        action="store_true",
        help="Capture the full screen; --window is optional.",
    )
    add_target_options(parser)
    add_selector_option(parser)


def _full_screen_conflict(args: argparse.Namespace) -> str | None:
    """Return a refusal message when --full-screen was mixed with a target."""

    if getattr(args, "selector", None) is not None:
        return "--full-screen cannot be combined with --selector"

    if runtime.target_from_options(args) or _point_flags(args):
        return "--full-screen cannot be combined with element target options"

    return None


def _point_flags(args: argparse.Namespace) -> bool:
    """True when an explicit screen point was supplied."""

    return getattr(args, "x", None) is not None or getattr(args, "y", None) is not None


def _png_size(data: bytes) -> tuple[int | None, int | None]:
    """Read image dimensions from the PNG IHDR chunk."""

    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return None, None

    width, height = struct.unpack(">II", data[16:24])

    return width, height


def _match_window(windows: list[Window], reference: str) -> Window | None:
    """Find the captured window in the bridge's window list."""

    needle = reference.casefold()

    for window in windows:
        if window.handle.casefold() == needle:
            return window

    for window in windows:
        if needle and needle in (window.title or "").casefold():
            return window

    for window in windows:
        if window.process_name and needle in window.process_name.casefold():
            return window

    return None


def _window_summary(window: Window | None) -> dict[str, object] | None:
    """Describe the matched window and its bounds for the payload."""

    if window is None:
        return None

    summary: dict[str, object] = {"handle": window.handle, "title": window.title}

    if window.bounds is not None:
        summary["bounds"] = {
            "left": window.bounds.left,
            "top": window.bounds.top,
            "width": window.bounds.width,
            "height": window.bounds.height,
        }

    return summary


def _rescale(data: bytes, width: int, height: int) -> tuple[bytes, str | None]:
    """Resize the PNG to ``width`` x ``height``; return an error message on failure."""

    if width <= 0 or height <= 0:
        return data, "window bounds are empty; cannot rescale"

    try:
        from PIL import Image
    except ImportError:
        return data, "Pillow is required for --rescale"

    with Image.open(BytesIO(data)) as image:
        resized = image.convert("RGBA").resize((width, height), Image.LANCZOS)

    buffer = BytesIO()
    resized.save(buffer, format="PNG")

    return buffer.getvalue(), None


def _print_payload(payload: dict[str, object]) -> None:
    print(payload["path"])

    if payload.get("scale_x") is not None:
        print(
            f"image {payload['image_width']}x{payload['image_height']} "
            f"maps to window scale {payload['scale_x']:.3f}x{payload['scale_y']:.3f}"
        )

    if payload.get("rescaled"):
        print("rescaled to the window bounds")
