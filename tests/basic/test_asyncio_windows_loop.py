"""Recovery tests for the Windows resilient asyncio loops."""

from __future__ import annotations

import asyncio
import threading
import unittest

from cecli.helpers.windows.asyncio_windows import ResilientSelectorEventLoop


class ResilientSelectorEventLoopTest(unittest.TestCase):
    def test_reset_self_pipe_keeps_wakeups_working(self) -> None:
        async def exercise() -> None:
            loop = asyncio.get_running_loop()
            old_ssock = loop._ssock

            loop._csock.close()
            await asyncio.sleep(0.05)

            self.assertIsNot(loop._ssock, old_ssock)
            self.assertEqual(loop._internal_fds, 1)

            future = loop.create_future()
            threading.Thread(
                target=lambda: loop.call_soon_threadsafe(future.set_result, "woke")
            ).start()
            self.assertEqual(await asyncio.wait_for(future, 2), "woke")

        loop = ResilientSelectorEventLoop()

        try:
            loop.run_until_complete(exercise())
        finally:
            loop.close()

    def test_closed_loop_self_pipe_is_safe(self) -> None:
        loop = ResilientSelectorEventLoop()
        loop.close()
        loop.close()


if __name__ == "__main__":
    unittest.main()
