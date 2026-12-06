"""Тесты контрольной суммы: sha256/md5 потоковое чтение + сверка."""

from __future__ import annotations

import hashlib

from checksum import checksum_matches, md5_file, sha256_file


def test_sha256_empty(tmp_path):
    f = tmp_path / "empty.bin"
    f.write_bytes(b"")
    assert sha256_file(f) == hashlib.sha256(b"").hexdigest()


def test_sha256_known_content(tmp_path):
    f = tmp_path / "data.bin"
    data = b"hello accelerator" * 1000
    f.write_bytes(data)
    assert sha256_file(f) == hashlib.sha256(data).hexdigest()


def test_sha256_large_streaming(tmp_path):
    # файл крупнее блока чтения — проверка потокового пути
    f = tmp_path / "big.bin"
    data = bytes(range(256)) * 20000  # ~5 МБ
    f.write_bytes(data)
    assert sha256_file(f) == hashlib.sha256(data).hexdigest()


def test_md5_matches_sha(tmp_path):
    f = tmp_path / "data.bin"
    data = b"checksum me" * 500
    f.write_bytes(data)
    assert md5_file(f) == hashlib.md5(data).hexdigest()
    assert sha256_file(f) != md5_file(f)


def test_checksum_matches_case_insensitive():
    assert checksum_matches("ABC123", "abc123") is True


def test_checksum_matches_none_expected():
    assert checksum_matches("anything", None) is True


def test_checksum_mismatch():
    assert checksum_matches("abc", "abd") is False
