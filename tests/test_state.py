"""Тесты state.py: разбиение на куски, файл состояния, сверка актуальности."""

from dataclasses import asdict

from state import (
    Chunk,
    DownloadState,
    load_state,
    meta_path_for,
    save_state,
    split_chunks,
    state_matches,
)


def test_split_chunks_full_cover_no_overlap() -> None:
    """Куски покрывают файл целиком, без пропусков и пересечений, остаток — последнему."""
    total = 1_000_001
    chunks = split_chunks(total, 64 * 1024)
    assert chunks, "пустой список кусков"
    assert chunks[0].start == 0
    assert chunks[-1].end == total - 1
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert nxt.start == prev.end + 1
    assert all(c.end >= c.start for c in chunks)
    assert sum(c.end - c.start + 1 for c in chunks) == total


def test_split_chunks_small_file_single_chunk() -> None:
    chunks = split_chunks(1000, 64 * 1024)
    assert len(chunks) == 1
    assert chunks[0] == Chunk(start=0, end=999, done=0)


def test_split_chunks_respects_max_chunks() -> None:
    total = 100 * 1024 * 1024
    chunks = split_chunks(total, 64 * 1024, max_chunks=200)
    assert len(chunks) <= 200
    assert chunks[-1].end == total - 1


def test_meta_path_for_appends_suffix(tmp_path) -> None:
    out = tmp_path / "file.bin"
    assert meta_path_for(out) == tmp_path / "file.bin.meta.json"


def _make_state() -> DownloadState:
    return DownloadState(
        url="https://example.com/f.bin",
        etag='"abc"',
        last_modified="Fri, 04 Dec 2026 00:00:00 GMT",
        total_size=10_000,
        protocol="h2",
        worker_count=4,
        chunks=split_chunks(10_000, 4096),
    )


def test_state_roundtrip(tmp_path) -> None:
    state = _make_state()
    state.chunks[0].done = 512
    meta = tmp_path / "x.meta.json"
    save_state(meta, state)
    loaded = load_state(meta)
    assert loaded is not None
    assert asdict(loaded) == asdict(state)


def test_load_state_missing_returns_none(tmp_path) -> None:
    assert load_state(tmp_path / "nope.meta.json") is None


def test_load_state_broken_json_returns_none(tmp_path, capsys) -> None:
    meta = tmp_path / "x.meta.json"
    meta.write_text('{"url": "https://ex', encoding="utf-8")
    assert load_state(meta) is None
    assert "meta" in capsys.readouterr().err.lower()


def test_state_matches_detects_etag_and_size_change() -> None:
    state = _make_state()
    assert state_matches(state, state.url, state.etag, state.total_size)
    assert not state_matches(state, state.url, '"другой"', state.total_size)
    assert not state_matches(state, state.url, state.etag, 9_999)
    assert not state_matches(state, "https://example.com/other.bin", state.etag, state.total_size)
