"""
ts_storage.py
-------------
TimeShift: HybridStorage - RAM (memfd) phase, one-time copy to disk and
the disk file whose oldest data is released by punching holes (spec
chapters 5, 6 and 13).

Part of MvT_TV.
"""

from __future__ import annotations

import ctypes
import errno
import os
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from pathlib import Path
from typing import Callable

from fkt import mvt_common
from fkt.mvt_common import ByteQueue, dprint, tr
from fkt.ts_filter import TS_PACKET_SIZE, align_to_packets

# Null packet (PID 0x1FFF); used to fill ranges that were already released.
TS_NULL_PACKET = bytes((0x47, 0x1F, 0xFF, 0x10)) + b"\xff" * 184

# fallocate(2) flags: release blocks without changing the file size.
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02
# Released ranges are freed in steps of at least this size.
PUNCH_STEP = 32 * 1024 ** 2
PAGE_SIZE = 4096

try:
    _libc = ctypes.CDLL(None, use_errno=True)
    _fallocate = _libc.fallocate
    _fallocate.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64)
    _fallocate.restype = ctypes.c_int
except (OSError, AttributeError):
    _fallocate = None


# Inputs: fd, offset, length.
# Returns: None.
# Purpose: Release the blocks of a file range; the range then reads as zeros.
def punch_hole(fd: int, offset: int, length: int) -> None:
    if _fallocate is None:
        raise OSError(errno.EOPNOTSUPP, "fallocate")
    if _fallocate(fd, FALLOC_FL_KEEP_SIZE | FALLOC_FL_PUNCH_HOLE, offset, length) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


# Inputs: none.
# Returns: int | None.
# Purpose: Return MemAvailable from /proc/meminfo in bytes.
def mem_available_bytes() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


@dataclass
class TimeShiftConfig:
    """Central timeshift parameters (spec chapter 3)."""

    ram_limit: int = 2 * 1024 ** 3
    disk_path: Path = field(default_factory=lambda: Path.home() / ".cache" / mvt_common.APP_NAME
                            / f"{mvt_common.APP_NAME}-timeshift.ts")
    # Timeshift history kept; older data is released (hole punched).
    disk_limit: int = 16 * 1024 ** 3
    block_size: int = 8 * 1024 ** 2
    transition_queue_size: int = 32
    index_interval_ms: int = 500
    ts_packet_size: int = TS_PACKET_SIZE
    disk_sync_interval: int = 30
    # Keep everything in RAM (no disk phase); used when only a short live
    # buffer without timeshift is wanted.
    ram_only: bool = False

    # Inputs: none.
    # Returns: None.
    # Purpose: Align all limits to whole TS packets.
    def __post_init__(self) -> None:
        self.disk_limit = max(self.ts_packet_size * 1024,
                              align_to_packets(self.disk_limit, self.ts_packet_size))
        if self.ram_only:
            self.ram_limit = align_to_packets(1 << 60, self.ts_packet_size)
        else:
            self.ram_limit = min(align_to_packets(self.ram_limit, self.ts_packet_size), self.disk_limit)
        self.block_size = max(self.ts_packet_size,
                              align_to_packets(self.block_size, self.ts_packet_size))


class StorageMode(Enum):
    RAM = auto()
    COPYING = auto()
    DISK = auto()


@dataclass
class StorageState:
    """Absolute, monotonically increasing byte positions of the stream."""

    mode: StorageMode
    write_position: int = 0
    ram_limit: int = 0
    transition_position: int = 0
    copied_position: int = 0
    published_position: int = 0
    # Oldest position still held; older data was released.
    valid_start: int = 0
    error: str | None = None
    # Non-fatal problems (e.g. data loss through a queue overflow).
    warning: str | None = None


