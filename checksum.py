"""Контрольная сумма файла: SHA-256 потоковым чтением + сверка с эталоном.

Эталон берётся из preflight (HTTP-заголовок x-linked-etag / ETag) или
считается заново. Потоковое чтение — файл может быть больше памяти.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_READ_BLOCK = 1024 * 1024  # 1 МБ на блок — компромисс память/скорость


def sha256_file(path: Path) -> str:
    """SHA-256 файла потоковым чтением; пустой файл — сумма пустой строки."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:  # noqa: ASYNC230 — чтение на диске
        while block := fh.read(_READ_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def md5_file(path: Path) -> str:
    """MD5 файла потоковым чтением."""
    digest = hashlib.md5()  # noqa: S324 — MD5 для сверки, не криптография
    with open(path, "rb") as fh:  # noqa: ASYNC230
        while block := fh.read(_READ_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def checksum_matches(actual: str, expected: str | None) -> bool:
    """Сверка суммы с эталоном; None-эталон — совпадает (нечего сверять)."""
    if expected is None:
        return True
    return actual.lower() == expected.strip().lower()
