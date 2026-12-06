"""Общий ограничитель скорости скачивания: расписание записей по байт/сек."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable


class RateLimiter:
    """Планировщик записей: суммарный поток всех воркеров не выше `rate`.

    Каждый `acquire(n)` получает слот так, что записи байт не идут чаще,
    чем `rate` байт в секунду. Воркеры вызывают его перед записью куска.
    Расписание общее (один `_next`), поэтому лимит суммарный, а не по воркеру.
    """

    def __init__(
        self,
        rate: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate должен быть больше нуля")
        self.rate = rate
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self, n: int) -> None:
        """Дождаться слота под `n` байт; блокировка только на время ожидания."""
        async with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + n / self.rate
            delay = start - now
            if delay > 0:
                await self._sleep(delay)
