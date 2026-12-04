"""Разведка протоколов: замер скорости на коротком ranged-отрезке, выбор лучшего.

Кандидаты MVP: HTTP/2 и HTTP/1.1 (httpx). HTTP/3 (QUIC) — вне объёма
(экспериментальная зависимость, см. дизайн-док, раздел «не-цели»).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from worker import USER_AGENT

CANDIDATES = ("h2", "http/1.1")
_PROBE_RANGE = "bytes=0-1048575"  # максимум 1 МБ на замер


@dataclass
class ProbeResult:
    """Итог замера одного протокола: дошёл ли и с какой скоростью."""

    protocol: str
    ok: bool
    bytes_per_sec: float


async def _probe_one(
    url: str,
    protocol: str,
    duration: float,
    http_timeout: float,
    sink: Callable[[bytes], None] | None = None,
) -> ProbeResult:
    """Скачать ranged-отрезок не дольше `duration` секунд и посчитать скорость.

    `sink` (если задан) получает каждый блок байтов — так проба не тратит
    трафик впустую: байты пишутся в целевой файл.
    """
    client = httpx.AsyncClient(
        http2=(protocol == "h2"),
        timeout=http_timeout,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
    )
    received = 0
    started = time.monotonic()
    try:
        async with client:
            async with client.stream("GET", url, headers={"Range": _PROBE_RANGE}) as resp:
                if resp.status_code not in (200, 206):
                    return ProbeResult(protocol, ok=False, bytes_per_sec=0.0)
                async for block in resp.aiter_bytes(64 * 1024):
                    received += len(block)
                    if sink is not None:
                        sink(block)
                    if time.monotonic() - started >= duration:
                        break
        elapsed = max(time.monotonic() - started, 1e-6)
        return ProbeResult(protocol, ok=True, bytes_per_sec=received / elapsed)
    except (httpx.HTTPError, OSError):
        return ProbeResult(protocol, ok=False, bytes_per_sec=0.0)


async def probe_protocols_async(
    url: str,
    candidates: tuple[str, ...] = CANDIDATES,
    duration: float = 2.0,
    http_timeout: float = 10.0,
    sink: Callable[[bytes], None] | None = None,
) -> list[ProbeResult]:
    """Замерить каждый кандидат последовательно и вернуть список результатов."""
    results: list[ProbeResult] = []
    for protocol in candidates:
        results.append(await _probe_one(url, protocol, duration, http_timeout, sink))
    return results


def probe_protocols(
    url: str,
    candidates: tuple[str, ...] = CANDIDATES,
    duration: float = 2.0,
    http_timeout: float = 10.0,
) -> list[ProbeResult]:
    """Синхронная обёртка для CLI: замерить скорость по каждому протоколу."""
    return asyncio.run(probe_protocols_async(url, candidates, duration, http_timeout))


def best_protocol(results: list[ProbeResult]) -> str | None:
    """Протокол с максимальной скоростью среди успешных; None — если все упали."""
    ok = [r for r in results if r.ok]
    if not ok:
        return None
    return max(ok, key=lambda r: r.bytes_per_sec).protocol
