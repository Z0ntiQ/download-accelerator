"""Mock HTTP-сервер для тестов worker/downloader: Range, отказы, обрывы."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class _Handler(BaseHTTPRequestHandler):
    """Отдаёт self.data по правилам конфигурации класса."""

    cfg: dict[str, Any] = {}

    def log_message(self, *args: Any) -> None:  # тихий сервер
        pass

    def _serve(self) -> None:
        cfg = type(self).cfg
        cfg["requests"].append(dict(self.headers))
        data: bytes = cfg["data"]
        fail_first: int = cfg.get("fail_first", 0)
        if len(cfg["requests"]) <= fail_first:
            self.send_response(500)
            self.end_headers()
            return
        if cfg.get("always_500"):
            self.send_response(500)
            self.end_headers()
            return
        range_hdr = self.headers.get("Range")
        redirect_to: str | None = cfg.get("redirect_to")
        if redirect_to and self.path == cfg.get("redirect_from", "/file.bin"):
            self.send_response(302)
            self.send_header("Location", redirect_to)
            self.end_headers()
            return
        disposition: str | None = cfg.get("disposition")
        if range_hdr and not cfg.get("ignore_range"):
            spec = range_hdr.removeprefix("bytes=")
            start_s, end_s = spec.split("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(data) - 1
            payload = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            if cfg.get("short_body"):
                payload = payload[: max(0, len(payload) - cfg["short_body"])]
            self.wfile.write(payload)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        if not cfg.get("no_accept_ranges"):
            self.send_header("Accept-Ranges", "bytes")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(data)

    do_GET = _serve
    do_HEAD = _serve


class MockServer:
    """Поднимает http.server на случайном порту в фоновой потоке."""

    def __init__(self, data: bytes, **cfg: Any) -> None:
        handler = type("H", (_Handler,), {"cfg": {"data": data, "requests": [], **cfg}})
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self.requests: list[dict[str, Any]] = handler.cfg["requests"]

    @property
    def url(self) -> str:
        port = self._httpd.server_address[1]
        return f"http://127.0.0.1:{port}/file.bin"

    def __enter__(self) -> MockServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
