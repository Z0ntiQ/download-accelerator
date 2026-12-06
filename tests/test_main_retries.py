"""Тесты main.py: повтор прогона при ошибке (флаг --retries, решение Д2)."""

from __future__ import annotations

from pathlib import Path

import pytest

import main as main_mod
from main import main, parse_args
from tests.mock_server import MockServer

DATA = bytes((i * 7 + 3) % 256 for i in range(8000))


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пауза между повторами в тесты не идёт."""
    monkeypatch.setattr(main_mod, "_RETRY_DELAY", 0.0)


def test_parse_args_retries_default() -> None:
    ns = parse_args(["http://example.com/f.bin"])
    assert ns.retries == 3


def test_parse_args_retries_custom() -> None:
    ns = parse_args(["http://example.com/f.bin", "--retries", "7"])
    assert ns.retries == 7


def test_main_retry_recovers_after_failure(tmp_path: Path) -> None:
    """Первый запрос падает (500) — повтор добирает файл, rc=0."""
    with MockServer(DATA, fail_first=1) as srv:
        out = tmp_path / "out.bin"
        rc = main([srv.url, "-o", str(out), "--no-probe",
                   "--chunk-size", "1024", "--retries", "2"])
        assert rc == 0
        assert out.read_bytes() == DATA
        assert len(srv.requests) >= 2


def test_main_retry_exhausted_returns_one(tmp_path: Path) -> None:
    """Сервер падает всегда — все попытки израсходованы, rc=1."""
    with MockServer(DATA, always_500=True) as srv:
        out = tmp_path / "out.bin"
        rc = main([srv.url, "-o", str(out), "--no-probe",
                   "--chunk-size", "1024", "--retries", "2"])
        assert rc == 1


def test_main_no_retry_when_zero(tmp_path: Path) -> None:
    """--retries 0: ошибка не повторяется, rc=1 сразу."""
    with MockServer(DATA, fail_first=1) as srv:
        out = tmp_path / "out.bin"
        rc = main([srv.url, "-o", str(out), "--no-probe",
                   "--chunk-size", "1024", "--retries", "0"])
        assert rc == 1


def test_main_success_no_retry(tmp_path: Path) -> None:
    """Успех с первого раза — повтор не нужен, rc=0."""
    with MockServer(DATA) as srv:
        out = tmp_path / "out.bin"
        rc = main([srv.url, "-o", str(out), "--no-probe",
                   "--chunk-size", "1024", "--retries", "3"])
        assert rc == 0
        assert out.read_bytes() == DATA


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
