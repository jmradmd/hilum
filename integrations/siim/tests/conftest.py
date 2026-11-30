# SPDX-License-Identifier: Apache-2.0
import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from integrations.siim import RateLimiter


class VirtualClock:
    def __init__(self):
        self.origin = datetime(2026, 11, 30, 18, tzinfo=UTC)
        self.elapsed = 0.0
        self.sleeps = []

    def now(self):
        return self.origin + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.elapsed += seconds

    async def async_sleep(self, seconds):
        self.sleep(seconds)
        await asyncio.sleep(0)

    def limiter(self, *, async_sleep=None, **kwargs):
        return RateLimiter(
            clock=self.monotonic, wall_clock=self.now, sleep=self.sleep,
            async_sleep=async_sleep or self.async_sleep, jitter=lambda: 0.0, **kwargs,
        )


@pytest.fixture
def clock():
    return VirtualClock()
