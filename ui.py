"""Терминальный прогресс: лазерный бар файла, строка speed, потоки в рамке.

Дисплей — кастомный renderable внутри `Live`:
* бар файла — толстая зелёная лазерная линия со светящейся головой и бликом;
* строка `speed:` — состояние лимита (100% по умолчанию);
* потоки — общий блок в рамке `Panel`, растёт и сжимается с их числом.

Скорости (общая и по потокам) дисплей считает сам по скользящему окну 1 с —
`ProgressUI` только копит байты. В не-TTY rich деградирует сам.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from types import TracebackType
from typing import Self

from rich.console import Console, ConsoleOptions, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.text import Text

_WINDOW_S = 1.0          # окно замера скорости
_SHIMMER_HZ = 0.6        # частота бегущего блика (циклов/с)
_HEAD = 3                # длина светящейся головы лазера
_STATS_RESERVE = 46      # колонки под проценты/размер/скорость/ETA


# ---------- форматтеры ----------

def fmt_bytes(n: float) -> str:
    """SI-объём: 1.8 GB / 390.6 MB / 743 kB (как DownloadColumn у rich)."""
    units = ("B", "kB", "MB", "GB", "TB")
    i = 0
    while n >= 1000 and i < len(units) - 1:
        n /= 1000
        i += 1
    return f"{n:.0f} {units[i]}" if i == 0 else f"{n:.1f} {units[i]}"


def fmt_speed(bps: float) -> str:
    """Скорость: МБ/с при >=1 МБ/с, иначе кБ/с."""
    if bps >= 1e6:
        return f"{bps / 1e6:.1f} MB/s"
    if bps >= 1e3:
        return f"{bps / 1e3:.0f} kB/s"
    return f"{bps:.0f} B/s"


def fmt_eta(seconds: float | None) -> str:
    """Остаток времени: H:MM:SS или M:SS; неизвестно — -:--:--."""
    if not seconds or seconds <= 0 or seconds == float("inf"):
        return "-:--:--"
    s = int(seconds)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---------- лазерный бар ----------

def _laser_text(fraction: float, width: int, phase: float) -> Text:
    """Толстая зелёная лазерная линия прогресса.

    Заполнение — `█`; голова (хвост прогресса) светится ярко-белым, по телу
    бежит блик. Пустая часть — тусклые `░`. `phase` 0..1 двигает блик.
    """
    width = max(1, width)
    frac = max(0.0, min(1.0, fraction))
    filled = round(frac * width)
    shimmer = int((phase % 1.0) * filled) if filled else -1
    text = Text()
    for i in range(width):
        if i >= filled:
            text.append("░", style="grey30")
            continue
        dist = filled - 1 - i  # 0 — у головы
        if dist < _HEAD:
            text.append("█", style="bold bright_white")       # голова
        elif abs(i - shimmer) <= 1:
            text.append("█", style="bold green1")             # блик
        elif dist / max(filled, 1) < 0.4:
            text.append("█", style="green1")                  # ярче у головы
        else:
            text.append("█", style="green")                   # тело
    return text


# ---------- состояние дисплея ----------

class _DisplayState:
    """Общие данные, которые ProgressUI копит, а дисплей читает."""

    def __init__(self, total_size: int) -> None:
        self.total = total_size
        self.downloaded = 0
        self.limit_text = "100%"
        self.worker_bytes: dict[int, int] = {}
        self.worker_order: list[int] = []

    def add_worker(self, worker_id: int) -> None:
        if worker_id not in self.worker_bytes:
            self.worker_bytes[worker_id] = 0
            self.worker_order.append(worker_id)

    def advance(self, worker_id: int, n: int) -> None:
        self.downloaded += n
        self.worker_bytes[worker_id] = self.worker_bytes.get(worker_id, 0) + n

    def stop_worker(self, worker_id: int) -> None:
        self.worker_bytes.pop(worker_id, None)
        if worker_id in self.worker_order:
            self.worker_order.remove(worker_id)


def _windowed_speed(hist: deque[tuple[float, int]], now: float) -> float:
    """Скорость по окну _WINDOW_S: (новые байты) / (время окна)."""
    while hist and now - hist[0][0] > _WINDOW_S:
        hist.popleft()
    if len(hist) < 2:
        return 0.0
    dt = hist[-1][0] - hist[0][0]
    return (hist[-1][1] - hist[0][1]) / dt if dt > 0 else 0.0


# ---------- весь дисплей ----------

class DownloadDisplay:
    """Renderable: бар файла + строка speed + рамка потоков. Скорости и
    анимацию блика считает при каждом кадре."""

    def __init__(self, state: _DisplayState) -> None:
        self._s = state
        self._total_hist: deque[tuple[float, int]] = deque()
        self._worker_hist: dict[int, deque[tuple[float, int]]] = {}

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> Iterable[RenderableType]:
        s = self._s
        now = time.monotonic()

        # замеры скорости (окно 1 с)
        self._total_hist.append((now, s.downloaded))
        total_speed = _windowed_speed(self._total_hist, now)
        worker_speeds: dict[int, float] = {}
        for wid in s.worker_order:
            hist = self._worker_hist.setdefault(wid, deque())
            hist.append((now, s.worker_bytes.get(wid, 0)))
            worker_speeds[wid] = _windowed_speed(hist, now)

        yield self._file_row(console, options, total_speed)
        yield self._speed_row()
        panel = self._worker_panel(worker_speeds)
        if panel is not None:
            yield panel

    def _file_row(self, console: Console, options, total_speed: float) -> Text:
        s = self._s
        width = max(10, (options.max_width or 80) - _STATS_RESERVE)
        frac = s.downloaded / s.total if s.total else 0.0
        bar = _laser_text(frac, width, now_phase())
        pct = f"{frac * 100:3.0f}%"
        size = f"{fmt_bytes(s.downloaded)}/{fmt_bytes(s.total)}"
        speed = fmt_speed(total_speed)
        remaining = (s.total - s.downloaded) / total_speed if total_speed > 0 else None
        eta = fmt_eta(remaining)
        row = Text()
        row.append("файл ", style="bold")
        row.append_text(bar)
        row.append(f"  {pct}  {size}  {speed}  {eta}", style="cyan")
        return row

    def _speed_row(self) -> Text:
        row = Text()
        row.append("speed: ", style="bold")
        row.append(self._s.limit_text, style="bold green1")
        return row

    def _worker_panel(self, worker_speeds: dict[int, float]) -> Panel | None:
        s = self._s
        if not s.worker_order:
            return None
        body = Text()
        for idx, wid in enumerate(s.worker_order):
            if idx:
                body.append("\n")
            body.append(f"поток {wid}", style="bold")
            body.append(
                f"   {fmt_bytes(s.worker_bytes.get(wid, 0))}"
                f"   {fmt_speed(worker_speeds.get(wid, 0.0))}",
                style="white")
        return Panel(body, title="потоки", border_style="green",
                     title_align="left", expand=False, padding=(0, 1))


def now_phase() -> float:
    """Фаза бегущего блика 0..1 (общее время → циклы)."""
    return time.monotonic() * _SHIMMER_HZ


# ---------- публичный контракт ----------

class ProgressUI:
    """Индикатор по контракту downloader.ProgressTarget + контекст-менеджер
    rich `Live`. Копит байты; отрисовку, скорости и анимацию делает дисплей."""

    def __init__(self, total_size: int, console: Console | None = None) -> None:
        self.downloaded = 0
        self._console = console or Console()
        self._state = _DisplayState(total_size)
        self._display = DownloadDisplay(self._state)
        self._live = Live(
            self._display,
            console=self._console,
            refresh_per_second=15,
            transient=False,
        )

    def add_worker(self, worker_id: int) -> None:
        """Показать поток в рамке."""
        self._state.add_worker(worker_id)

    def advance(self, worker_id: int, n: int) -> None:
        """Прибавить `n` байт к общему прогрессу и бару потока."""
        self.downloaded += n
        self._state.advance(worker_id, n)

    def stop_worker(self, worker_id: int) -> None:
        """Убрать поток из рамки; неизвестный id — бездействие."""
        self._state.stop_worker(worker_id)

    def set_limit(self, text: str) -> None:
        """Показать текущий лимит скорости в строке `speed:`."""
        self._state.limit_text = text

    def __enter__(self) -> Self:
        self._live.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._live.stop()
