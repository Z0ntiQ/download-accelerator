"""Тесты select_protocol/candidate_protocols: список кандидатов, запись байтов пробы."""

from __future__ import annotations

from pathlib import Path

from downloader import candidate_protocols, select_protocol
from state import DownloadState, split_chunks
from tests.mock_server import MockServer

BIG = b"z" * (21 * 1024 * 1024)  # >20 МБ → проба включается
SMALL = b"z" * (4 * 1024 * 1024)


def test_candidates_https_includes_h2_and_h1() -> None:
    assert candidate_protocols("https://example.com/f.bin") == ["h2", "http/1.1"]


def test_candidates_http_only_h1() -> None:
    assert candidate_protocols("http://example.com/f.bin") == ["http/1.1"]


def _state(url: str, total: int) -> DownloadState:
    return DownloadState(
        url=url, etag=None, last_modified=None, total_size=total,
        protocol="", worker_count=2, chunks=split_chunks(total, 64 * 1024),
    )


async def test_probe_writes_bytes_and_marks_chunks(tmp_path: Path) -> None:
    """Кандидаты заданы явно: mock — http, а h2 по http у httpx деградирует в h11."""
    with MockServer(BIG) as srv:
        out = tmp_path / "out.bin"
        out.write_bytes(bytearray(len(BIG)))
        state = _state(srv.url, len(BIG))
        proto = await select_protocol(
            srv.url, len(BIG), out, state, candidates=("h2", "http/1.1"), duration=0.5)
        assert proto in ("h2", "http/1.1")
        assert state.protocol == proto
        written = sum(c.done for c in state.chunks)
        assert 0 < written <= 1024 * 1024
        assert out.read_bytes()[:written] == BIG[:written]
        first = state.chunks[0]
        assert first.done == min(1024 * 1024, first.end + 1)


async def test_probe_skipped_for_small_file(tmp_path: Path) -> None:
    with MockServer(SMALL) as srv:
        out = tmp_path / "out.bin"
        out.write_bytes(bytearray(len(SMALL)))
        state = _state(srv.url, len(SMALL))
        proto = await select_protocol(
            srv.url, len(SMALL), out, state, candidates=("h2", "http/1.1"))
        assert proto == "h2"  # кандидат по умолчанию, без замера
        assert srv.requests == []
        assert all(c.done == 0 for c in state.chunks)
