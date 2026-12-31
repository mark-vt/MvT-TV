"""
mvt_common.py
-------------
Shared helpers of the MvT_TV modules: debug output, application paths
and the common base class of all stream receivers.

Part of MvT_TV.
"""

from __future__ import annotations

import collections
import json
import sys
import threading
from pathlib import Path
from typing import Callable

# Set by MvT_TV.py at start-up (they depend on the program name / location).
APP_NAME = "MvT_TV"
LOGO_DIR = Path(__file__).resolve().parent.parent / "logos"

# Console output is only produced when "Debug output on CLI" is enabled.
DEBUG_CLI = False


# Inputs: *args, **kwargs.
# Returns: None.
# Purpose: Print the supplied message when debug output is enabled.
def dprint(*args: object, **kwargs: object) -> None:
    if DEBUG_CLI:
        print(*args, **kwargs)



# ----- user interface texts (language.json) ---------------------------------
# Order of the translations in every entry of language.json.
LANGUAGES = ("Deutsch", "English", "Español", "Français")
# Index into LANGUAGES (0 = German).
LANGUAGE = 0
LANGUAGE_FILE = Path(__file__).resolve().parent.parent / "language.json"
_TEXTS: dict[str, list[str]] = {}


# Inputs: path.
# Returns: None.
# Purpose: Load the texts; keys starting with "#" only group the file.
def load_texts(path: Path | None = None) -> None:
    path = path or LANGUAGE_FILE
    # A missing or broken file leaves the texts empty so tr() returns the raw keys.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[Sprache] {path} nicht lesbar: {exc}", file=sys.stderr, flush=True)
        data = {}
    _TEXTS.clear()
    # Keep only real entries: skip "#" group headers and malformed/empty translation lists.
    _TEXTS.update({key: value for key, value in data.items()
                   if not key.startswith("#") and isinstance(value, list) and value})


# Inputs: number.
# Returns: None.
# Purpose: Select the language by its 1-based number (1 = Deutsch ... 4 = Français).
def set_language(number: object) -> None:
    global LANGUAGE
    # Non-numeric or out-of-range values fall back to German.
    try:
        index = int(str(number).strip()) - 1
    except ValueError:
        index = 0
    LANGUAGE = index if 0 <= index < len(LANGUAGES) else 0


# Inputs: key, **values.
# Returns: str.
# Purpose: Text of the current language (German if missing); unknown keys are returned unchanged.
def tr(key: str, /, **values: object) -> str:
    if not _TEXTS:
        load_texts()
    texts = _TEXTS.get(key)
    if texts is None:
        return key
    # Use the German text (index 0) when the selected translation is missing or empty.
    text = texts[LANGUAGE] if LANGUAGE < len(texts) and texts[LANGUAGE] else texts[0]
    return text.format(**values) if values else text


# ----- display zoom ------------------------------------------------------------
# Allowed range of the user interface zoom factor.
ZOOM_MIN = 0.1
ZOOM_MAX = 3.0
# Zoom factor of the user interface (fonts, icons, logos, list width).
ZOOM = 1.0
# Unzoomed sizes of the standard Tk fonts, taken before the first zoom.
_FONT_BASE: dict[str, int] = {}


# Inputs: value.
# Returns: float.
# Purpose: Read a zoom factor and limit it to the allowed range (default 1.0).
def parse_zoom(value: str) -> float:
    # Accept a decimal comma as well as a decimal point.
    try:
        zoom = float(str(value).replace(",", "."))
    except ValueError:
        return 1.0
    return max(ZOOM_MIN, min(ZOOM_MAX, zoom))


# Inputs: pixels.
# Returns: int.
# Purpose: Scale a pixel size with the zoom factor.
def zoom_px(pixels: float) -> int:
    return max(1, round(pixels * ZOOM))


# Inputs: family, size, *styles.
# Returns: tuple.
# Purpose: Font description whose size follows the zoom factor (sign is kept).
def zoom_font(family: str, size: int, *styles: str) -> tuple:
    # Never round to 0 (Tk default size); negative sizes mean pixels instead of points.
    scaled = round(size * ZOOM) or (1 if size > 0 else -1)
    return (family, scaled, *styles)


