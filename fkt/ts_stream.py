"""
ts_stream.py
------------
Local HTTP stream that exposes a selected range of the active MPEG-TS
timeshift session.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from fkt.mvt_common import dprint
from fkt.ts_storage import HybridStorage


class LocalStreamServer:
    """Serve the active timeshift storage as a loopback MPEG-TS stream."""

    CHUNK_SIZE = 64 * 1024

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id: str | None = None
        self.storage: HybridStorage | None = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_HEAD(self) -> None:
                if owner._stream_for(self.path) is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()

            def do_GET(self) -> None:
                stream = owner._stream_for(self.path)
                if stream is None:
                    self.send_error(404)
                    return
                storage, offset = stream
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    while True:
                        data = storage.read(offset, owner.CHUNK_SIZE, wait=True)
                        if not data:
                            return
                        self.wfile.write(data)
                        self.wfile.flush()
                        offset += len(data)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return
                except OSError as exc:
                    dprint(f"[Stream] Lesefehler: {exc}", flush=True)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, name="MvT-TV-StreamServer", daemon=True,
        )
        self.server_thread.start()
        self.port = self.server.server_address[1]

    def attach(self, session_id: str | None, storage: HybridStorage | None) -> None:
        with self.lock:
            self.session_id = session_id
            self.storage = storage

    @property
    def is_alive(self) -> bool:
        return self.server_thread.is_alive()

    def source_url(self, session_id: str, offset: int) -> str:
        if offset < 0:
            raise ValueError("Streamposition darf nicht negativ sein")
        with self.lock:
            if self.session_id != session_id or self.storage is None:
                raise RuntimeError("Kein aktiver Timeshift-Stream")
            if offset % self.storage.packet:
                raise ValueError("Streamposition muss auf einem TS-Paket liegen")
        token = uuid.uuid4().hex
        return f"http://127.0.0.1:{self.port}/stream/{session_id}/{offset}/{token}"

    def _stream_for(self, request_path: str) -> tuple[HybridStorage, int] | None:
        match = re.fullmatch(r"/stream/([0-9a-f]{12})/(\d+)/[0-9a-f]{32}",
                             urlsplit(request_path).path)
        if match is None:
            return None
        session_id, offset = match.groups()
        with self.lock:
            if session_id != self.session_id or self.storage is None:
                return None
            return self.storage, int(offset)

    def close(self) -> None:
        self.attach(None, None)
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)