class HybridStorage:
    """Logical byte stream starting at position 0 (spec chapter 5).

    Phase RAM: data lives in a memfd. When ram_limit is reached the storage
    switches once to COPYING: new data is written directly to the disk file
    while a copier thread transfers the RAM range. Afterwards the mode is
    DISK and the RAM is released. Byte position N is stored at file offset
    N. Only the newest ``retention`` bytes are kept: older ranges are
    released by punching holes, so the occupied space stays bounded while
    positions never move. A pin keeps everything from a position on (e.g.
    a running recording or its export). All writes come from the single
    writer thread; the copier writes only the range below
    transition_position.
    """

    # Inputs: config, name.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, config: TimeShiftConfig, name: str = "timeshift") -> None:
        self.config = config
        self.name = name
        self.packet = config.ts_packet_size
        self.disk_limit = config.disk_limit
        self.ram_limit = config.ram_limit
        # None = keep everything.
        self.retention: int | None = config.disk_limit
        self.pin: int | None = None
        self.punched_position = 0
        self.punch_supported = True
        self.state = StorageState(
            mode=StorageMode.RAM if self.ram_limit > 0 else StorageMode.DISK,
            ram_limit=self.ram_limit,
        )
        self.cond = threading.Condition()
        # Serialises disk writes of the writer and the copier thread.
        self.io_lock = threading.Lock()
        self.ram_fd: int | None = None
        self.disk_fd: int | None = None
        self.ram_readers = 0
        self.running = False
        self.closed = False
        self.cancel = threading.Event()
        self.queue = ByteQueue(config.transition_queue_size * config.block_size)
        self.writer_thread: threading.Thread | None = None
        self.copier_thread: threading.Thread | None = None
        self.last_sync = time.monotonic()
        self.on_change: Callable[[], None] | None = None

    # ----- life cycle -------------------------------------------------------
    # Inputs: none.
    # Returns: None.
    # Purpose: Create the RAM (or disk) storage and start the writer thread.
    def start(self) -> None:
        if self.state.mode is StorageMode.RAM:
            self.ram_fd = os.memfd_create(f"{mvt_common.APP_NAME}-{self.name}", os.MFD_CLOEXEC)
        else:
            self.disk_fd = self._open_disk()
        self.running = True
        self.writer_thread = threading.Thread(
            target=self._writer_loop, name="MvT-TV-StorageWriter", daemon=True)
        self.writer_thread.start()

    # Inputs: none.
    # Returns: int.
    # Purpose: Create the regular disk file of this session.
    def _open_disk(self) -> int:
        path = self.config.disk_path
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)

    # Inputs: wait.
    # Returns: None.
    # Purpose: Stop all threads, release RAM and delete the disk file.
    def close(self, wait: bool = True) -> None:
        with self.cond:
            if self.closed:
                return
            self.running = False
            self.cond.notify_all()
        self.cancel.set()
        self.queue.close()
        for thread in (self.writer_thread, self.copier_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=10)
        with self.cond:
            # Active readers finish within one wait period after running=False.
            deadline = time.monotonic() + 5.0
            while self.ram_readers and time.monotonic() < deadline:
                self.cond.wait(0.2)
            self.closed = True
            ram_fd, disk_fd = self.ram_fd, self.disk_fd
            self.ram_fd = self.disk_fd = None
            self.cond.notify_all()

        def release() -> None:
            for fd in (ram_fd, disk_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                self.config.disk_path.unlink()
            except OSError:
                pass

        if wait:
            release()
        else:
            # Closing a large file can take a moment; do not block a channel change.
            threading.Thread(target=release, name="MvT-TV-StorageCleanup", daemon=True).start()

    # ----- writing ----------------------------------------------------------
    # Inputs: data.
    # Returns: bool.
    # Purpose: Hand a block of whole TS packets to the writer thread.
    def put(self, data: bytes) -> bool:
        if len(data) % self.packet:
            raise ValueError(tr("Text0154"))
        if self.queue.put(data):
            return True
        if self.running:
            self.warn(tr("Text0153", bytes=self.queue.overflow_bytes))
        return False

    # Inputs: none.
    # Returns: None.
    # Purpose: Writer thread: the only place that writes new stream data.
    def _writer_loop(self) -> None:
        while True:
            data = self.queue.get(timeout=1.0)
            if data is None:
                if self.queue.closed or not self.running:
                    return
                continue
            if self.state.error is not None:
                continue
            try:
                self._write(data)
                self._punch_released()
            except OSError as exc:
                self.fail(tr("Text0155", error=exc.strerror or exc))
            except ValueError as exc:
                self.fail(str(exc))
            interval = self.config.disk_sync_interval
            if interval > 0 and self.disk_fd is not None and time.monotonic() - self.last_sync >= interval:
                self.last_sync = time.monotonic()
                try:
                    os.fdatasync(self.disk_fd)
                except OSError:
                    pass

    # Inputs: data.
    # Returns: None.
    # Purpose: Store one block according to the current storage mode.
    def _write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            position = self.state.write_position
            if self.state.mode is StorageMode.RAM:
                room = self.ram_limit - position
                chunk = view[:room]
                self._pwrite_all(self.ram_fd, chunk, position)
                self._advance(len(chunk))
                view = view[len(chunk):]
                if self.state.write_position >= self.ram_limit:
                    self._start_transition()
                    if self.state.error is not None:
                        return
            else:
                self._write_disk(view, position)
                self._advance(len(view))
                view = view[len(view):]

    # Inputs: data, position.
    # Returns: None.
    # Purpose: Write at the file offset of an absolute stream position.
    def _write_disk(self, data: memoryview, position: int) -> None:
        self._pwrite_all(self.disk_fd, data, position)

    # Inputs: retention.
    # Returns: None.
    # Purpose: Change how many bytes of history are kept (None = everything).
    def set_retention(self, retention: int | None) -> None:
        with self.cond:
            self.retention = retention
            self._update_valid_start()

    # Inputs: pin.
    # Returns: None.
    # Purpose: Keep all data from this position on (None = no pin).
    def set_pin(self, pin: int | None) -> None:
        with self.cond:
            self.pin = pin
            self._update_valid_start()

    # Inputs: none.
    # Returns: None.
    # Purpose: Advance valid_start according to retention and pin (cond held).
    def _update_valid_start(self) -> None:
        end = self.state.write_position
        start = end - self.retention if self.retention is not None else 0
        if self.pin is not None:
            start = min(start, self.pin)
        start -= start % self.packet
        if start > self.state.valid_start:
            self.state.valid_start = start

    # Inputs: none.
    # Returns: None.
    # Purpose: Writer thread: free the blocks of released history.
    def _punch_released(self) -> None:
        with self.cond:
            target = self.state.valid_start - self.state.valid_start % PAGE_SIZE
            ram_fd, disk_fd = self.ram_fd, self.disk_fd
        if (not self.punch_supported or target <= self.punched_position
                or target - self.punched_position < PUNCH_STEP):
            return
        start, length = self.punched_position, target - self.punched_position
        try:
            with self.io_lock:
                for fd in (ram_fd, disk_fd):
                    if fd is not None:
                        punch_hole(fd, start, length)
        except OSError as exc:
            # Not fatal: the history stays correct, only the space is not freed.
            self.punch_supported = False
            self.warn(tr("Text0162") + f" ({exc.strerror or exc})")
            return
        self.punched_position = target

    # Inputs: fd, data, offset.
    # Returns: None.
    # Purpose: pwrite() until every byte is written.
    @staticmethod
    def _pwrite_all(fd: int | None, data: memoryview, offset: int) -> None:
        if fd is None:
            raise OSError(errno.EBADF, tr("Text0156"))
        done = 0
        while done < len(data):
            written = os.pwrite(fd, data[done:], offset + done)
            if written <= 0:
                raise OSError(errno.EIO, tr("Text0157"))
            done += written

    # Inputs: count.
    # Returns: None.
    # Purpose: Publish newly written data and wake waiting readers.
    def _advance(self, count: int) -> None:
        with self.cond:
            self.state.write_position += count
            self.state.published_position = self.state.write_position
            self._update_valid_start()
            self.cond.notify_all()

    # Inputs: none.
    # Returns: None.
    # Purpose: RAM is full: switch to direct disk writes and start the copy.
    def _start_transition(self) -> None:
        try:
            fd = self._open_disk()
        except OSError as exc:
            self.fail(tr("Text0158", error=exc.strerror or exc))
            return
        with self.cond:
            self.disk_fd = fd
            self.state.transition_position = self.state.write_position
            self.state.copied_position = 0
            self.state.mode = StorageMode.COPYING
            self.cond.notify_all()
        dprint(f"[TimeShift] RAM-Grenze erreicht ({self.ram_limit} Bytes) – Umschaltung auf HDD", flush=True)
        self.copier_thread = threading.Thread(
            target=self._copy_ram, name="MvT-TV-RamCopier", daemon=True)
        self.copier_thread.start()
        self._changed()

    # Inputs: none.
    # Returns: None.
    # Purpose: Copier thread: transfer the RAM range block by block to disk.
    def _copy_ram(self) -> None:
        end = self.state.transition_position
        position = 0
        try:
            while position < end:
                if self.cancel.is_set():
                    return
                count = min(self.config.block_size, end - position)
                data = os.pread(self.ram_fd, count, position)
                if len(data) != count:
                    raise OSError(errno.EIO, tr("Text0159", position=position))
                with self.io_lock:
                    with self.cond:
                        valid_start = self.state.valid_start
                    # Skip what was released meanwhile.
                    skip = max(0, min(count, valid_start - position))
                    if skip < count:
                        self._pwrite_all(self.disk_fd, memoryview(data)[skip:], position + skip)
                position += count
                with self.cond:
                    self.state.copied_position = position
        except OSError as exc:
            self.fail(tr("Text0160", error=exc.strerror or exc))
            return
        with self.cond:
            self.state.mode = StorageMode.DISK
            self.cond.notify_all()
            while self.ram_readers and not self.cancel.is_set():
                self.cond.wait(0.5)
            if self.cancel.is_set():
                return  # close() releases the RAM
            ram_fd, self.ram_fd = self.ram_fd, None
        if ram_fd is not None:
            os.close(ram_fd)
        dprint("[TimeShift] RAM-Kopie abgeschlossen – RAM freigegeben", flush=True)
        self._changed()

    # Inputs: message.
    # Returns: None.
    # Purpose: Enter the defined error state; existing data stays readable.
    def fail(self, message: str) -> None:
        with self.cond:
            if self.state.error is None:
                self.state.error = message
            self.cond.notify_all()
        dprint(f"[TimeShift] FEHLER: {message}", flush=True)
        self._changed()

    # Inputs: message.
    # Returns: None.
    # Purpose: Record a non-fatal problem such as data loss.
    def warn(self, message: str) -> None:
        with self.cond:
            self.state.warning = message
        dprint(f"[TimeShift] Warnung: {message}", flush=True)

    def _changed(self) -> None:
        callback = self.on_change
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    # ----- reading ----------------------------------------------------------
    # Inputs: none.
    # Returns: StorageState.
    # Purpose: Return a consistent copy of the storage state.
    def snapshot(self) -> StorageState:
        with self.cond:
            return replace(self.state)

    # Inputs: offset, size, wait.
    # Returns: bytes.
    # Purpose: Read from any storage area; waits at the live end while running.
    def read(self, offset: int, size: int, wait: bool = True) -> bytes:
        with self.cond:
            while (wait and self.running and not self.closed and self.state.error is None
                   and offset >= self.state.published_position):
                self.cond.wait(1.0)
            if self.closed or offset >= self.state.published_position or size <= 0:
                return b""
            state = replace(self.state)
            use_ram = state.mode is not StorageMode.DISK and self.ram_fd is not None
            if use_ram:
                self.ram_readers += 1
            ram_fd, disk_fd = self.ram_fd, self.disk_fd
        end = min(offset + size, state.published_position)
        result = bytearray()
        try:
            position = offset
            while position < end:
                if position < state.valid_start:
                    count = min(end, state.valid_start) - position
                    result += self._null_fill(position, count)
                elif use_ram and state.mode is StorageMode.RAM:
                    result += self._pread(ram_fd, position, end - position)
                elif use_ram and state.copied_position <= position < state.transition_position:
                    count = min(end, state.transition_position) - position
                    result += self._pread(ram_fd, position, count)
                else:
                    limit = end
                    if use_ram and position < state.copied_position:
                        limit = min(end, state.copied_position)
                    result += self._read_disk(disk_fd, position, limit - position)
                position = offset + len(result)
        finally:
            if use_ram:
                with self.cond:
                    self.ram_readers -= 1
                    self.cond.notify_all()
        with self.cond:
            valid_start = self.state.valid_start
        if offset < valid_start:
            # Part of the range was released while it was being read.
            count = min(len(result), valid_start - offset)
            result[:count] = self._null_fill(offset, count)
        return bytes(result)

    # Inputs: fd, position, count.
    # Returns: bytes.
    # Purpose: pread() exactly count bytes.
    @staticmethod
    def _pread(fd: int | None, position: int, count: int) -> bytes:
        if fd is None:
            raise OSError(errno.EBADF, tr("Text0156"))
        data = os.pread(fd, count, position)
        if len(data) != count:
            raise OSError(errno.EIO, tr("Text0161", position=position))
        return data

    # Inputs: fd, position, count.
    # Returns: bytes.
    # Purpose: Read an absolute stream range from the disk file.
    def _read_disk(self, fd: int | None, position: int, count: int) -> bytes:
        return self._pread(fd, position, count)

    # Inputs: position, count.
    # Returns: bytes.
    # Purpose: TS null packets aligned to the packet grid of the stream.
    def _null_fill(self, position: int, count: int) -> bytes:
        start = position % self.packet
        packets = (start + count + self.packet - 1) // self.packet
        return (TS_NULL_PACKET * packets)[start:start + count]

    # Inputs: none.
    # Returns: int.
    # Purpose: Bytes of stream history currently held.
    def used_bytes(self) -> int:
        with self.cond:
            return self.state.published_position - self.state.valid_start