# Inputs: root, zoom.
# Returns: None.
# Purpose: Set the zoom factor and resize all standard Tk fonts accordingly.
def apply_zoom(root, zoom: float) -> None:
    global ZOOM
    import tkinter.font as tkfont

    ZOOM = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
    # Rescale the named standard Tk fonts (TkDefaultFont etc.) from their unzoomed base size.
    for name in tkfont.names(root):
        if not name.startswith("Tk"):
            continue
        font = tkfont.nametofont(name, root=root)
        # Capture the original size once so repeated zooming does not compound.
        if name not in _FONT_BASE:
            size = int(font.cget("size")) or int(font.actual("size")) or 10
            _FONT_BASE[name] = size
        base = _FONT_BASE[name]
        font.configure(size=round(base * ZOOM) or (1 if base > 0 else -1))


class StreamReceiver:
    """Common base of all MPEG-TS sources (SAT>IP, TVHeadend, Linux DVB API).

    The received data is distributed to independent consumers (timeshift
    session, recorder, DVB-SI parser). Consumers are called from the receive
    thread and must never block; they only queue the data.
    """

    # Inputs: none.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self) -> None:
        # Consumers are an immutable tuple so the receive thread can iterate without locking.
        self._consumers: tuple[Callable[[bytes], None], ...] = ()
        self._consumer_lock = threading.Lock()
        self.bytes_received = 0
        self.ready_event = threading.Event()
        self.error: Exception | None = None

    # Inputs: consumer.
    # Returns: None.
    # Purpose: Register a function that receives every data block.
    def add_consumer(self, consumer: Callable[[bytes], None]) -> None:
        with self._consumer_lock:
            self._consumers = (*self._consumers, consumer)

    # Inputs: consumer.
    # Returns: None.
    # Purpose: Unregister a data consumer.
    def remove_consumer(self, consumer: Callable[[bytes], None]) -> None:
        with self._consumer_lock:
            self._consumers = tuple(c for c in self._consumers if c != consumer)

    # Inputs: data.
    # Returns: None.
    # Purpose: Hand one received block to all consumers.
    def _dispatch(self, data: bytes) -> None:
        self.bytes_received += len(data)
        self.ready_event.set()
        # A failing consumer must not stop delivery to the others or kill the receive thread.
        for consumer in self._consumers:
            try:
                consumer(data)
            except Exception as exc:
                dprint(f"[Empfang] Verbraucher fehlgeschlagen: {exc}", flush=True)

    # Inputs: pids.
    # Returns: None.
    # Purpose: Request additional PIDs (only the DVB API filters PIDs locally).
    def add_pids(self, pids: set[int]) -> None:
        return

    # Inputs: pids.
    # Returns: None.
    # Purpose: Release PIDs that are no longer needed.
    def remove_pids(self, pids: set[int]) -> None:
        return

    # Inputs: timeout.
    # Returns: bool.
    # Purpose: Wait until stream data arrives or the wait time runs out.
    def wait_ready(self, timeout: float = 15.0) -> bool:
        return self.ready_event.wait(timeout)

    # Inputs: none.
    # Returns: str.
    # Purpose: Short receive statistics for error messages.
    def describe(self) -> str:
        return tr("Text0120", bytes=self.bytes_received)


class ByteQueue:
    """Bounded FIFO of byte blocks. put() never blocks; an overflow is counted
    and reported to the caller instead of silently dropping data."""

    # Inputs: max_bytes.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(1, int(max_bytes))
        self.cond = threading.Condition()
        self.items: collections.deque[bytes] = collections.deque()
        self.size = 0
        # Statistics: highest fill level and number of bytes rejected because the queue was full.
        self.peak = 0
        self.overflow_bytes = 0
        self.closed = False

    # Inputs: data.
    # Returns: bool.
    # Purpose: Queue a block; False if the queue is full or closed.
    def put(self, data: bytes) -> bool:
        with self.cond:
            if self.closed:
                return False
            # Reject the whole block if it would exceed the byte limit and count it as overflow.
            if self.size + len(data) > self.max_bytes:
                self.overflow_bytes += len(data)
                return False
            self.items.append(data)
            self.size += len(data)
            self.peak = max(self.peak, self.size)
            self.cond.notify()
            return True

    # Inputs: timeout.
    # Returns: bytes | None.
    # Purpose: Take the oldest block; None on timeout or when closed and empty.
    def get(self, timeout: float | None = None) -> bytes | None:
        with self.cond:
            # Wait once for data; a close() or timeout wakes us with possibly nothing queued.
            if not self.items and not self.closed:
                self.cond.wait(timeout)
            if not self.items:
                return None
            data = self.items.popleft()
            self.size -= len(data)
            return data

    # Inputs: none.
    # Returns: None.
    # Purpose: Refuse further blocks and wake the consumer.
    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()
