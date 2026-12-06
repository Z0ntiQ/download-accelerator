"""Тесты main.py: аргументы, имя файла, сверка resume, сквозной прогон на моке."""

from __future__ import annotations

from pathlib import Path

import pytest

from downloader import FileInfo
from main import main, parse_args, resolve_output_name, state_matches
from state import DownloadState, save_state, split_chunks
from tests.mock_server import MockServer

DATA = bytes((i * 7 + 3) % 256 for i in range(8000))


def _info(**over) -> FileInfo:
    base = dict(
        url="https://example.com/dir/f.bin", total_size=100, etag='"E1"',
        last_modified=None, accept_ranges=True, filename_hint=None,
    )
    base.update(over)
    return FileInfo(**base)  # type: ignore[arg-type]


def _state(url: str, total: int, etag: str | None, chunk_size: int) -> DownloadState:
    return DownloadState(
        url=url, etag=etag, last_modified=None, total_size=total,
        protocol="http/1.1", worker_count=2,
        chunks=split_chunks(total, chunk_size))


def test_parse_args_defaults() -> None:
    ns = parse_args(["http://example.com/f.bin"])
    assert ns.workers == 2
    assert ns.max_workers == 8
    assert ns.chunk_size == 65536
    assert ns.no_probe is False
    assert ns.output is None


def test_parse_args_full() -> None:
    ns = parse_args([
        "http://example.com/f.bin", "-n", "3", "--max-workers", "12",
        "-o", "/tmp/a.bin", "--chunk-size", "1024", "--no-probe",
    ])
    assert (ns.workers, ns.max_workers) == (3, 12)
    assert ns.output == "/tmp/a.bin"
    assert ns.chunk_size == 1024
    assert ns.no_probe is True


def test_resolve_output_explicit_wins() -> None:
    info = _info(filename_hint="from-header.pdf")
    assert resolve_output_name(info, "https://example.com/dir/f.bin", "custom.bin") \
        == Path("custom.bin")


def test_resolve_output_from_header() -> None:
    info = _info(filename_hint="report.pdf")
    assert resolve_output_name(info, "https://example.com/dir/f.bin", None) \
        == Path("report.pdf")


def test_resolve_output_from_url() -> None:
    got = resolve_output_name(
        _info(), "https://example.com/dir/my%20file.bin?token=abc", None)
    assert got == Path("my file.bin")


def test_resolve_output_fallback() -> None:
    assert resolve_output_name(_info(), "https://example.com/", None) \
        == Path("download")


def test_state_matches_accepts_same_file() -> None:
    assert state_matches(_state(_info().url, 100, '"E1"', 10), _info()) is True


def test_state_matches_rejects_changed_etag() -> None:
    assert state_matches(_state(_info().url, 100, '"E1"', 10),
                         _info(etag='"E2"')) is False


def test_state_matches_rejects_changed_url_or_size() -> None:
    state = _state(_info().url, 100, '"E1"', 10)
    assert state_matches(state, _info(url="https://example.com/other.bin")) is False
    assert state_matches(state, _info(total_size=200)) is False


def test_state_matches_ignores_url_query() -> None:
    """Подпись CDN (query) меняется между прогонами — путь + etag + size решают."""
    state = _state("https://cdn.example.com/x/file.bin?sig=A", 100, '"E1"', 10)
    info = _info(url="https://cdn.example.com/x/file.bin?sig=B&exp=9")
    assert state_matches(state, info) is True


def test_state_matches_rejects_different_path() -> None:
    state = _state("https://cdn.example.com/x/file.bin?sig=A", 100, '"E1"', 10)
    info = _info(url="https://cdn.example.com/x/other.bin?sig=B")
    assert state_matches(state, info) is False


def test_main_end_to_end(tmp_path: Path) -> None:
    with MockServer(DATA) as srv:
        out = tmp_path / "out.bin"
        rc = main([srv.url, "-o", str(out), "--no-probe", "--chunk-size", "1024"])
        assert rc == 0
        assert out.read_bytes() == DATA
        assert not Path(str(out) + ".meta.json").exists()


def test_main_resume_from_partial(tmp_path: Path) -> None:
    out = tmp_path / "out.bin"
    out.write_bytes(DATA[:4000])
    with MockServer(DATA) as srv:
        state = _state(srv.url, len(DATA), None, 1000)
        for chunk in state.chunks[:4]:
            chunk.done = chunk.end - chunk.start + 1
        save_state(Path(str(out) + ".meta.json"), state)
        rc = main([srv.url, "-o", str(out), "--no-probe", "--chunk-size", "1024"])
        assert rc == 0
        assert out.read_bytes() == DATA


def test_main_missing_server(tmp_path: Path) -> None:
    rc = main(["http://127.0.0.1:1/x.bin", "-o", str(tmp_path / "o.bin")])
    assert rc == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
