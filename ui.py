"""Терминальный прогресс на rich: общий бар и мини-бары потоков.

В не-TTY rich деградирует сам (обычные строки), отдельной логики не нужно.
"""

from __future__ import annotations

from types import TracebackType
from typing import Self

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)


class ProgressUI:
    """Индикатор по контракту downloader.ProgressTarget + контекст-менеджер rich."""

    def __init__(self, total_size: int, console: Console | None = None) -> None:
        self.downloaded = 0
        self._console = console or Console()
        self._progress = Progress(
            TextColumn("[bold]{task.description}"),
            BarColumn(),
            TextColumn("{task.percentage:>3.0f}%"),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=self._console,
        )
        self._total_task = self._progress.add_task("файл", total=total_size)
        self._worker_tasks: dict[int, TaskID] = {}

    def add_worker(self, worker_id: int) -> None:
        """Показать мини-бар потока (без финального размера — куски меняются)."""
        if worker_id not in self._worker_tasks:
            self._worker_tasks[worker_id] = self._progress.add_task(
                f"поток {worker_id}", total=None)

    def advance(self, worker_id: int, n: int) -> None:
        """Прибавить `n` байт к общему прогрессу и к бару потока."""
        self.downloaded += n
        self._progress.update(self._total_task, advance=n)
        task_id = self._worker_tasks.get(worker_id)
        if task_id is not None:
            self._progress.update(task_id, advance=n)

    def stop_worker(self, worker_id: int) -> None:
        """Убрать бар завершённого потока; неизвестный id — бездействие."""
        task_id = self._worker_tasks.pop(worker_id, None)
        if task_id is not None:
            self._progress.remove_task(task_id)

    def set_limit(self, text: str) -> None:
        """Показать текущий лимит скорости в описании общего бара."""
        self._progress.update(self._total_task, description=f"файл · {text}")

    def __enter__(self) -> Self:
        self._progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._progress.stop()
