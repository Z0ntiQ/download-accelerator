"""CLI Download Accelerator.

Запуск: python main.py URL [-n N] [--max-workers M] [-o FILE]
        [--chunk-size BYTES] [--no-probe]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from checksum import checksum_matches, sha256_file
from downloader import (
    FileInfo,
    GrowthController,
    preflight,
    run_download,
    select_protocol,
)
from ratelimit import RateLimiter, parse_limit_command
from state import (
    Chunk,
    DownloadState,
    load_state,
    split_chunks,
)
from ui import ProgressUI
from worker import WorkerError


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Разобрать аргументы командной строки."""
    parser = argparse.ArgumentParser(
        prog="main.py", description="Ускоренное скачивание файлов по HTTP/HTTPS")
    parser.add_argument("url", help="прямая ссылка на файл")
    parser.add_argument("-n", "--workers", type=int, default=2,
                       help="стартовое число соединений (по умолчанию 2)")
    parser.add_argument("--max-workers", type=int, default=8,
                       help="предел соединений при росте (по умолчанию 8)")
    parser.add_argument("-o", "--output", help="имя сохраняемого файла")
    parser.add_argument("--chunk-size", type=int, default=65536,
                       help="размер куска в байтах (по умолчанию 65536)")
    parser.add_argument("--no-probe", action="store_true",
                       help="пропустить замер протоколов")
    parser.add_argument("--retries", type=int, default=3,
                       help="повторы прогона при ошибке (по умолчанию 3)")
    parser.add_argument("--rate-limit", type=float, default=None,
                       help="ограничение скорости, байт/сек (по умолчанию без лимита)")
    return parser.parse_args(argv)


def resolve_output_name(
    info: FileInfo, url: str, explicit: str | None
) -> Path:
    """Имя файла: явный параметр > Content-Disposition > путь URL > 'download'."""
    if explicit:
        return Path(explicit)
    if info.filename_hint:
        return Path(info.filename_hint)
    name = _name_from_url(url)
    return Path(name)


def _name_from_url(url: str) -> str:
    """Имя из последнего сегмента пути URL без запроса; пусто — 'download'."""
    parts = urlsplit(url)
    last = unquote(parts.path.rsplit("/", 1)[-1]).strip()
    safe = last.replace("/", "").replace("\\", "")
    return safe or "download"


def _url_path(url: str) -> str:
    """Путь URL без query и fragment — стабильная часть адреса файла."""
    return urlsplit(url).path


def state_matches(state: DownloadState, info: FileInfo) -> bool:
    """Resume допустимо при совпадении пути URL, ETag и размера.

    Сравнение идёт по пути без query: HF-CDN подписывает адрес (Expires,
    Signature, Policy), подпись меняется каждый прогон и рвала бы докачку.
    Путь (content-hash + имя файла), ETag (sha256) и размер стабильны.
    """
    return (_url_path(state.url) == _url_path(info.url)
            and state.etag == info.etag
            and state.total_size == info.total_size)


def _downloaded(state: DownloadState) -> int:
    """Сумма уже скачанных байт по всем кускам."""
    return sum(chunk.done for chunk in state.chunks)


async def _stream_plain(client: httpx.AsyncClient, url: str, out: Path) -> int:
    """Загрузка одним потоком без Range (размер неизвестен)."""
    async with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with open(out, "wb") as fh:  # noqa: ASYNC230 — стриминг на диск
            async for block in resp.aiter_bytes(65536):
                fh.write(block)
    print(f"готово: {out}")
    return 0


def _apply_limit_command(line: str, limiter: RateLimiter, ui: ProgressUI) -> None:
    """Разобрать команду лимита из stdin и применить; None — пропуск."""
    cmd = parse_limit_command(line)
    if cmd is None:
        return
    kind, val = cmd
    if kind == "percent":
        limiter.set_percent(val)
    else:
        limiter.set_rate(val)
    ui.set_limit(limiter.describe())


class _LimitCtrl:
    """Состояние живого лимита: текущий loop/limiter/ui + диспетч stdin.

    Один процессный поток читает stdin и диспетчит в ТЕКУЩИЙ loop/limiter/ui.
    _run выставляет их на время качания и снимает в finally — при retry
    команда не попадает в протухший лимитер.
    """

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.limiter: RateLimiter | None = None
        self.ui: ProgressUI | None = None

    def dispatch(self, line: str) -> None:
        loop, limiter, ui = self.loop, self.limiter, self.ui
        if loop and limiter and ui:
            loop.call_soon_threadsafe(_apply_limit_command, line, limiter, ui)


def _stdin_watcher(ctrl: _LimitCtrl) -> None:
    """Поток процесса: команды лимита из stdin → диспетч в текущий loop."""
    try:
        for line in sys.stdin:
            ctrl.dispatch(line)
    except (ValueError, OSError):
        pass


