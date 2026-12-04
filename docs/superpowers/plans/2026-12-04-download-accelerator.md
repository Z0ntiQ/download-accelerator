# Download Accelerator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** CLI-утилита, которая качает файл по HTTP/HTTPS параллельными соединениями с динамическим ростом числа соединений, пробой протоколов и докачкой через `.meta.json`.

**Architecture:** Модули из ТЗ: `main.py` (CLI) → `downloader.py` (разведка, проба протоколов, оркестрация очереди кусков) → `worker.py` (один кусок: Range, ретраи, запись по смещению). `state.py` хранит `.meta.json`, `ui.py` рисует rich-бары. Ядро — асинхронное (`asyncio` + `httpx`).

**Tech Stack:** Python 3.13 (пол 3.11), httpx (+h2), rich, typer, pytest, ruff. Окружение: `uv venv .venv`.

**Spec:** `docs/superpowers/specs/2026-12-04-download-accelerator-design.md` (норматив поведения), `docs/tz/download_manager_tz.md` (исходные требования).

## Global Constraints

- Python 3.11+; на машине `/opt/homebrew/bin/python3.13`. Системный `python3` (3.9) не использовать.
- Зависимости: только `httpx`, `h2`, `rich`, `typer` (+ `pytest`, `ruff` для разработки).
- Потоковая запись: никогда не грузить сегмент или файл целиком в ОЗУ.
- Каждый модуль: docstrings, type hints, одна ответственность.
- Запись в файл: отдельный дескриптор на воркера, `seek+write` по смещению, без блокировок.
- User-Agent заголовок во всех запросах.
- Тесты не трогают корпоративный контур; сеть в тестах — только локальный mock-сервер, кроме задачи 8.

## Review Focus

1. Сервер игнорирует `Range` и отвечает 200 вместо 206 → воркер обязан отказаться от смещений для этого куска и не испортить файл (тест в задаче 3).
2. Фактические байты ответа короче заявленного `Content-Length` → воркер завершает кусок ошибкой, а не молча дырку (тест в задаче 3).
3. `total_size` не делится на размер куска без остатка → последний кусок меньше, покрытие полное без пропусков и пересечений (тест в задаче 2).
4. `.meta.json` битый (усечённый JSON) → состояние считается отсутствующим, предупреждение, загрузка с нуля, без падения (тест в задаче 2).
5. Ctrl+C во время сна backoff → остановка немедленная, состояние сохранено (тест в задаче 7).

---

### Task 1: Каркас проекта и окружение

**Files:**
- Create: `requirements.txt`, `pyproject.toml` (ruff-конфиг), `.gitignore`, `main.py` (заглушка с `typer.Typer()` app), `tests/__init__.py`

**Interfaces:**
- Consumes: —
- Produces: рабочее `.venv`; команда `pytest` запускается; `main.py` содержит объект `app: typer.Typer`.

- [ ] **Step 1:** `uv venv .venv && uv pip install -r requirements.txt httpx h2 rich typer pytest ruff` (requirements.txt фиксирует httpx, h2, rich, typer).
- [ ] **Step 2:** Проверка: `.venv/bin/pytest --collect-only` → exit 0 (пусто), `.venv/bin/ruff check .` → exit 0.
- [ ] **Step 3:** Commit `chore: project scaffold, uv env, ruff config`.

### Task 2: state.py — состояние и разбиение на куски

**Files:**
- Create: `state.py`, `tests/test_state.py`

**Interfaces:**
- Consumes: —
- Produces:
  - `Chunk(start: int, end: int, done: int)` (dataclass; end включительно)
  - `DownloadState(url: str, etag: str | None, last_modified: str | None, total_size: int, protocol: str, worker_count: int, chunks: list[Chunk])`
  - `split_chunks(total_size: int, chunk_size: int, max_chunks: int = 200) -> list[Chunk]`
  - `save_state(meta_path: Path, state: DownloadState) -> None` / `load_state(meta_path: Path) -> DownloadState | None` (битый JSON → `None` + warning)
  - `state_matches(state: DownloadState, url: str, etag: str | None, total_size: int) -> bool`
  - `meta_path_for(output: Path) -> Path` (`<output>.meta.json`)

