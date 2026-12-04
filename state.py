"""Управление состоянием докачки: разбиение на куски и файл `.meta.json`."""

from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Chunk:
    """Один диапазон байт файла. `end` включительно. `done` — уже скачанные байты."""

    start: int
    end: int
    done: int = 0

    @property
    def remaining(self) -> int:
        """Сколько байт осталось скачать в этом куске."""
        return self.end - self.start + 1 - self.done


@dataclass
class DownloadState:
    """Состояние загрузки: URL, эталоны файла, размер, протокол и прогресс кусков."""

    url: str
    etag: str | None
    last_modified: str | None
    total_size: int
    protocol: str
    worker_count: int
    chunks: list[Chunk] = field(default_factory=list)


def split_chunks(total_size: int, chunk_size: int, max_chunks: int = 200) -> list[Chunk]:
    """Разбить файл на куски. Кусков не больше `max_chunks`, остаток забирает последний.

    Эффективный размер куска: `max(chunk_size, ceil(total_size / max_chunks))`.
    """
    if total_size <= 0:
        return []
    size = max(chunk_size, math.ceil(total_size / max_chunks))
    chunks: list[Chunk] = []
    start = 0
    while start < total_size:
        end = min(start + size, total_size) - 1
        chunks.append(Chunk(start=start, end=end))
        start = end + 1
    return chunks


def meta_path_for(output: Path) -> Path:
    """Путь файла метаданных рядом с целевым файлом."""
    return output.with_name(output.name + ".meta.json")


def save_state(meta_path: Path, state: DownloadState) -> None:
    """Атомарно записать состояние: временный файл + переименование."""
    tmp = meta_path.with_suffix(meta_path.suffix + ".tmp")
    payload = asdict(state)
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(meta_path)


def load_state(meta_path: Path) -> DownloadState | None:
    """Прочитать состояние. Нет файла или битый JSON — None и предупреждение в stderr."""
    if not meta_path.exists():
        return None
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        chunks = [Chunk(**c) for c in payload["chunks"]]
        return DownloadState(
            url=payload["url"],
            etag=payload.get("etag"),
            last_modified=payload.get("last_modified"),
            total_size=int(payload["total_size"]),
            protocol=payload.get("protocol", "http/1.1"),
            worker_count=int(payload.get("worker_count", 1)),
            chunks=chunks,
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        print(f"Предупреждение: файл состояния {meta_path} повреждён, начинаю заново.",
              file=sys.stderr)
        return None


def state_matches(state: DownloadState, url: str, etag: str | None, total_size: int) -> bool:
    """Сверить состояние с текущими данными сервера: URL, ETag, размер."""
    return state.url == url and state.etag == etag and state.total_size == total_size
