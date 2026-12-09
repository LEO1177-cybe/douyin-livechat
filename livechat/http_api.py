"""本地 HTTP + SSE 接口（仅绑定回环地址 127.0.0.1，零第三方 Web 依赖）。

端点：
  GET  /health
  GET  /events?since_seq=0&kinds=chat,gift&limit=200
  GET  /stream                      (SSE 实时事件流)
  GET  /stats?window=60
  POST /start   {room, hwnd?, roi?, auto?, minutes?}
  POST /stop
  POST /ingest  {kind, user, text/gift/n, ...}   (供本地浏览器扩展推送)
  POST /shutdown
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .config import DEFAULT_RUNTIME_DIR, parse_roi_str
from .service import LiveChatService

ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _state_file(port: int) -> Path:
    return DEFAULT_RUNTIME_DIR / f"server_{port}.json"


class LiveChatHTTPServer:
    """线程安全的本地 HTTP + SSE 服务包装器。"""

    def __init__(
        self,
        service: LiveChatService,
        host: str = "127.0.0.1",
        port: int = 8790,
    ) -> None:
        if host not in ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(f"安全限制：HTTP 服务只允许绑定回环地址，拒绝 {host!r}")
        self.service = service
        self.host = host
        self.port = int(port)
        self._shutdown_ev = threading.Event()
        self._httpd = self._build_server()
        self.port = int(self._httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    def _build_server(self) -> ThreadingHTTPServer:
        service = self.service
        shutdown_ev = self._shutdown_ev

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _set_cors(self) -> None:
                origin = self.headers.get("Origin", "")
                if (
                    origin.startswith("http://127.0.0.1")
                    or origin.startswith("http://localhost")
                    or origin.startswith("chrome-extension://")
                    or origin.startswith("https://live.douyin.com")
                    or origin.startswith("https://www.douyin.com")
                ):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")

            def _send_json(self, status: int, data: Dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self._set_cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 1024 * 1024))
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self._set_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)

                if path == "/health":
                    self._send_json(200, service.get_health())
                    return

                if path == "/events":
                    since_seq = int((qs.get("since_seq") or ["0"])[0])
                    limit = int((qs.get("limit") or ["200"])[0])
                    kinds_raw = (qs.get("kinds") or [""])[0]
                    kinds = [k for k in kinds_raw.split(",") if k.strip()] if kinds_raw else None
                    since_s = (qs.get("since_s") or [""])[0]
                    since_epoch = (time.time() - float(since_s)) if since_s else None
                    self._send_json(
                        200,
                        service.get_events(
                            since_seq=since_seq,
                            kinds=kinds,
                            limit=limit,
                            since_epoch=since_epoch,
                        ),
                    )
                    return

                if path == "/stats":
                    window = float((qs.get("window") or ["60"])[0])
                    self._send_json(200, service.get_stats(window_s=window))
                    return

                if path == "/stream":
                    self._handle_sse(qs)
                    return

                self._send_json(404, {"ok": False, "error": f"未知端点: {path}"})

            def _handle_sse(self, qs: Dict[str, Any]) -> None:
                kinds_raw = (qs.get("kinds") or [""])[0]
                kind_set = {k.strip() for k in kinds_raw.split(",") if k.strip()} if kinds_raw else None
                since_seq = int((qs.get("since_seq") or ["0"])[0])

                self.send_response(200)
                self._set_cors()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                sub_q = service.subscribe_sse()
                try:
                    # 先补发 since_seq 之后的缓冲事件（若请求指定了 since_seq）
                    if since_seq > 0:
                        backfill = service.get_events(since_seq=since_seq, limit=500)["events"]
                        for ev in backfill:
                            if kind_set is None or ev.get("kind") in kind_set:
                                self._write_sse_event(ev)

                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()

                    while not shutdown_ev.is_set():
                        try:
                            ev = sub_q.get(timeout=15.0)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        if kind_set is not None and ev.get("kind") not in kind_set:
                            continue
                        self._write_sse_event(ev)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    service.unsubscribe_sse(sub_q)

            def _write_sse_event(self, ev: Dict[str, Any]) -> None:
                seq = ev.get("seq", "")
                kind = ev.get("kind", "event")
                data = json.dumps(ev, ensure_ascii=False)
                chunk = f"id: {seq}\nevent: {kind}\ndata: {data}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                try:
                    body = self._read_json_body()
                except (json.JSONDecodeError, ValueError) as exc:
                    self._send_json(400, {"ok": False, "error": f"无效 JSON: {exc}"})
                    return

                if path == "/start":
                    roi_val = body.get("roi")
                    roi = None
                    if isinstance(roi_val, str) and roi_val.strip():
                        try:
                            roi = parse_roi_str(roi_val)
                        except ValueError as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                    elif isinstance(roi_val, (list, tuple)) and len(roi_val) == 4:
                        roi = tuple(int(v) for v in roi_val)

                    res = service.start(
                        room=str(body.get("room") or "抖音直播"),
                        hwnd=int(body["hwnd"]) if body.get("hwnd") else None,
                        roi=roi,
                        auto=bool(body.get("auto", True)),
                        minutes=float(body.get("minutes") or 0.0),
                        offline_dir=body.get("offline"),
                        out_root=body.get("out"),
                        record_dir=body.get("record"),
                        strict_self_check=bool(body.get("strict_self_check", False)),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/stop":
                    res = service.stop()
                    self._send_json(200, res)
                    return

                if path == "/ingest":
                    res = service.ingest(body)
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/shutdown":
                    res = service.stop()
                    res["shutting_down"] = True
                    self._send_json(200, res)
                    shutdown_ev.set()
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return

                self._send_json(404, {"ok": False, "error": f"未知端点: {path}"})

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        return _Server((self.host, self.port), Handler)

    def _write_state_file(self) -> None:
        try:
            sf = _state_file(self.port)
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "host": self.host,
                        "port": self.port,
                        "started_at": time.time(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _remove_state_file(self) -> None:
        try:
            sf = _state_file(self.port)
            if sf.is_file():
                sf.unlink()
        except OSError:
            pass

    def start_background(self) -> None:
        self._write_state_file()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name=f"livechat-http-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def serve_forever(self) -> None:
        self._write_state_file()
        try:
            self._httpd.serve_forever(poll_interval=0.25)
        finally:
            self._remove_state_file()

    def close(self) -> None:
        self._shutdown_ev.set()
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            self._remove_state_file()
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=2.0)
