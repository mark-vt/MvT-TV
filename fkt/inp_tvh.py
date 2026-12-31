"""
inp_tvh.py
----------
Input source: TVHeadend HTTP MPEG-TS stream.

Part of MvT_TV.
"""

from __future__ import annotations

import base64
import threading
import urllib.error
import urllib.request

from fkt.mvt_common import StreamReceiver, tr


# Inputs: url, username, password, login_mode, timeout.
# Returns: the urllib HTTP response of the opened URL.
# Purpose: Open a TVHeadend URL using anonymous, explicit, or fallback login.
def open_tvh_url(url: str, username: str, password: str, login_mode: str,
                 timeout: float = 10):
    """Open a TVHeadend URL using anonymous, explicit, or fallback login."""
    mode = login_mode.strip().lower()
    # Unknown login modes behave like "auto".
    if mode not in ("auto", "on", "off"):
        mode = "auto"

    # Inputs: none.
    # Returns: the urllib HTTP response of the opened URL.
    # Purpose: Open the TVHeadend address while sending the configured user name and password.
    def open_authenticated():
        request = urllib.request.Request(url)
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        request.add_header("Authorization", f"Basic {token}")
        return urllib.request.urlopen(request, timeout=timeout)

    # Fixed modes: always send credentials ("on") or never ("off").
    if mode == "on":
        return open_authenticated()
    if mode == "off":
        return urllib.request.urlopen(url, timeout=timeout)

    # "auto": try anonymously first and retry with credentials only if the server demands login.
    try:
        return urllib.request.urlopen(url, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code not in (401, 403) or not username:
            raise
        exc.close()
        return open_authenticated()


class TvheadendClient(StreamReceiver):
    """Fetch a TVHeadend HTTP MPEG-TS stream and hand it to the consumers."""

    # Inputs: url, username, password, login_mode.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, url: str, username: str, password: str, login_mode: str) -> None:
        super().__init__()
        self.url = url
        self.username = username
        self.password = password
        self.login_mode = login_mode
        self.response = None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    # Inputs: none.
    # Returns: None.
    # Purpose: Open the HTTP stream and start the receive thread.
    def start(self) -> None:
        self.response = open_tvh_url(
            self.url, self.username, self.password, self.login_mode, timeout=10
        )
        # Anything but HTTP 200 (e.g. no free tuner) is reported as an error.
        if self.response.status != 200:
            self.response.close()
            raise RuntimeError(tr("Text0126", status=self.response.status))

        # Inputs: none.
        # Returns: None.
        # Purpose: Read data from the TVHeadend stream and pass it to the consumers.
        def receive() -> None:
            pending = bytearray()
            try:
                while not self.stop_event.is_set():
                    # Take whatever is available (up to 64*1316 bytes); an empty block means end of stream.
                    block = self.response.read1(64 * 1316) if self.response else b""
                    if not block:
                        break
                    pending.extend(block)
                    # Preserve 188-byte MPEG-TS packet boundaries.
                    usable = len(pending) - (len(pending) % 188)
                    if usable:
                        payload = bytes(pending[:usable])
                        del pending[:usable]
                        self._dispatch(payload)
            # Errors after stop() are expected (closed socket); otherwise keep them for describe().
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.error = exc

        self.thread = threading.Thread(target=receive, name="TVHeadend-HTTP", daemon=True)
        self.thread.start()

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop the stream and release its resources.
    def stop(self) -> None:
        # Closing the response unblocks the receive thread's pending read.
        self.stop_event.set()
        if self.response is not None:
            try:
                self.response.close()
            except OSError:
                pass
            self.response = None
        # Wait for the receive thread unless stop() runs inside it.
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
        self.thread = None

    # Inputs: none.
    # Returns: str.
    # Purpose: Short receive statistics for error messages.
    def describe(self) -> str:
        text = tr("Text0127", bytes=self.bytes_received)
        return text + (tr("Text0128", error=self.error) if self.error else "")
