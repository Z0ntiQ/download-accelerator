"""Тесты ratelimit.py: ограничитель скорости (решение: --rate-limit)."""

from __future__ import annotations

import pytest

from ratelimit import RateLimiter


@pytest.mark.asyncio
async def test_rate_limiter_paces_to_rate() -> None:
    """10 запросов по 100 байт при 1000 Б/с: первый сразу, остальные по 0.1 с."""
    clock = [0.0]

    async def fake_sleep(d: float) -> None:
        clock[0] += d

    rl = RateLimiter(rate=1000.0, clock=lambda: clock[0], sleep=fake_sleep)
    for _ in range(10):
        await rl.acquire(100)
    # первый acquire без задержки, девять последующих по 0.1 с = 0.9 с
    assert abs(clock[0] - 0.9) < 1e-6


@pytest.mark.asyncio
async def test_rate_limiter_first_acquire_is_instant() -> None:
    clock = [5.0]

    async def fake_sleep(d: float) -> None:
        clock[0] += d

    rl = RateLimiter(rate=500.0, clock=lambda: clock[0], sleep=fake_sleep)
    await rl.acquire(1000)
    assert clock[0] == 5.0  # старт с пустого расписания — без ожидания


@pytest.mark.asyncio
async def test_rate_limiter_higher_rate_faster() -> None:
    """Высокий rate — меньше суммарной задержки при том же объёме."""
    async def run(rate: float) -> float:
        clock = [0.0]

        async def fake_sleep(d: float) -> None:
            clock[0] += d

        rl = RateLimiter(rate=rate, clock=lambda: clock[0], sleep=fake_sleep)
        for _ in range(5):
            await rl.acquire(1000)
        return clock[0]

    slow = await run(1000.0)   # 4 × 1.0 = 4.0 с
    fast = await run(4000.0)   # 4 × 0.25 = 1.0 с
    assert slow == pytest.approx(4.0)
    assert fast == pytest.approx(1.0)


def test_rate_limiter_rejects_nonpositive() -> None:
    with pytest.raises(ValueError):
        RateLimiter(rate=0.0)
    with pytest.raises(ValueError):
        RateLimiter(rate=-5.0)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
