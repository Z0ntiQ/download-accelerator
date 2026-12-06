"""Логика одного куска: Range-запрос, ретраи с backoff, запись по смещению."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ratelimit import RateLimiter
from state import Chunk

USER_AGENT = "download-accelerator/0.1"
_READ_BLOCK = 64 * 1024


class WorkerError(Exception):
    """Кусок не скачан: исчерпаны попытки или сервер не принимает Range."""


class _Retryable(Exception):
    """Временная причина: сетевая ошибка, 5xx, 429, короткое тело."""


def backoff_delay(attempt: int) -> float:
    """Задержка перед попыткой `attempt` (0-база): 1, 2, 4, 8, 16 секунд."""
    return float(2**attempt)


@dataclass
class SegmentWorker:
    """Скачивает один `chunk` с позиции `chunk.done` и пишет его по смещению.

    Каждый воркер держит собственный файловый дескриптор — блокировки не нужны.
    После `max_retries` неудач бросает `WorkerError`; уже записанные байты
    остаются в `chunk.done` для докачки.
    """

    chunk: Chunk
    url: str
    file_path: Path
    client_factory: Callable[[], httpx.AsyncClient]
    stop: asyncio.Event
    on_progress: Callable[[int], None]
    max_retries: int = 5
    # single-chunk fallback: сервер без Range отдаёт 200 и всё тело — это успех
    full_body: bool = False
    # общий ограничитель скорости; None — без лимита
    limiter: RateLimiter | None = None
    sleep: Callable[[float], Awaitable[Any]] = field(default=asyncio.sleep)
    # End-Game: добор хвоста куска с этой позиции (иначе — с chunk.done).
    # Позволяет свободному воркеру продолжить хвост активного куска.
    tail_offset: int | None = None

    async def run(self) -> None:
        """Качать кусок до успеха или исчерпания попыток."""
        attempt = 0
        while True:
            if self.stop.is_set():
                raise WorkerError("остановлено по stop-событию")
            try:
                await self._attempt()
                return
            except _Retryable as exc:
                if attempt >= self.max_retries:
                    raise WorkerError(f"куск {self.chunk.start}-{self.chunk.end}: "
                                      f"{exc} после {attempt + 1} попыток") from exc
                await self.sleep(backoff_delay(attempt))
                attempt += 1

    async def _attempt(self) -> None:
        """Одна попытка: stream-запрос диапазона, запись по смещению."""
        # End-Game: добор хвоста с явной позиции tail_offset; иначе — с done
        if self.tail_offset is not None:
            start = max(self.tail_offset, self.chunk.start + self.chunk.done)
        else:
            start = self.chunk.start + self.chunk.done
        # хвост исчерпан — Range пустой, сервер ответит 400; это не ошибка
        if start > self.chunk.end:
            return
        headers = {"Accept-Encoding": "identity", "User-Agent": USER_AGENT}
        if not self.full_body:
            headers["Range"] = f"bytes={start}-{self.chunk.end}"
        expected = self.chunk.end - start + 1
        received = 0
        try:
            async with self.client_factory() as client:
                async with client.stream("GET", self.url, headers=headers) as resp:
                    if resp.status_code == 200 and not self.full_body:
                        raise WorkerError(
                            f"сервер проигнорировал Range и ответил 200 — "
                            f"кусок {start}-{self.chunk.end} не записан")
                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise _Retryable(f"код {resp.status_code}")
                    if resp.status_code not in (200, 206):
                        raise WorkerError(f"неожиданный код {resp.status_code}")
                    # Синхронная запись по своему дескриптору — проект ТЗ 3.3,
                    # блокирующие записи по 64 КБ в event loop допустимы (как в aria2).
                    with open(self.file_path, "r+b") as fh:  # noqa: ASYNC230
                        fh.seek(start)
                        async for block in resp.aiter_bytes(_READ_BLOCK):
                            if self.limiter is not None:
                                # входящий поток до потолка — для замера базы 100%
                                self.limiter.record_incoming(len(block))
                                await self.limiter.acquire(len(block))
                            fh.write(block)
                            received += len(block)
                            # done = максимальная позиция конца записи, а не
                            # сумма байт: retry/End-Game перезаписывают те же
                            # байты, сумма завышала бы done выше полного размера
                            self.chunk.done = max(
                                self.chunk.done,
                                start + received - self.chunk.start)
                            self.on_progress(len(block))
                            if self.stop.is_set():
                                raise WorkerError("остановлено по stop-событию")
            if received < expected:
                raise _Retryable(f"тело короткое: {received} из {expected} байт")
        except WorkerError:
            raise
        except (httpx.TransportError, OSError) as exc:
            raise _Retryable(f"сетевая ошибка: {exc}") from exc
