"""Тесты worker.py: Range-загрузка куска, ретраи, запись по смещению, стоп-событие."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from state import Chunk
from tests.mock_server import MockServer
from worker import SegmentWorker, WorkerError, backoff_delay

DATA = bytes(range(256)) * 600  # 153600 байт детерминированных данных


def _factory() -> Callable[[], httpx.AsyncClient]:
    return lambda: httpx.AsyncClient(timeout=5)


async def _noop_sleep(_seconds: float) -> None:
    pass


def _worker(chunk: Chunk, url: str, path: Path, **kw) -> SegmentWorker:
    kw.setdefault("sleep", _noop_sleep)
    return SegmentWorker(
        chunk=chunk,
        url=url,
        file_path=path,
        client_factory=_factory(),
        stop=kw.pop("stop", asyncio.Event()),
        on_progress=kw.pop("on_progress", lambda n: None),
        **kw,
    )


def test_backoff_delay_sequence() -> None:
    assert [backoff_delay(a) for a in range(5)] == [1, 2, 4, 8, 16]


async def test_worker_writes_at_offset(tmp_path: Path) -> None:
    with MockServer(DATA) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(len(DATA)))
        c1, c2 = Chunk(0, 76799), Chunk(76800, len(DATA) - 1)
        await _worker(c1, srv.url, path).run()
        await _worker(c2, srv.url, path).run()
        assert path.read_bytes() == DATA


async def test_worker_resumes_from_done_bytes(tmp_path: Path) -> None:
    with MockServer(DATA) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(len(DATA)))
        path.write_bytes(DATA[:76800])
        chunk = Chunk(0, 76799, done=500)
        await _worker(chunk, srv.url, path).run()
        assert chunk.done == 76800
        assert srv.requests[-1]["Range"] == "bytes=500-76799"
        assert path.read_bytes()[:76800] == DATA[:76800]


async def test_worker_retries_on_5xx_then_succeeds(tmp_path: Path) -> None:
    with MockServer(DATA[:1000], fail_first=2) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(1000))
        chunk = Chunk(0, 999)
        await _worker(chunk, srv.url, path).run()
        assert len(srv.requests) == 3
        assert path.read_bytes() == DATA[:1000]


async def test_worker_gives_up_after_max_retries(tmp_path: Path) -> None:
    with MockServer(DATA[:1000], always_500=True) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(1000))
        chunk = Chunk(0, 999)
        with pytest.raises(WorkerError):
            await _worker(chunk, srv.url, path, max_retries=2).run()
        assert len(srv.requests) == 3  # 1 попытка + 2 ретрая
        assert chunk.done == 0


async def test_worker_full200_response_aborts_with_error(tmp_path: Path) -> None:
    """Сервер игнорирует Range и отвечает 200: кусок не пишется, ошибка (Review Focus 1)."""
    with MockServer(DATA[:1000], ignore_range=True) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(1000))
        chunk = Chunk(100, 999)
        with pytest.raises(WorkerError):
            await _worker(chunk, srv.url, path, max_retries=0).run()
        assert path.read_bytes() == bytearray(1000)


async def test_worker_short_body_is_error(tmp_path: Path) -> None:
    """Тело короче обещанного Content-Length: WorkerError, записан только валидный префикс.

    Review Focus 2. Сколько байт дойдёт до воркера — решение httpcore (малое
    тело он проверяет до отдачи). Инвариант один: файл содержит ровно
    chunk.done валидных байт, дырок нет.
    """
    with MockServer(DATA[:1000], short_body=400) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(1000))
        chunk = Chunk(0, 999)
        with pytest.raises(WorkerError):
            await _worker(chunk, srv.url, path, max_retries=0).run()
        assert chunk.done < 1000
        assert path.read_bytes()[: chunk.done] == DATA[: chunk.done]
        assert path.read_bytes()[chunk.done :] == bytearray(1000 - chunk.done)


async def test_worker_stop_event_breaks_backoff(tmp_path: Path) -> None:
    """stop.set() во время backoff: немедленный выход с WorkerError (Review Focus 5)."""
    started = asyncio.Event()

    async def _sleep_then_stop(seconds: float) -> None:
        started.set()
        await asyncio.sleep(min(seconds, 30))

    with MockServer(DATA[:1000], always_500=True) as srv:
        path = tmp_path / "out.bin"
        path.write_bytes(bytearray(1000))
        stop = asyncio.Event()

        async def _stop_soon() -> None:
            await started.wait()
            stop.set()

        t = asyncio.create_task(_stop_soon())
        with pytest.raises(WorkerError):
            await _worker(Chunk(0, 999), srv.url, path, stop=stop, sleep=_sleep_then_stop,
                          max_retries=5).run()
        await t


async def test_worker_full_body_accepts_200(tmp_path: Path) -> None:
    """Fallback-режим (full_body): сервер без Range отдаёт 200 и всё тело — успех."""
    with MockServer(DATA[:1000], ignore_range=True) as srv:
        path = tmp_path / "full.bin"
        path.write_bytes(bytearray(1000))
        chunk = Chunk(0, 999)
        await _worker(chunk, srv.url, path, full_body=True).run()
        assert path.read_bytes() == DATA[:1000]
        assert chunk.done == 1000
