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


@pytest.mark.asyncio
async def test_reference_grows_by_incoming_while_capped() -> None:
    """Потолок включён, но входящий поток выше → база растёт до пика входа.

    Регресс бага «потолок сам себя подтверждает»: measured по зарезанному
    выходу застревал на заниженной базе. Теперь record_incoming меряет вход
    за реальное время (своё окно без sleep) и поднимает reference до пика.
    Модель: блоки приходят с интервалами; record_incoming копит вход,
    acquire ждёт слоты когда потолок задан.
    """
    clock = [0.0]

    async def fake_sleep(d: float) -> None:
        clock[0] += d

    rl = RateLimiter(clock=lambda: clock[0], sleep=fake_sleep,
                     window_s=1.0, default_percent=97, warmup_windows=1)

    # Разгон (rate=None): блоки по 1MB каждые 0.2s → вход 5MB/s за окно 1s.
    # record_incoming меряет вход и копит reference до 5MB.
    for _ in range(5):
        clock[0] += 0.2
        rl.record_incoming(1_000_000)
        await rl.acquire(1_000_000)
    assert rl.reference == pytest.approx(5e6)

    # Потолок должен включиться (warmup=1 отработал в acquire). Проверим,
    # что база теперь растёт по ВХОДУ даже когда acquire замедлен.
    # Сеть дала 12MB/сек на вход; acquire ждёт слоты (потолок режет выход).
    for _ in range(6):
        clock[0] += 0.2
        rl.record_incoming(2_400_000)                # вход 12MB/s
        await rl.acquire(1_000_000)                  # выход меньше входа
    # measured входа ≈ 12MB/s → reference поднялся сильно выше разгона 5M.
    # Точное значение зависит от фазы окна record_incoming (не ровно 12M),
    # поэтому проверяем что база выросла до пика входа (>10M), а не застряла.
    assert rl.reference is not None
    assert rl.reference > 10e6                       # была 5M → стала ~12M
    # Потолок пересчитан от новой базы: rate ≈ 97% от reference
    assert rl.rate == pytest.approx(rl.reference * 0.97, rel=0.01)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))

