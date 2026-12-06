"""Терминальный прогресс: сегментный бар файла, строка speed, потоки в рамке.

Дисплей — кастомный renderable внутри `Live`:
* статистика файла — строка НАД баром (проценты, объём, скорость, ETA),
  чтобы всё помещалось в окно;
* бар файла — сегментный, как в классических менеджерах загрузки: каждый
  сегмент = мини-лазер своей доли байт, заполняется по мере закачки;
* строка `speed:` — состояние лимита (100% по умолчанию);
* потоки — общий блок в рамке `Panel` с красными полосами-переливами.

Скорости (общая и по потокам) дисплей считает сам по скользящему окну 1 с —
`ProgressUI` только копит байты. В не-TTY rich деградирует сам.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable, Sequence
from types import TracebackType
from typing import Any, Self

from rich.console import Console, ConsoleOptions, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.text import Text

_WINDOW_S = 1.0          # окно замера скорости
_SHIMMER_HZ = 0.25       # частота бегущего блика (циклов/с) — медленный ход
_HEAD = 3                # длина светящейся головы лазера
_SEG_MIN_W = 4           # минимальная ширина сегмента (бар + разделитель)
_WORKER_LINE_W = 32      # длина тонкой линии потока

# Уникальный цвет каждого потока: (тело линии, яркая голова/блик).
# Только валидные имена rich; перебор по индексу потока.
_WORKER_COLORS = [
    ("red", "bright_red"),
    ("orange1", "color(214)"),
    ("yellow", "bright_yellow"),
    ("green", "bright_green"),
    ("cyan", "bright_cyan"),
    ("blue", "bright_blue"),
    ("magenta", "bright_magenta"),
    ("purple", "color(171)"),
    ("color(208)", "color(220)"),
]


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


# ---------- лазерный мини-бар ----------

def _laser_text(
    fraction: float,
    width: int,
    phase: float,
    body: str = "green",
    bright: str = "green1",
    head: str = "bold bright_white",
    shimmer: str = "bold green1",
    empty: str = "grey30",
    empty_ch: str = "░",
    fill_ch: str = "█",
) -> Text:
    """Лазерная линия прогресса.

    Заполнение — `fill_ch` (по умолчанию толстый `█`; для тонких линий — `━`),
    голова светится, по телу бежит блик. Пустая часть — `empty_ch` тусклым.
    `phase` 0..1 двигает блик.
    """
    width = max(1, width)
    frac = max(0.0, min(1.0, fraction))
    filled = round(frac * width)
    shim = int((phase % 1.0) * filled) if filled else -1
    text = Text()
    for i in range(width):
        if i >= filled:
            text.append(empty_ch, style=empty)
            continue
        dist = filled - 1 - i  # 0 — у головы
        if dist < _HEAD:
            text.append(fill_ch, style=head)                   # голова
        elif abs(i - shim) <= 1:
            text.append(fill_ch, style=shimmer)                # блик
        elif dist / max(filled, 1) < 0.4:
            text.append(fill_ch, style=bright)                 # ярче у головы
        else:
            text.append(fill_ch, style=body)                   # тело
    return text


# ---------- сегментный бар ----------

def _segment_fills(chunks: Sequence[Any], n_seg: int) -> list[float]:
    """Заполнение долей: куски делятся на `n_seg` групп, доля = sum(done)/sum(size).

    Куски contiguous, поэтому группы — тоже contiguous диапазоны байт файла.
    """
    if not chunks or n_seg <= 0:
        return []
    total = len(chunks)
    fills: list[float] = []
    for i in range(n_seg):
        lo = i * total // n_seg
        hi = (i + 1) * total // n_seg
        group = chunks[lo:hi]
        size = sum(c.end - c.start + 1 for c in group)
        done = sum(min(c.done, c.end - c.start + 1) for c in group)
        fills.append(done / size if size else 0.0)
    return fills


def _segmented_bar(fills: Sequence[float], width: int, phase: float) -> Text:
    """Сегментный бар: мини-лазеры долей, соединённые тусклыми `│`.

    Число сегментов уже выбрано вызывающей стороной; здесь только разметка.
    """
    n = len(fills)
    if n == 0 or width < 4:
        return _laser_text(0.0, width, phase)
    sep_w = 1
    seg_w = (width - sep_w * (n - 1)) // n
    if seg_w < 2:  # не влезает — режем число сегментов
        seg_w = 2
        n = max(1, (width + sep_w) // (seg_w + sep_w))
        fills = fills[:n]
    text = Text()
    for i, fill in enumerate(fills):
        if i:
            text.append("│", style="grey35")
        # каскадный блик: у соседних сегментов сдвинутая фаза
        text.append_text(_laser_text(
            fill, seg_w, phase + i * 0.13,
            head="bold bright_white", shimmer="bold white"))
    return text


# ---------- состояние дисплея ----------

class _DisplayState:
    """Общие данные, которые ProgressUI копит, а дисплей читает."""

    def __init__(
        self, total_size: int, downloaded: int = 0,
        chunks: Sequence[Any] | None = None,
    ) -> None:
        self.total = total_size
        self.downloaded = downloaded
        self.chunks: Sequence[Any] = chunks if chunks is not None else []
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
    """Renderable: статистика + сегментный бар + speed + рамка потоков.

    Скорости и анимацию блика считает при каждом кадре."""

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

        yield self._stats_row(total_speed)
        yield self._bar_row(options)
        yield self._speed_row()
        panel = self._worker_panel(worker_speeds, total_speed)
        if panel is not None:
            yield panel

    def _stats_row(self, total_speed: float) -> Text:
        """Статистика файла НАД баром: проценты, объём, скорость, ETA."""
        s = self._s
        frac = s.downloaded / s.total if s.total else 0.0
        remaining = (
            (s.total - s.downloaded) / total_speed if total_speed > 0 else None)
        row = Text()
        row.append("файл  ", style="bold")
        row.append(f"{frac * 100:5.1f}%  ", style="bold green1")
        row.append(
            f"{fmt_bytes(s.downloaded)}/{fmt_bytes(s.total)}  ", style="cyan")
        row.append(f"{fmt_speed(total_speed)}  ", style="yellow")
        row.append(fmt_eta(remaining), style="magenta")
        return row

    def _bar_row(self, options: ConsoleOptions) -> Text:
        """Сегментный бар на всю ширину окна."""
        s = self._s
        width = max(8, (options.max_width or 80) - 2)
        n_seg = max(1, min(len(s.chunks) or 1, width // _SEG_MIN_W))
        fills = _segment_fills(s.chunks, n_seg) if s.chunks else [
            s.downloaded / s.total if s.total else 0.0]
        return _segmented_bar(fills, width, now_phase())

    def _speed_row(self) -> Text:
        row = Text()
        row.append("speed: ", style="bold")
        row.append(self._s.limit_text, style="bold green1")
        return row

    def _worker_panel(
        self, worker_speeds: dict[int, float], total_speed: float
    ) -> Panel | None:
        """Потоки в рамке: красная полоса-перелив = доля потока от общей
        скорости; короче файла. Растёт и сжимается с числом потоков."""
        s = self._s
        if not s.worker_order:
            return None
        peak = max(worker_speeds.values(), default=0.0)
        body = Text()
        for idx, wid in enumerate(s.worker_order):
            if idx:
                body.append("\n")
            speed = worker_speeds.get(wid, 0.0)
            share = speed / peak if peak > 0 else 0.0
            col_body, col_bright = _WORKER_COLORS[idx % len(_WORKER_COLORS)]
            body.append(f"поток {wid} ", style=f"bold {col_bright}")
            # тонкая линия: свой цвет потока, заполнение `━`, пустое `─`
            body.append_text(_laser_text(
                share, _WORKER_LINE_W, now_phase() + idx * 0.2,
                body=col_body, bright=col_bright, head="bold bright_white",
                shimmer="bold white", empty="grey30",
                empty_ch="─", fill_ch="━"))
            body.append(
                f"  {fmt_bytes(s.worker_bytes.get(wid, 0))}"
                f"  {fmt_speed(speed)}",
                style="white")
        return Panel(body, title="потоки", border_style="grey37",
                     title_align="left", expand=False, padding=(0, 1))


def now_phase() -> float:
    """Фаза бегущего блика 0..1 (общее время → циклы)."""
    return time.monotonic() * _SHIMMER_HZ


# ---------- публичный контракт ----------

class ProgressUI:
    """Индикатор по контракту downloader.ProgressTarget + контекст-менеджер
    rich `Live`. Копит байты; отрисовку, скорости и анимацию делает дисплей.

    `chunks` — список кусков `state.chunks` (с живым `done`): по ним сегментный
    бар показывает заполнение долей файла."""

    def __init__(
        self,
        total_size: int,
        initial_downloaded: int = 0,
        chunks: Sequence[Any] | None = None,
        console: Console | None = None,
    ) -> None:
        self.downloaded = initial_downloaded
        self._console = console or Console()
        self._state = _DisplayState(total_size, initial_downloaded, chunks)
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