- [ ] **Step 1: Тесты.** `test_split_chunks_full_cover_no_overlap` (total 1_000_001, chunk 64K: куски без пропусков/пересечений, последний забирает остаток — Review Focus 3); `test_split_chunks_small_file_single_chunk`; `test_state_roundtrip` (save→load равенство); `test_load_state_broken_json_returns_none` (Review Focus 4); `test_state_matches_detects_etag_and_size_change`.
- [ ] **Step 2:** Прогон → FAIL (`state` не импортируется).
- [ ] **Step 3: Реализация** `state.py` по сигнатурам выше. `split_chunks`: `chunk_size = max(chunk_size, ceil(total_size / max_chunks))`, остаток — последнему куску.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: state file and chunk splitting`.

### Task 3: worker.py — один кусок: Range, ретраи, запись по смещению

**Files:**
- Create: `worker.py`, `tests/test_worker.py`, `tests/mock_server.py` (stdlib `http.server` на отдельном порту: поддерживает Range, умеет отдавать 200 вместо 206, обрывать поток, без Accept-Ranges)

**Interfaces:**
- Consumes: `Chunk` из Task 2.
- Produces:
  - `class SegmentWorker(chunk: Chunk, url: str, file_path: Path, client_factory: Callable[[], httpx.AsyncClient], stop: asyncio.Event, on_progress: Callable[[int], None], max_retries: int = 5)` с методом `async def run(self) -> None` (исключение `WorkerError` после 5 неудач)
  - `def backoff_delay(attempt: int) -> float` (1,2,4,8,16)
  - `class WorkerError(Exception)`

- [ ] **Step 1: Тесты** (mock-сервер как fixture): `test_worker_writes_at_offset` (два воркера на разные куски → байты на своих местах); `test_worker_resumes_from_done_bytes` (chunk.done=500 → Range начинается со start+500); `test_worker_retries_on_5xx_then_succeeds` (сервер первые 2 ответа 500); `test_worker_gives_up_after_max_retries` (WorkerError, chunk.done сохранён); `test_worker_full200_response_aborts_with_error` (сервер игнорирует Range, отдаёт 200 весь файл → WorkerError без записи — Review Focus 1); `test_worker_short_body_is_error` (Content-Length обещан, тело короче → WorkerError — Review Focus 2); `test_backoff_delay_sequence` ([1,2,4,8,16]).
- [ ] **Step 2:** Прогон → FAIL.
- [ ] **Step 3: Реализация** `worker.py` + `tests/mock_server.py`. Поток: `client.stream("GET", headers={"Range": f"bytes={start+done}-{end}", "Accept-Encoding": "identity"})`, проверка статуса 206, запись в свой `open(path,'r+b')` через `seek`, инкремент `chunk.done` и `on_progress` на каждый блок, при сетевой ошибке/5xx/429 — retry c `await asyncio.sleep(backoff_delay(attempt))`, проверяя `stop`.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: segment worker with range, retries, offset writes`.

### Task 4: downloader.py — разведка, очередь кусков, динамический рост соединений

**Files:**
- Create: `downloader.py`, `tests/test_downloader.py`

**Interfaces:**
- Consumes: `state.*` (Task 2), `SegmentWorker, WorkerError, backoff_delay` (Task 3).
- Produces:
  - `async def preflight(client: httpx.AsyncClient, url: str) -> FileInfo` где `FileInfo(url: str, total_size: int, etag: str | None, last_modified: str | None, accept_ranges: bool, filename_hint: str | None)`
  - `def should_add_worker(prev_speed: float, cur_speed: float, threshold: float = 0.10) -> bool` (чистая функция)
  - `class GrowthController(start_workers: int = 2, max_workers: int = 8, min_file_size: int = 20*1024*1024, window_s: float = 3.0, min_window_bytes: int = 2*1024*1024, threshold: float = 0.10)` с `def observe(self, bytes_in_window: float, elapsed: float) -> int | None` (сколько воркеров добавить или `None` — рост прекращён)
  - `async def run_download(state: DownloadState, file_path: Path, meta_path: Path, growth: GrowthController, stop: asyncio.Event, ui) -> None` — очередь `asyncio.Queue[Chunk]`, воркеры берут куски, рост по `GrowthController`, финальный `worker_count` в state. Параметр `ui` — любой объект с методами `add_worker(int)`, `advance(int, int)`, `stop_worker(int)`; настоящий `ProgressUI` появляется в Task 6, тесты Task 4 подают заглушку.

- [ ] **Step 1: Тесты:** `test_should_add_worker_threshold` (0.09 → False, 0.10/0.2 → True, prev=0 → False); `test_growth_controller_stops_when_no_gain` (3 окна без прироста → None навсегда, счётчик не ужимается); `test_growth_controller_respects_cap`; `test_growth_controller_small_file_starts_at_cap` (total < 20MB → сразу потолок); `test_preflight_detects_ranges_and_size` (mock 206 + Accept-Ranges); `test_preflight_no_ranges_returns_fallback` (200 без Accept-Ranges → accept_ranges=False); `test_preflight_follows_redirect_and_keeps_final_url`; `test_run_download_assembles_file_from_queue` (mock-сервер, 3 куска, итог побайтово равен оригиналу — unit-тест сборки из ТЗ).
- [ ] **Step 2:** Прогон → FAIL.
- [ ] **Step 3: Реализация** `downloader.py`. `preflight`: `GET` с `Range: bytes=0-0`, follow redirects, разбор `Content-Range`/`Content-Length`/`Accept-Ranges`/`Content-Disposition`. `run_download`: pre-allocate `truncate(total_size)`, очередь из `split_chunks`, запуск `start_workers` воркеров, таскер роста читает скорость и спавнит воркеров по `should_add_worker`, state сохраняется раз в 1 с или 1 МБ.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: preflight, chunk queue, dynamic connection growth`.

### Task 5: Проба протоколов и выбор лучшего

**Files:**
- Modify: `downloader.py` (функция `probe_protocols`), `tests/test_protocols.py`

**Interfaces:**
- Consumes: mock-сервер Task 3 (добавить HTTPS-вариант с самоподписанным сертификатом; h1+h2 через `httpx` transport).
- Produces:
  - `def candidate_protocols(url: str) -> list[str]` (`h2`, `http/1.1` для https; только `http/1.1` для http)
  - `async def probe_protocols(url: str, total_size: int, file_path: Path | None, state: DownloadState, client_factory) -> str` — замер `Range: bytes=0-1048575` на кандидата, выбор максимума скорости; байты пробы пишутся в файл и куски отмечаются; `total_size < 20MB` → `candidate_protocols[0]` без замера; результат в `state.protocol`.

- [ ] **Step 1: Тесты:** `test_candidates_https_includes_h2_and_h1`; `test_candidates_http_only_h1`; `test_probe_picks_fastest` (замеры инжектируются фиктурой, h2 медленнее → выбран h1); `test_probe_writes_bytes_and_marks_chunks` (первые 1 МБ файла записаны, куски диапазона 0–1МБ done); `test_probe_skipped_for_small_file`.
- [ ] **Step 2:** Прогон → FAIL.
- [ ] **Step 3: Реализация.** Замер параллельно по кандидатам, таймаут пробы 10 с, ошибка кандидата → кандидат исключается.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: protocol probing, fastest wins`.

