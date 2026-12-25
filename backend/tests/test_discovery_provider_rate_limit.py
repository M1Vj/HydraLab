"""Synthetic clock regression for the discovery limiter's per-provider ceiling."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import hydra.services.discovery.limiter as limiter_module
from hydra.services.discovery.limiter import ProviderRateLimiter


class ProviderRateLimiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_ceiling_is_independent_of_aggregate_ceiling(self):
        limiter = ProviderRateLimiter(
            aggregate_requests_per_second=10,
            provider_requests_per_second={"a": 1, "b": 1},
        )
        now = 0.0
        waits = []

        async def fake_sleep(seconds):
            nonlocal now
            self.assertEqual(waits, [], "Unexpected repeated wait")
            self.assertGreater(seconds, 0)
            waits.append(seconds)
            now += seconds

        # Replace only module-local bindings, never the process clock or
        # event loop's asyncio.sleep. The real asyncio.Lock already exists.
        with (
            patch.object(limiter_module, "time", SimpleNamespace(monotonic=lambda: now)),
            patch.object(limiter_module, "asyncio", SimpleNamespace(sleep=fake_sleep)),
        ):
            await limiter.wait_for_slot("a")
            await limiter.wait_for_slot("b")
            self.assertEqual(waits, [])
            await limiter.wait_for_slot("a")
            self.assertEqual(waits, [1.0])
            self.assertEqual(now, 1.0)
            await limiter.wait_for_slot("b")
            self.assertEqual(waits, [1.0])


if __name__ == "__main__":
    unittest.main()
