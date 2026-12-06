"""Ограничитель скорости: база 100%, живые команды, расписание записей.

Модель: `rate` — текущий лимит байт/сек (None = без лимита = 100%).
`reference` — полной скорости (100%) база; оценивается по факту, пока лимит
снят. Команда «50%» ставит rate = reference × 0.5; «100%»/«off» — снимает лимит.
Воркеры вызывают `acquire(n)` перед записью куска — расписание общее, лимит
суммарный.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable

_UNIT_MULT = {"b": 1.0, "kb": 1e3, "kib": 1024.0, "mb": 1e6, "mib": 1048576.0}
_CMD_RE = re.compile(r"^([0-9]*\.?[0-9]+)\s*(mb|mib|kb|kib|b)?/?s?$")


def parse_limit_command(line: str) -> tuple[str, float] | None:
    """Разобрать строку команды лимита.

    «50%» → ("percent", 50); «100%»/«off»/«0» → ("percent", 100) (без лимита);
    «5», «5MB», «500KB» → ("rate", байт/сек), число без суффикса = МБ/с.
    Пустая строка или нераспознанная — None.
    """
    s = line.strip().lower()
    if not s:
        return None
    if s in ("off", "0", "0%", "100%"):
        return ("percent", 100.0)
    if s.endswith("%"):
        try:
            return ("percent", float(s[:-1]))
        except ValueError:
            return None
    m = _CMD_RE.match(s)
    if m:
        val = float(m.group(1))
        mult = _UNIT_MULT[m.group(2) or "mb"]
        return ("rate", val * mult)
    return None


def format_rate(bps: float) -> str:
    """Человекочитаемая скорость: МБ/с при >=1 МБ/с, иначе КБ/с."""
    if bps >= 1e6:
        return f"{bps / 1e6:.1f} MB/s"
    return f"{bps / 1e3:.0f} KB/s"


class RateLimiter:
    """Планировщик записей: суммарный поток всех воркеров не выше `rate`.

    `rate` None — без лимита (100%). `reference` — база 100%; если не задана,
    оценивается по фактической скорости, пока лимит снят. `acquire(n)` ждёт слот
    под n байт; заодно копит окно скорости и обновляет базу при снятом лимите.
    """

    def __init__(
        self,
        rate: float | None = None,
        reference: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        window_s: float = 1.0,
        default_percent: float | None = None,
        warmup_windows: int = 3,
    ) -> None:
        if rate is not None and rate <= 0:
            raise ValueError("rate должен быть больше нуля или None")
        self.rate = rate
        self.reference = reference
        # процентный лимит по умолчанию: применяется, как только замерена
        # база 100% (иначе базы нет и лимит не от чего считать)
        self.default_percent = default_percent
        # текущий процентный потолок (None — абсолютный лимит или снят).
        # Нужен, чтобы потолок ПЕРЕСЧИТЫВАЛСЯ от новой пиковой базы, а не
        # застревал на старой заниженной.
        self._percent: float | None = None
        # разгон: сколько окон копить пик БЕЗ потолка, прежде чем включить
        # дефолтный лимит. Первое окно — разгон докачки, оно занижает базу.
        self._warmup = warmup_windows
        self._clock = clock
        self._sleep = sleep
        self._window_s = window_s
        self._next = 0.0
        self._lock = asyncio.Lock()
        self._win_bytes = 0
        # Замер базы 100% по входящему потоку за РЕАЛЬНОЕ время (без
        # ожиданий потолка). Отдельное окно: _in_start не сдвигается на
        # sleep(delay), поэтому measured = вход/реальное_время, а не
        # вход/(время+ожидания). Иначе потолок сам себя подтверждает.
        self._in_bytes = 0
        self._in_start = clock()
        self._win_start = clock()

    def record_incoming(self, n: int) -> None:
        """Учёт байт, пришедших от сети; обновляет базу 100% по входу.

        Вызывается воркером с тем же `n`, что и `acquire`, но ДО ожидания
        слота. Копит входящий поток и раз в окно пересчитывает `reference`
        по пиковому входу — потолок на этот замер не влияет (своё окно,
        свой старт без sleep). Так 97% считается от настоящего пика канала.
        """
        self._in_bytes += n
        now = self._clock()
        win = now - self._in_start
        if win >= self._window_s:
            measured = self._in_bytes / win
            self._in_bytes = 0
            self._in_start = now
            # база растёт до пика входа; потолок пересчитается в acquire
            self.reference = max(self.reference or 0.0, measured)

    async def acquire(self, n: int) -> None:
        """Дождаться слота под `n` байт; блокировка только на время ожидания."""
        async with self._lock:
            now = self._clock()
            self._win_bytes += n
            win = now - self._win_start
            if win >= self._window_s:
                measured = self._win_bytes / win
                self._win_bytes = 0
                self._win_start = now
                if self.rate is None:
                    # разгон: копить пик БЕЗ потолка. Первое окно — разгон
                    # докачки, занижает базу; потолок включим после разгона,
                    # чтобы 97% считалось от настоящего пика.
                    self.reference = max(self.reference or 0.0, measured)
                    self._warmup -= 1
                    if (self._warmup <= 0
                            and self.default_percent is not None
                            and self.default_percent < 100):
                        self._percent = self.default_percent
                        self.rate = (
                            self.reference * self.default_percent / 100.0)
                else:
                    # лимит снят — база снова может расти до пика
                    self.reference = max(self.reference or 0.0, measured)
                    # потолок пересчитывается от новой пиковой базы, а не
                    # застревает на старой заниженной
                    if (self._percent is not None and self._percent < 100
                            and self.reference):
                        self.rate = self.reference * self._percent / 100.0
            if self.rate is not None:
                start = max(now, self._next)
                self._next = start + n / self.rate
                delay = start - now
                if delay > 0:
                    await self._sleep(delay)

    def set_percent(self, percent: float) -> None:
        """Ставит лимит в процентах от базы 100%; >=100 — снимает лимит."""
        if percent >= 100 or self.reference is None:
            self.rate = None
            self._percent = None
        else:
            self._percent = percent
            self.rate = self.reference * percent / 100.0
        self._next = 0.0  # новый лимит действует немедленно

    def set_rate(self, bps: float) -> None:
        """Ставит абсолютный лимит, байт/сек."""
        if bps <= 0:
            raise ValueError("bps должен быть больше нуля")
        self.rate = bps
        self._percent = None  # абсолютный лимит — не пересчитывается базой
        self._next = 0.0

    @property
    def percent(self) -> float:
        """Текущий лимит в процентах от базы 100% (100 при снятом лимите)."""
        if self.rate is None or not self.reference:
            return 100.0
        return round(self.rate / self.reference * 100)

    def describe(self) -> str:
        """Короткая строка для дисплея: «100%» или «50% · 4.8 MB/s»."""
        if self.rate is None:
            return "100%"
        return f"{self.percent}% · {format_rate(self.rate)}"
