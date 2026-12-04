"""Тесты downloader.py: preflight, рост соединений, сборка файла из очереди."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from downloader import (
    FileInfo,
    GrowthController,
    preflight,
    run_download,
    should_add_worker,
)
from state import DownloadState, split_chunks
from tests.mock_server import MockServer

DATA = bytes(range(251)) * 700  # 175700 байт


class StubUI:
    """Заглушка интерфейса: считает вызовы, ничего не рисует."""

    def __init__(self) -> None:
        self.added: list[int] = []
        self.stopped: list[int] = []
        self.total_bytes = 0

    def add_worker(self, worker_id: int) -> None:
        self.added.append(worker_id)

    def advance(self, worker_id: int, n: int) -> None:
        self.total_bytes += n

    def stop_worker(self, worker_id: int) -> None:
        self.stopped.append(worker_id)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10)


# --- should_add_worker ---

def test_should_add_worker_threshold() -> None:
    assert should_add_worker(100.0, 110.0) is True
    assert should_add_worker(100.0, 120.0) is True
    assert should_add_worker(100.0, 109.0) is False
    assert should_add_worker(0.0, 500.0) is False


# --- GrowthController ---

def test_growth_controller_stops_when_no_gain() -> None:
    g = GrowthController(start_workers=2, max_workers=8)
    assert g.observe(3_000_000, 3.0) == 0  # первое окно — базовая линия
    assert g.observe(3_000_000, 3.0) is None  # нет прироста → рост остановлен
    assert g.observe(9_000_000, 3.0) is None  # навсегда, даже при скачке
    assert g.workers == 2  # счётчик не ужимается


def test_growth_controller_grows_then_respects_cap() -> None:
    g = GrowthController(start_workers=2, max_workers=3)
    assert g.observe(3_000_000, 3.0) == 0
    assert g.observe(4_000_000, 3.0) == 1  # +33% → добавить 1
    assert g.workers == 3
    assert g.observe(6_000_000, 3.0) is None  # упёрся в потолок


def test_growth_controller_small_file_starts_at_cap() -> None:
    g = GrowthController(start_workers=2, max_workers=8)
    assert g.initial_workers(10 * 1024 * 1024) == 8
    assert g.initial_workers(50 * 1024 * 1024) == 2


def test_growth_controller_skips_unreliable_window() -> None:
    g = GrowthController(start_workers=2, max_workers=8)
    assert g.observe(3_000_000, 3.0) == 0
    assert g.observe(1000, 3.0) == 0  # мало байт → окно не решает, рост жив
    assert g.observe(4_000_000, 3.0) == 1  # базовая линия не испорчена


# --- preflight ---

async def test_preflight_detects_ranges_and_size() -> None:
    with MockServer(DATA, disposition='attachment; filename="renamed.bin"') as srv:
        async with _client() as c:
            info = await preflight(c, srv.url)
    assert isinstance(info, FileInfo)
    assert info.total_size == len(DATA)
    assert info.accept_ranges is True
    assert info.filename_hint == "renamed.bin"


async def test_preflight_no_ranges_returns_fallback() -> None:
    with MockServer(DATA, ignore_range=True, no_accept_ranges=True) as srv:
        async with _client() as c:
            info = await preflight(c, srv.url)
    assert info.accept_ranges is False
    assert info.total_size == len(DATA)


async def test_preflight_follows_redirect_and_keeps_final_url() -> None:
    with MockServer(DATA, redirect_to="/final.bin") as srv:
        async with _client() as c:
            info = await preflight(c, srv.url)
    assert info.url.endswith("/final.bin")
    assert info.total_size == len(DATA)


# --- run_download ---

def _state(url: str, chunk_size: int = 64 * 1024) -> DownloadState:
    return DownloadState(
        url=url, etag=None, last_modified=None, total_size=len(DATA),
        protocol="http/1.1", worker_count=2, chunks=split_chunks(len(DATA), chunk_size),
    )


async def test_run_download_assembles_file_from_queue(tmp_path: Path) -> None:
    with MockServer(DATA) as srv:
        out = tmp_path / "out.bin"
        state = _state(srv.url)
        ui = StubUI()
        await run_download(state, out, tmp_path / "m.meta.json",
                          GrowthController(max_workers=3), asyncio.Event(), ui)
        assert out.read_bytes() == DATA
        assert all(c.done == c.end - c.start + 1 for c in state.chunks)
        assert ui.total_bytes == len(DATA)
        assert state.worker_count == len(ui.added)


async def test_run_download_resumes_skipping_done_bytes(tmp_path: Path) -> None:
    with MockServer(DATA) as srv:
        out = tmp_path / "out.bin"
        out.write_bytes(DATA[:76800])
        state = _state(srv.url)
        # первые 76800 байт считаем уже скачанными
        left = 76800
        for c in state.chunks:
            take = max(0, min(left, c.end - c.start + 1))
            c.done = take
            left -= take
        await run_download(state, out, tmp_path / "m.meta.json",
                          GrowthController(max_workers=3), asyncio.Event(), StubUI())
        assert out.read_bytes() == DATA


async def test_run_download_surfaces_worker_error(tmp_path: Path) -> None:
    from worker import WorkerError

    with MockServer(DATA, always_500=True) as srv:
        out = tmp_path / "out.bin"
        state = _state(srv.url)
        with pytest.raises(WorkerError):
            await run_download(state, out, tmp_path / "m.meta.json",
                              GrowthController(max_workers=2), asyncio.Event(), StubUI(),
                              max_retries=0)
