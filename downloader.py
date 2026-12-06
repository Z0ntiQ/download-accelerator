"""Оркестрация загрузки: preflight, выбор протокола, очередь кусков, рост соединений."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

import httpx

from protocol_probe import best_protocol, probe_protocols_async
from ratelimit import RateLimiter
from state import Chunk, DownloadState, save_state
from worker import USER_AGENT, SegmentWorker, WorkerError

_SAVE_EVERY_S = 1.0
_SAVE_EVERY_BYTES = 1024 * 1024
_MIN_SIZE_FOR_GROWTH = 20 * 1024 * 1024
_PROBE_BYTES = 1024 * 1024


@dataclass
class FileInfo:
    """Итог разведки: размер, эталоны, поддержка Range, имя из заголовка."""

    url: str
    total_size: int
    etag: str | None
    last_modified: str | None
    accept_ranges: bool
    filename_hint: str | None


def _parse_filename_hint(value: str | None) -> str | None:
    """Имя файла из Content-Disposition: filename*= или filename=."""
    if not value:
        return None
    if m := re.search(r"filename\*=(?:[\w-]*'')?([^;]+)", value, re.IGNORECASE):
        return unquote(m.group(1).strip('"'))
    if m := re.search(r'filename="?([^";]+)"?', value, re.IGNORECASE):
        return m.group(1).strip()
    return None


async def preflight(client: httpx.AsyncClient, url: str) -> FileInfo:
    """Разведка: GET с Range bytes=0-0, редиректы, размер, Range-поддержка, имя."""
    resp = await client.get(
        url,
        headers={"Range": "bytes=0-0", "User-Agent": USER_AGENT},
        follow_redirects=True,
    )
    resp.raise_for_status()
    etag = resp.headers.get("etag")
    last_modified = resp.headers.get("last-modified")
    hint = _parse_filename_hint(resp.headers.get("content-disposition"))
    if resp.status_code == 206:
        total = int(resp.headers["content-range"].rsplit("/", 1)[1])
        accept_ranges = True
    else:
        raw = resp.headers.get("content-length")
        total = int(raw) if raw and raw.isdigit() else 0
        accept_ranges = resp.headers.get("accept-ranges", "").lower() == "bytes"
    return FileInfo(
        url=str(resp.url), total_size=total, etag=etag,
        last_modified=last_modified, accept_ranges=accept_ranges, filename_hint=hint,
    )


def should_add_worker(prev_speed: float, cur_speed: float, threshold: float = 0.10) -> bool:
    """Добавлять ли соединение: прирост скорости не меньше `threshold` от прошлой.

    Сравнение по относительной разнице с эпсилон — на границе (ровно `threshold`)
    плавающая точка не должна отбрасывать честный прирост.
    """
    if prev_speed <= 0:
        return False
    return (cur_speed - prev_speed) / prev_speed >= threshold - 1e-12


@dataclass
class GrowthController:
    """Политика роста соединений: старт с `start_workers`, +1 за окно с приростом
    >= `threshold`, потолок `max_workers`, стоп навсегда при окне без прироста.
    Файл меньше `min_file_size` — сразу потолок (рост не окупается).
    """

    start_workers: int = 2
    max_workers: int = 8
    min_file_size: int = _MIN_SIZE_FOR_GROWTH
    window_s: float = 3.0
    min_window_bytes: int = 2 * 1024 * 1024
    threshold: float = 0.10
    workers: int = field(default=0, init=False)
    _prev_speed: float | None = field(default=None, init=False)
    _stopped: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        """Счётчик соединений стартует с `start_workers`, даже до initial_workers."""
        if self.workers == 0:
            self.workers = self.start_workers

    def initial_workers(self, total_size: int) -> int:
        """Сколько соединений на старте: малый файл — сразу потолок."""
        self.workers = self.max_workers if total_size < self.min_file_size \
            else self.start_workers
        return self.workers

    def observe(self, bytes_in_window: float, elapsed: float) -> int | None:
        """Одно окно измерения. Возвращает число новых соединений или None (рост стоп)."""
        if self._stopped:
            return None
        if bytes_in_window < self.min_window_bytes or elapsed <= 0:
            return 0  # окно ненадёжное: не решает, базовую линию не портит
        speed = bytes_in_window / elapsed
        if self._prev_speed is None:
            self._prev_speed = speed
            return 0
        if not should_add_worker(self._prev_speed, speed, self.threshold):
            self._stopped = True
            return None
        if self.workers >= self.max_workers:
            self._stopped = True
            return None
        self._prev_speed = speed
        self.workers += 1
        return 1


def candidate_protocols(url: str) -> list[str]:
    """Кандидаты протоколов: HTTPS — h2 и http/1.1; HTTP — только http/1.1."""
    if urlsplit(url).scheme == "https":
        return ["h2", "http/1.1"]
    return ["http/1.1"]


class ProgressTarget(Protocol):
    """Минимальный контракт индикатора прогресса (реализует ui.ProgressUI и заглушки)."""

    def add_worker(self, worker_id: int) -> None: ...

    def advance(self, worker_id: int, n: int) -> None: ...

    def stop_worker(self, worker_id: int) -> None: ...


async def select_protocol(
    url: str,
    total_size: int,
    file_path: Path,
    state: DownloadState,
    candidates: tuple[str, ...] | list[str] | None = None,
    duration: float = 2.0,
) -> str:
    """Выбрать самый быстрый протокол; байты пробы пишутся в файл и помечают куски.

    Малый файл (< 20 МБ) или один кандидат — берём первого без замера:
    проба стоила бы больше, чем весь файл.
    """
    cands = list(candidates) if candidates else candidate_protocols(url)
    if total_size < _MIN_SIZE_FOR_GROWTH or len(cands) < 2:
        state.protocol = cands[0]
        return cands[0]

    prefix = 0  # валидный префикс файла: максимум из записанного любой пробой
    with open(file_path, "ab"):  # noqa: ASYNC230 — создать файл под байты пробы
        pass
    with open(file_path, "r+b") as fh:  # noqa: ASYNC230 — проба до старта воркеров
        results = []
        for cand in cands:
            pos = {"n": 0}

            def sink(block: bytes, _fh=fh, _pos=pos) -> None:
                _fh.seek(_pos["n"])
                _fh.write(block)
                _pos["n"] += len(block)
                nonlocal prefix
                if _pos["n"] > prefix:
                    prefix = _pos["n"]
                    _mark_prefix(state.chunks, prefix)

            # каждая проба пишет с нуля; счётик позиции — свой на кандидата
            results.extend(await probe_protocols_async(
                url, (cand,), duration=duration, sink=sink))
    best = best_protocol(results) or cands[0]
    state.protocol = best
    return best


def _mark_prefix(chunks: list[Chunk], written: int) -> None:
    """Отметить скачанными байты [0, written) — результат байтов пробы."""
    for chunk in chunks:
        covered = min(written, chunk.end + 1) - chunk.start
        chunk.done = max(chunk.done, max(0, covered))


async def run_download(
    state: DownloadState,
    file_path: Path,
    meta_path: Path,
    growth: GrowthController,
    stop: asyncio.Event,
    ui: ProgressTarget,
    max_retries: int = 5,
    full_body: bool = False,
    limiter: RateLimiter | None = None,
) -> None:
    """Качать очередь кусков с динамическим ростом соединений и периодическим
    сохранением состояния. `ui` — объект с add_worker/advance/stop_worker.
    """
    with open(file_path, "ab"):  # noqa: ASYNC230 — создать файл, существующее не трогать
        pass
    with open(file_path, "r+b") as fh:  # noqa: ASYNC230 — одна операция truncate
        fh.truncate(state.total_size)

    queue: asyncio.Queue[Chunk] = asyncio.Queue()
    for chunk in state.chunks:
        if chunk.remaining > 0:
            queue.put_nowait(chunk)

    # End-Game: активные куски и их хвосты. Свободный воркер подхватывает
    # хвост активного куска с позиции current_offset — добор без простоя.
    active_chunks: list[Chunk] = []
    tails: dict[int, int] = {}  # id(chunk) -> текущий offset хвоста
    tail_lock = asyncio.Lock()

    http2 = state.protocol == "h2"

    def client_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(http2=http2, timeout=30.0)

    counter = {"bytes": 0, "since_save": 0}
    error: list[WorkerError] = []
    active = 0
    all_done = asyncio.Event()
    tasks: set[asyncio.Task[None]] = set()

    def spawn_worker(worker_id: int) -> None:
        nonlocal active
        active += 1
        ui.add_worker(worker_id)

        async def loop() -> None:
            nonlocal active
            try:
                while not stop.is_set():
                    # сначала обычная очередь кусков
                    try:
                        chunk = queue.get_nowait()
                        if chunk not in active_chunks:
                            active_chunks.append(chunk)
                    except asyncio.QueueEmpty:
                        # End-Game: подхватить хвост активного куска
                        chunk = await _take_tail()
                        if chunk is None:
                            return
                    worker = SegmentWorker(
                        chunk=chunk, url=state.url, file_path=file_path,
                        client_factory=client_factory, stop=stop,
                        on_progress=_make_progress(worker_id, chunk),
                        max_retries=max_retries, full_body=full_body,
                        limiter=limiter, tail_offset=_tail_offset(chunk),
                    )
                    try:
                        await worker.run()
                    except WorkerError as exc:
                        error.append(exc)
                        stop.set()
                        return
                    finally:
                        with contextlib.suppress(ValueError):
                            active_chunks.remove(chunk)
            finally:
                ui.stop_worker(worker_id)
                active -= 1
                if active == 0:
                    all_done.set()

        tasks.add(asyncio.create_task(loop()))

    def _tail_offset(chunk: Chunk) -> int:
        """Текущий offset хвоста куска (для End-Game добора)."""
        return tails.get(id(chunk), chunk.start + chunk.done)

    async def _take_tail() -> Chunk | None:
        """End-Game: выбрать активный кусок с самым большим offset хвоста.

        Чанк помечается занятым (offset хвоста = end+1) в момент выдачи —
        иначе два воркера схватят один и тот же недобитый чанк и перелиют
        его байты в прогресс. Пропуск куска с исчерпанным хвостом или
        remaining <= 0.
        """
        async with tail_lock:
            best: Chunk | None = None
            best_off = -1
            for ch in active_chunks:
                off = tails.get(id(ch), ch.start + ch.done)
                # хвост исчерпан или кусок полон — не для добора
                if off >= ch.end + 1 or ch.remaining <= 0:
                    continue
                if off > best_off:
                    best, best_off = ch, off
            if best is not None:
                # пометить хвост занятым: следующий воркер его пропустит
                tails[id(best)] = best.end + 1
            return best

    def _make_progress(worker_id: int, chunk: Chunk) -> Callable[[int], None]:
        """Прогресс воркера = прирост позиции куска, а не сырые байты.

        End-Game и retry перечитывают те же байты хвоста; сырой счётчик
        завышал бы total_bytes выше размера файла. Считаем дельту done —
        она растёт только на реально новые байты куска.
        """
        last_done = chunk.done

        def on_progress(_n: int) -> None:
            nonlocal last_done
            delta = chunk.done - last_done
            if delta <= 0:
                return
            last_done = chunk.done
            counter["bytes"] += delta
            counter["since_save"] += delta
            ui.advance(worker_id, delta)

        return on_progress

    next_id = growth.initial_workers(state.total_size)
    for worker_id in range(next_id):
        spawn_worker(worker_id)

    async def growth_ticker() -> None:
        """Каждое окно — решение GrowthController; прирост → новый воркер."""
        nonlocal next_id
        last_bytes = 0
        while not stop.is_set():
            await asyncio.sleep(growth.window_s)
            window_bytes = counter["bytes"] - last_bytes
            last_bytes = counter["bytes"]
            add = growth.observe(window_bytes, growth.window_s)
            if add is None:
                return
            for _ in range(add):
                spawn_worker(next_id)
                next_id += 1

    async def state_saver() -> None:
        """Сбывать состояние раз в секунду при наличии новых байтов."""
        while not stop.is_set():
            await asyncio.sleep(_SAVE_EVERY_S)
            if counter["since_save"] > 0:
                counter["since_save"] = 0
                save_state(meta_path, state)

    growth_task = asyncio.create_task(growth_ticker())
    saver_task = asyncio.create_task(state_saver())
    await all_done.wait()
    for task in (growth_task, saver_task, *tasks):
        task.cancel()
    await asyncio.gather(growth_task, saver_task, *tasks, return_exceptions=True)

    state.worker_count = next_id
    save_state(meta_path, state)
    if error:
        raise error[0]
