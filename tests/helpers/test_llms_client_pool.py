"""Unit tests for persistent httpx client pooling in cecli.helpers.llms.runtime."""

from __future__ import annotations

import asyncio

from cecli.helpers.llms import runtime


def test_make_client_reuses_underlying_client_within_same_event_loop():
    async def run():
        async with runtime.make_client(timeout=15.0, verify=True) as first:
            first_client = first._client

        async with runtime.make_client(timeout=30.0, verify=True) as second:
            second_client = second._client

        assert first_client is second_client
        assert not first_client.is_closed
        assert first._timeout == 15.0
        assert second._timeout == 30.0

    asyncio.run(run())


def test_make_client_separates_pool_by_verify_and_bypasses_custom_hooks():
    async def _noop_hook(_response):
        return None

    async def run():
        async with runtime.make_client(timeout=10.0, verify=True) as verified:
            c_true = verified._client

        async with runtime.make_client(timeout=10.0, verify=False) as unverified:
            c_false = unverified._client

        assert c_true is not c_false

        async with runtime.make_client(
            timeout=10.0,
            verify=True,
            event_hooks={"response": [_noop_hook]},
        ) as custom:
            assert not isinstance(custom, runtime._PooledClientLease)
            assert custom is not c_true

    asyncio.run(run())
