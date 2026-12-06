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
_WORKER_LINE_W = 32      # длина тонкой линии потока

# Уникальный цвет каждого потока: (тело линии, яркая голова/блик).
# Только валидные имена rich; перебор по индексу потока.
# Оттенки разведены по контрасту — соседние потоки не сливаются.
_WORKER_COLORS = [
    ("red", "bright_red"),          # 0 красный
    ("yellow", "bright_yellow"),    # 1 жёлтый
    ("cyan", "bright_cyan"),        # 2 голубой
    ("magenta", "bright_magenta"),  # 3 пурпурный
    ("green", "bright_green"),      # 4 зелёный
    ("blue", "bright_blue"),        # 5 синий
    ("color(208)", "color(220)"),   # 6 оранжевый
    ("color(171)", "color(200)"),   # 7 фиолетовый
    ("white", "bright_white"),      # 8 белый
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

def _segmented_bar(
    fills: Sequence[float], width: int, phase: float,
    done_frac: float = 0.0,
) -> Text:
    """Рамка: левая готовая зона + сегменты потоков справа.

    Готовая часть (докачка + скачанное) = левая сплошная зелёная зона,
    ширина пропорциональна `done_frac`. Остаток делится на сегменты — по
    одному на каждый поток, крашен в цвет потока. Сегмент i заполняется
    байтами потока i. Два соседних полных сегмента сливаются в общий
    зелёный — растёт глобальная линия загрузки. Заполняющийся сегмент —
    анимированный лазер цвета потока. Пустой — тусклый.
    """
    n = len(fills)
    if width < 4:
        return _laser_text(0.0, width, phase)
    # сегментам даём минимум 2 символа; готовая зона режется, чтобы все
    # потоки влезли (иначе при большой готовой части сегменты пропадают)
    sep_w = 1
    seg_w = 2
    # разделителей n: один после готовой зоны + n-1 между сегментами
    segs_total = seg_w * n + sep_w * n
    done_w = int(round(done_frac * width))
    done_w = max(0, min(done_w, width - segs_total))
    text = Text()
    if done_w > 0:
        text.append("█" * done_w, style="bold green1")
    rest_w = width - done_w
    if n == 0 or rest_w < seg_w:
        return text
    # если места хватает — сегменты шире пропорции
    if rest_w >= segs_total:
        seg_w = (rest_w - sep_w * n) // n
    for i, fill in enumerate(fills):
        col_body, col_bright = _WORKER_COLORS[i % len(_WORKER_COLORS)]
        # разделитель перед КАЖДЫМ сегментом. Перед первым он серый —
        # отделяет цветной поток от зелёной готовой зоны (иначе сливаются).
        # Между сегментами зеленеет, когда оба соседних полны.
        merged_div = i > 0 and fills[i - 1] >= 1.0 and fill >= 1.0
        text.append("█" if merged_div else "│",
                    style="bold green1" if merged_div else "grey35")
        left_full = i > 0 and fills[i - 1] >= 1.0
        right_full = i < n - 1 and fills[i + 1] >= 1.0
        if fill >= 1.0:
            merged = left_full or right_full
            text.append("█" * seg_w,
                        style="bold green1" if merged else f"bold {col_body}")
        elif fill <= 0.0:
            text.append("░" * seg_w, style="grey30")         # тусклый пустой
        else:
            text.append_text(_laser_text(                    # анимация загрузки
                fill, seg_w, phase + i * 0.13,
                body=col_body, bright=col_bright,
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
        # начальная докачка — готовая часть ДО текущего запуска. Нужна,
        # чтобы сегментный бар не завышал готовую часть новыми байтами.
        self.resume_bytes = downloaded
        self.chunks: Sequence[Any] = chunks if chunks is not None else []
        self.limit_text = "100%"
        # лимитер для живого текста speed: — статичный limit_text
        self.limiter: Any = None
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
        """Пропорции: длина лоадера = 100% файла.

        Готовая часть (докачка + скачанное) = левая сплошная зелёная зона,
        ширина пропорциональна downloaded/total. Остаток делится на сегменты
        — по одному на каждый поток; сегмент i заполняется байтами потока i.
        Два соседних полных сегмента сливаются в зелёную реку.
        """
        s = self._s
        width = max(8, (options.max_width or 80) - 2)
        n_seg = max(1, len(s.worker_order))
        # готовая зона — от текущего downloaded (докачка + скачанное)
        downloaded = min(s.downloaded, s.total)
        done_frac = downloaded / s.total if s.total else 0.0
        # остаток делится на потоки; каждый заполняет свой сегмент
        remaining = s.total - downloaded
        seg_cap = remaining / n_seg if (remaining > 0 and n_seg) else 0.0
        if seg_cap <= 0:
            fills = [1.0] * n_seg
        else:
            seg_bytes = [s.worker_bytes.get(wid, 0) for wid in s.worker_order]
            fills = []
            for i in range(n_seg):
                if i >= len(seg_bytes):    # потоков нет — пустой сегмент
                    fills.append(0.0)
                    continue
                fills.append(min(1.0, seg_bytes[i] / seg_cap))
        return _segmented_bar(fills, width, now_phase(), done_frac)

    def _speed_row(self) -> Text:
        row = Text()
        row.append("speed: ", style="bold")
        # живой текст лимита: если лимитер задан — его describe() (покажет
        # 97%, как только база замерена), иначе статичный limit_text
        limiter = self._s.limiter
        text = limiter.describe() if limiter is not None else self._s.limit_text
        row.append(text, style="bold green1")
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
            body.append(f"P {wid} ", style=f"bold {col_bright}")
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
        return Panel(body, title="P", border_style="grey37",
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

    def set_limiter(self, limiter: Any) -> None:
        """Живой лимитер: строка `speed:` рендерит его describe() каждый кадр."""
        self._state.limiter = limiter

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
