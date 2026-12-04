"""Тесты protocol_probe.py: замер скорости по протоколам, выбор лучшего."""

from __future__ import annotations

from protocol_probe import ProbeResult, best_protocol, probe_protocols
from tests.mock_server import MockServer

DATA = b"y" * (4 * 1024 * 1024)


def test_probe_returns_result_per_candidate() -> None:
    with MockServer(DATA) as srv:
        results = probe_protocols(srv.url, duration=0.3)
    assert {r.protocol for r in results} == {"h2", "http/1.1"}
    for r in results:
        assert isinstance(r, ProbeResult)
        assert r.ok and r.bytes_per_sec > 0


def test_probe_marks_failed_candidate() -> None:
    results = probe_protocols("http://127.0.0.1:1/x", duration=0.2, http_timeout=1.0)
    assert all(not r.ok for r in results)


def test_best_protocol_picks_fastest_ok() -> None:
    results = [
        ProbeResult(protocol="h2", ok=True, bytes_per_sec=100.0),
        ProbeResult(protocol="http/1.1", ok=True, bytes_per_sec=900.0),
        ProbeResult(protocol="h3", ok=False, bytes_per_sec=1e9),
    ]
    assert best_protocol(results) == "http/1.1"


def test_best_protocol_none_when_all_failed() -> None:
    results = [ProbeResult(protocol="h2", ok=False, bytes_per_sec=0.0)]
    assert best_protocol(results) is None
