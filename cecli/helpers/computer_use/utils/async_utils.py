"""Shared sync-over-async helpers for the computer-use package."""

from __future__ import annotations

import asyncio
import inspect
import threading
from typing import Any


def run_awaitable_sync(value: Any, *, exceptions: Any = BaseException) -> Any:
    """Run a value or awaitable synchronously, preserving running-loop safety.

    ``exceptions`` controls which exception classes raised inside the worker
    thread are captured and re-raised on the calling thread.
    """

    if not inspect.isawaitable(value):
        return value

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)

    result: dict[str, Any] = {}
    error: dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(value)
        except exceptions as exc:
            error["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)

    thread.start()
    thread.join()

    if error:
        raise error["error"]

    return result.get("value")
