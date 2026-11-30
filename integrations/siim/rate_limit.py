# SPDX-License-Identifier: Apache-2.0
"""Shared request pacing and cooldown for synchronous and asynchronous clients."""

import asyncio
import math
import random
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


class RateLimitDeadline(TimeoutError):
    """No request could be admitted within the caller's deadline."""


class RateLimiter:
    def __init__(
        self,
        rate: float = 10.0,
        burst: int = 4,
        max_in_flight: int = 4,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        async_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ):
        if not (0 < rate <= 10 and 1 <= burst <= 4 and 1 <= max_in_flight <= 4):
            raise ValueError("SIIM limiter requires rate <= 10, burst <= 4 and in-flight <= 4")
        self._rate = rate
        self._burst = burst
        self._rolling_cap = max(1, math.floor(rate))
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._async_sleep = async_sleep
        self._jitter = jitter
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self._waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}
        self._starts: deque[float] = deque()
        self._tokens = float(burst)
        self._updated_at = clock()
        self._paused_until = self._updated_at

    def _retry_delay(self, value: str | None, attempt: int) -> float:
        if value is not None:
            value = value.strip()
            if re.fullmatch(r"[0-9]+", value):
                return float(value)
            try:
                date = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                date = None  # DETERMINISTIC_FALLBACK: invalid Retry-After uses jittered backoff.
            if date is not None:
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                return max(0.0, (date - self._wall_clock()).total_seconds())
        cap = 2 ** min(attempt, 3)
        return cap * (0.5 + 0.5 * self._jitter())

    def pause_for_retry(self, retry_after: str | None, attempt: int) -> None:
        with self._lock:
            delay = self._retry_delay(retry_after, attempt)
            self._paused_until = max(self._paused_until, self._clock() + delay)

    def _delay_or_take(self, deadline: float | None) -> float:
        with self._lock:
            now = self._clock()
            if deadline is not None and now >= deadline:
                raise RateLimitDeadline("SIIM admission deadline exceeded")
            self._tokens = min(self._burst, self._tokens + (now - self._updated_at) * self._rate)
            self._updated_at = now
            while self._starts and self._starts[0] + 1 <= now:
                self._starts.popleft()
            # A token bucket alone allows more than 10 starts in a rolling second.
            rolling_wait = self._starts[0] + 1 - now if len(self._starts) == self._rolling_cap else 0
            delay = max(self._paused_until - now, rolling_wait, (1 - self._tokens) / self._rate)
            if delay <= 0:
                self._tokens -= 1
                self._starts.append(now)
                return 0
            delay = max(1e-6, delay)
            if not math.isfinite(delay) or (deadline is not None and now + delay >= deadline):
                raise RateLimitDeadline("SIIM cooldown or rate limit exceeds the admission deadline")
            return delay

    def _release(self) -> None:
        with self._lock:
            self._slots.release()
            for event, loop in self._waiters.items():
                loop.call_soon_threadsafe(event.set)

    @contextmanager
    def slot(self, deadline: float | None = None):
        timeout = None if deadline is None else max(0, deadline - self._clock())
        if not self._slots.acquire(timeout=timeout):
            raise RateLimitDeadline("SIIM in-flight limit exceeded the admission deadline")
        try:
            while delay := self._delay_or_take(deadline):
                self._sleep(delay)
            yield None if deadline is None else deadline - self._clock()
        finally:
            self._release()

    async def _acquire_async(self, deadline: float | None) -> None:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        while True:
            with self._lock:
                if self._slots.acquire(blocking=False):
                    return
                event.clear()
                self._waiters[event] = loop
            try:
                if deadline is None:
                    await event.wait()
                else:
                    await asyncio.wait_for(event.wait(), max(0, deadline - self._clock()))
            except TimeoutError:
                raise RateLimitDeadline("SIIM in-flight limit exceeded the admission deadline") from None
            finally:
                with self._lock:
                    del self._waiters[event]

    @asynccontextmanager
    async def async_slot(self, deadline: float | None = None):
        await self._acquire_async(deadline)
        try:
            while delay := self._delay_or_take(deadline):
                await self._async_sleep(delay)
            yield
        finally:
            self._release()


SHARED_LIMITER = RateLimiter()
