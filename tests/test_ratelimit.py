"""Тесты ratelimit.py: ограничитель скорости (решение: --rate-limit)."""

from __future__ import annotations

import pytest

from ratelimit import RateLimiter, format_rate, parse_limit_command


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


def test_parse_percent() -> None:
    assert parse_limit_command("50%") == ("percent", 50.0)
    assert parse_limit_command("100%") == ("percent", 100.0)
    assert parse_limit_command("off") == ("percent", 100.0)
    assert parse_limit_command("0") == ("percent", 100.0)
    assert parse_limit_command(" 25% ") == ("percent", 25.0)


def test_parse_rate() -> None:
    assert parse_limit_command("5") == ("rate", 5e6)       # число = МБ/с
    assert parse_limit_command("5MB") == ("rate", 5e6)
    assert parse_limit_command("500KB") == ("rate", 5e5)
    assert parse_limit_command("5mb/s") == ("rate", 5e6)
    assert parse_limit_command("1.5") == ("rate", 1.5e6)


def test_parse_garbage() -> None:
    assert parse_limit_command("") is None
    assert parse_limit_command("abc") is None
    assert parse_limit_command("50%%") is None


def test_describe() -> None:
    assert RateLimiter().describe() == "100%"
    assert RateLimiter(rate=5e6, reference=10e6).describe() == "50% · 5.0 MB/s"
    assert format_rate(5e6) == "5.0 MB/s"
    assert format_rate(5e5) == "500 KB/s"


@pytest.mark.asyncio
async def test_set_percent_uses_reference() -> None:
    rl = RateLimiter(reference=10e6)          # 100% = 10 MB/s
    rl.set_percent(50)
    assert rl.rate == pytest.approx(5e6)
    assert rl.percent == 50


@pytest.mark.asyncio
async def test_set_percent_100_removes_limit() -> None:
    rl = RateLimiter(rate=5e6, reference=10e6)
    rl.set_percent(100)
    assert rl.rate is None
    assert rl.percent == 100


@pytest.mark.asyncio
async def test_set_percent_without_reference_stays_uncapped() -> None:
    rl = RateLimiter()                        # нет базы — 50% не от чего
    rl.set_percent(50)
    assert rl.rate is None
    assert rl.percent == 100


@pytest.mark.asyncio
async def test_reference_estimated_while_uncapped() -> None:
    clock = [0.0]

    async def fake_sleep(d: float) -> None:
        clock[0] += d

    rl = RateLimiter(clock=lambda: clock[0], sleep=fake_sleep, window_s=1.0)
    assert rl.rate is None                    # старт без лимита = 100%
    await rl.acquire(5_000_000)               # 5 MB на t=0
    clock[0] = 1.0                            # прошло окно 1 с
    await rl.acquire(5_000_000)               # 10 MB / 1 с = 10 MB/s → база
    assert rl.reference == pytest.approx(10e6)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))

