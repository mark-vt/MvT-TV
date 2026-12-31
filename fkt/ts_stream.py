"""
ts_stream.py
------------
Local HTTP stream that exposes a selected position of an active MPEG-TS
timeshift session (several sessions may be active, e.g. recordings).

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
    """Serve the active timeshift storages as loopback MPEG-TS streams."""

    # Bytes read from the storage and written to the client per iteration.
    CHUNK_SIZE = 64 * 1024

    # Inputs: none.
    # Returns: None.
    # Purpose: Start the loopback HTTP server that streams the attached storages.
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.storages: dict[str, HybridStorage] = {}
        # The handler class needs access to this server object, not to its own instance.
        owner = self

        # Request handler created by the HTTP server for every connection.
        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.0 without Content-Length: the stream simply ends when the socket closes.
            protocol_version = "HTTP/1.0"

            # Inputs: none.
            # Returns: None.
            # Purpose: Answer a HEAD probe with the stream headers if the URL is valid.
            def do_HEAD(self) -> None:
                if owner._stream_for(self.path) is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()

            # Inputs: none.
            # Returns: None.
            # Purpose: Stream the storage from the requested offset until it ends or the client leaves.
            def do_GET(self) -> None:
                # Resolve session and start offset from the URL; unknown streams get 404.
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
                    # Follow the growing storage: read blocks wait for new data,
                    # an empty read means the session ended (closed, stopped or failed).
                    while True:
                        data = storage.read(offset, owner.CHUNK_SIZE, wait=True)
                        if not data:
                            return
                        self.wfile.write(data)
                        self.wfile.flush()
                        offset += len(data)
                # The player closed the connection (e.g. on seek or stop): not an error.
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return
                except OSError as exc:
                    dprint(f"[Stream] Lesefehler: {exc}", flush=True)

            # Inputs: _format, *_args.
            # Returns: None.
            # Purpose: Suppress the default per-request logging to stderr.
            def log_message(self, _format: str, *_args: object) -> None:
                return

        # Bind to a free loopback port and serve requests in a background daemon thread.
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, name="MvT-TV-StreamServer", daemon=True,
        )
        self.server_thread.start()
        self.port = self.server.server_address[1]

    # Inputs: session_id, storage.
    # Returns: None.
    # Purpose: Make a timeshift storage available under its session id.
    def attach(self, session_id: str, storage: HybridStorage) -> None:
        with self.lock:
            self.storages[session_id] = storage

    # Inputs: session_id.
    # Returns: None.
    # Purpose: Stop offering the storage of the given session for new requests.
    def detach(self, session_id: str) -> None:
        with self.lock:
            self.storages.pop(session_id, None)

    # Inputs: none.
    # Returns: bool.
    # Purpose: Tell whether the HTTP server thread is still running.
    @property
    def is_alive(self) -> bool:
        return self.server_thread.is_alive()

    # Inputs: session_id, offset.
    # Returns: str.
    # Purpose: Build a unique loopback URL that streams the session from a byte offset.
    def source_url(self, session_id: str, offset: int) -> str:
        if offset < 0:
            raise ValueError("Streamposition darf nicht negativ sein")
        # Only known sessions and offsets aligned to a TS packet boundary are valid.
        with self.lock:
            storage = self.storages.get(session_id)
            if storage is None:
                raise RuntimeError("Kein aktiver Timeshift-Stream")
            if offset % storage.packet:
                raise ValueError("Streamposition muss auf einem TS-Paket liegen")
        # Random token makes every URL distinct so the player never reuses a cached stream.
        token = uuid.uuid4().hex
        return f"http://127.0.0.1:{self.port}/stream/{session_id}/{offset}/{token}"

    # Inputs: request_path.
    # Returns: tuple[HybridStorage, int] | None.
    # Purpose: Map a request path to the attached storage and start offset.
    def _stream_for(self, request_path: str) -> tuple[HybridStorage, int] | None:
        # Path layout: /stream/<12-hex session id>/<byte offset>/<32-hex token>.
        match = re.fullmatch(r"/stream/([0-9a-f]{12})/(\d+)/[0-9a-f]{32}",
                             urlsplit(request_path).path)
        if match is None:
            return None
        session_id, offset = match.groups()
        with self.lock:
            storage = self.storages.get(session_id)
            return None if storage is None else (storage, int(offset))

    # Inputs: none.
    # Returns: None.
    # Purpose: Drop all sessions and shut down the HTTP server and its thread.
    def close(self) -> None:
        with self.lock:
            self.storages.clear()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)