async def _run(args: argparse.Namespace, ctrl: _LimitCtrl) -> int:
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        try:
            info = await preflight(client, args.url)
        except (httpx.HTTPError, ValueError) as exc:
            print(f"ошибка разведки: {exc}", file=sys.stderr)
            return 1

        out = resolve_output_name(info, args.url, args.output)
        if info.total_size == 0:
            print("размер неизвестен — качаю одним потоком без докачки")
            return await _stream_plain(client, info.url, out)

        meta = Path(str(out) + ".meta.json")
        state: DownloadState | None = None
        if meta.exists():  # noqa: ASYNC240 — разовая проверка на старте
            loaded = load_state(meta)
            if loaded is not None and state_matches(loaded, info):
                state = loaded
                print(f"продолжаю: {_downloaded(state)}/{state.total_size}")
            elif loaded is not None:
                print("файл на сервере изменился — начинаю заново",
                      file=sys.stderr)
                meta.unlink(missing_ok=True)  # noqa: ASYNC240 — разовая чистка на старте
        if state is None:
            if not info.accept_ranges:
                print("сервер не поддерживает Range — один поток",
                      file=sys.stderr)
                chunks = [Chunk(0, info.total_size - 1)]
            else:
                chunks = split_chunks(info.total_size, args.chunk_size)
            state = DownloadState(
                url=info.url, etag=info.etag, last_modified=info.last_modified,
                total_size=info.total_size, protocol="http/1.1",
                worker_count=args.workers, chunks=chunks)

        # воркер качает по state.url; при докачке он может быть протухшим
        # (подпись CDN с Expires) — освежаем свежим адресом из разведки
        state.url = info.url

        single_full = len(state.chunks) == 1 and state.chunks[0].start == 0
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)

        if args.no_probe or single_full:
            state.protocol = ("h2" if urlsplit(info.url).scheme == "https"
                              else "http/1.1")
        else:
            proto = await select_protocol(info.url, info.total_size, out, state)
            print(f"протокол: {proto}")

        growth = GrowthController(
            start_workers=args.workers,
            max_workers=max(args.max_workers, args.workers))
        limiter = RateLimiter(args.rate_limit, default_percent=97)
        # rate=None → 100% со старта; дефолтный лимит 97% включится,
        # как только RateLimiter замерит базу 100% по фактической скорости

        # бар показывает прогресс ВСЕГО файла; downloaded стартует с offset
        # докачки, чтобы на продолжении не было «0%» при готовых 40%.
        # chunks — живые куски state: сегментный бар заполняется по ним.
        with ProgressUI(
            state.total_size, _downloaded(state), chunks=state.chunks
        ) as ui:
            ui.set_limit(limiter.describe())
            ui.set_limiter(limiter)  # живой текст speed: — describe() каждый кадр
            ctrl.loop = loop
            ctrl.limiter = limiter
            ctrl.ui = ui
            try:
                await run_download(state, out, meta, growth, stop, ui,
                                   full_body=single_full, limiter=limiter)
            except WorkerError as exc:
                print(f"ошибка: {exc}; прогресс сохранён в {meta}",
                      file=sys.stderr)
                return 1
            finally:
                ctrl.loop = None
                ctrl.limiter = None
                ctrl.ui = None
        if stop.is_set():
            print("остановлено; прогресс сохранён", file=sys.stderr)
            return 130
        # DoD-2: контрольная сумма. Эталон — ETag файла (на HF это sha256);
        # если эталон не sha256-формата, сверяем только когда он совпадает.
        actual = sha256_file(out)
        if info.etag and checksum_matches(actual, info.etag):
            print(f"готово: {out} ({state.total_size} байт, sha256 сверен)")
        elif info.etag:
            print(f"готово: {out} ({state.total_size} байт, "
                  f"sha256={actual[:12]}… эталон не sha256 — пропуск сверки)",
                  file=sys.stderr)
        else:
            print(f"готово: {out} ({state.total_size} байт, sha256={actual[:12]}… "
                  f"без эталона)")
        meta.unlink(missing_ok=True)  # noqa: ASYNC240 — разовая чистка после успеха
        return 0


_RETRY_DELAY = 5.0  # пауза между повторами прогона; тесты обнуляют


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код завершения процесса.

    При коде возврата 1 (ошибка разведки или WorkerError) прогон повторяется
    до `--retries` раз; каждый повтор читает `.meta.json` и продолжает (Д2).
    Коды 0 (успех) и 130 (остановлено) не повторяются.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    ctrl = _LimitCtrl()
    watcher = threading.Thread(target=_stdin_watcher, args=(ctrl,), daemon=True)
    watcher.start()
    attempt = 0
    while True:
        try:
            rc = asyncio.run(_run(args, ctrl))
        except KeyboardInterrupt:
            return 130
        if rc != 1 or attempt >= args.retries:
            return rc
        attempt += 1
        print(f"повтор через {_RETRY_DELAY:g} с "
              f"(попытка {attempt} из {args.retries})", file=sys.stderr)
        time.sleep(_RETRY_DELAY)


if __name__ == "__main__":
    sys.exit(main())
