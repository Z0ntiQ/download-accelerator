"""Тесты ui.py: учёт прогресса без падения в не-TTY (StringIO-консоль)."""

from __future__ import annotations

import io

from rich.console import Console

from ui import ProgressUI


def test_ui_advance_tracks_totals() -> None:
    console = Console(file=io.StringIO(), force_terminal=False, width=80)
    ui = ProgressUI(1000, console=console)
    with ui:
        ui.add_worker(0)
        ui.add_worker(1)
        ui.advance(0, 400)
        ui.advance(1, 350)
        ui.stop_worker(1)
        ui.advance(0, 250)
    assert ui.downloaded == 1000
    output = console.file.getvalue()
    assert "файл" in output
    assert "поток 0" in output


def test_ui_add_stop_worker_no_crash() -> None:
    console = Console(file=io.StringIO(), force_terminal=False, width=80)
    ui = ProgressUI(100, console=console)
    with ui:
        ui.add_worker(0)
        ui.stop_worker(0)
        ui.stop_worker(99)  # остановка несуществующего — без падения
    assert ui.downloaded == 0