### Task 6: ui.py — прогресс rich

**Files:**
- Create: `ui.py`, `tests/test_ui.py`

**Interfaces:**
- Consumes: —
- Produces: `class ProgressUI(total_size: int, console: rich.console.Console | None = None)` с `def add_worker(self, worker_id: int) -> None`, `def advance(self, worker_id: int, n: int) -> None`, `def stop_worker(self, worker_id: int) -> None`, `def __enter__/__exit__` (запуск/остановка `rich.progress.Progress`). Общий бар: проценты, МБ, суммарная скорость, ETA; на воркера — мини-бар. В не-TTY rich деградирует сам.

- [ ] **Step 1: Тесты:** `test_ui_advance_tracks_totals` (Console(file=StringIO()) — advance суммируется, ошибок нет); `test_ui_add_stop_worker_no_crash`.
- [ ] **Step 2:** Прогон → FAIL.
- [ ] **Step 3: Реализация** по сигнатурам.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: rich progress UI`.

### Task 7: main.py — CLI, SIGINT, связывание

**Files:**
- Modify: `main.py`, `tests/test_main.py`

**Interfaces:**
- Consumes: `downloader.run_download, preflight, probe_protocols`, `state.*`, `ui.ProgressUI`.
- Produces: `app: typer.Typer`; команда `main(url: str, threads: int = 8, output: str | None, chunk_size_kb: int = 64)`; `def resolve_output(url: str, hint: str | None, explicit: str | None) -> Path`; `def sha256_of(path: Path) -> str`.

- [ ] **Step 1: Тесты:** `test_resolve_output_prefers_content_disposition_then_url_tail` (query-параметры отбрасываются); `test_resume_reuses_matching_state` (state совпадает → chunks с done, mock докачивает остаток); `test_state_mismatch_restarts` (etag другой → предупреждение, с нуля); `test_sigint_during_backoff_stops_immediately` (stop.set() во время сна backoff → воркер выходит < 0.2 с, state записан — Review Focus 5); `test_fallback_single_stream_when_no_ranges` (mock без Accept-Ranges → 1 поток, файл цел).
- [ ] **Step 2:** Прогон → FAIL.
- [ ] **Step 3: Реализация.** `signal.SIGINT` → `stop.set()`; после остановки — save_state, exit code 130; успех — удалить `.meta.json`, напечатать SHA256 файла.
- [ ] **Step 4:** Прогон → PASS.
- [ ] **Step 5:** Commit `feat: CLI wiring, graceful SIGINT, resume flow`.

### Task 8: Приёмка на реальном файле

**Files:** Create: `scripts/acceptance.sh`

**Interfaces:** Consumes: всё. Produces: протокол приёмки в `docs/acceptance-2026-12-XX.md`.

- [x] **Step 1:** `pytest -v` и `ruff check .` → зелёные (гейты 4, 5).
- [x] **Step 2:** Публичный файл ≥ 100 МБ с Range (например `https://speed.hetzner.de/100MB.bin` или зеркало Ubuntu): `.venv/bin/python main.py <url> -n 8 -o /tmp/dacc-test.bin`; SHA256 сверить с эталоном провайдера или повторным скачиванием в 1 поток (гейт 1).
- [x] **Step 3:** Повторить запуск, на ~50% послать SIGINT процессу; перезапустить; файл докачан, SHA256 совпадает, `.meta.json` удалён (гейт 2).
- [x] **Step 4:** Локальный mock без Accept-Ranges: предупреждение, 1 поток, файл цел (гейт 3).
- [x] **Step 5:** Проверить лог: рост соединений остановился на насыщении/потолке, выбранный протокол в `.meta.json`/логе (гейт 6). Результаты — в `docs/acceptance-<date>.md`, коммит.
