"""
ts_session.py
-------------
TimeShift: session life cycle and the manager that guarantees exactly
one active session (spec chapter 9).

Part of MvT_TV.
"""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from pathlib import Path
from typing import Callable

from fkt import mvt_common
from fkt.mvt_common import ByteQueue, tr
from fkt.ts_filter import ProgramInfo, TSFilter, TSIndex
from fkt.ts_storage import HybridStorage, StorageMode, TimeShiftConfig
from fkt.ts_stream import LocalStreamServer


class SessionState(Enum):
    STOPPED = auto()
    INITIALIZING = auto()
    RAM_ACTIVE = auto()
    DISK_TRANSITION = auto()
    DISK_ACTIVE = auto()
    STOPPING = auto()
    ERROR = auto()


@dataclass
class TimeShiftSession:
    """The single active timeshift session of one programme (spec chapter 9)."""

    session_id: str
    channel_id: str
    state: SessionState
    start_time: float
    write_position: int = 0
    playback_position: int = 0
    ram_position: int = 0
    disk_position: int = 0
    config: TimeShiftConfig | None = field(default=None, repr=False)
    storage: HybridStorage | None = field(default=None, repr=False)
    index: TSIndex | None = field(default=None, repr=False)
    ts_filter: TSFilter | None = field(default=None, repr=False)
    input_queue: ByteQueue | None = field(default=None, repr=False)
    filter_thread: threading.Thread | None = field(default=None, repr=False)
    on_pids: Callable[[set[int]], None] | None = field(default=None, repr=False)

    # Inputs: program_info.
    # Returns: None.
    # Purpose: Create storage, index and filter and start the filter thread.
    def start(self, program_info: ProgramInfo) -> None:
        assert self.config is not None
        self.state = SessionState.INITIALIZING
        self.index = TSIndex(self.config.index_interval_ms)
        self.storage = HybridStorage(self.config, name=self.session_id)
        self.storage.start()
        self.ts_filter = TSFilter(self._store, index=self.index, on_pids=self._pids_found)
        self.ts_filter.configure(program_info)
        # Receive backlog: a few seconds of a high bit-rate programme.
        self.input_queue = ByteQueue(32 * 1024 ** 2)
        self.filter_thread = threading.Thread(
            target=self._filter_loop, name="MvT-TV-TSFilter", daemon=True)
        self.filter_thread.start()
        self.refresh()

    # Inputs: data.
    # Returns: None.
    # Purpose: Receive consumer: queue raw TS data without blocking.
    def feed(self, data: bytes) -> None:
        queue_ = self.input_queue
        if queue_ is not None and not queue_.put(data) and not queue_.closed and self.storage:
            self.storage.warn(tr("Text0152", bytes=queue_.overflow_bytes))

    def _filter_loop(self) -> None:
        assert self.input_queue is not None and self.ts_filter is not None
        while True:
            data = self.input_queue.get(timeout=0.1)
            if data is None:
                if self.input_queue.closed:
                    break
                self.ts_filter.flush()
                continue
            self.ts_filter.feed(data)
        self.ts_filter.stop()

    def _store(self, block: bytes) -> None:
        if self.storage is not None:
            self.storage.put(block)

    def _pids_found(self, pids: set[int]) -> None:
        if self.on_pids is not None:
            self.on_pids(pids)

    # Inputs: min_bytes.
    # Returns: bool.
    # Purpose: True once PAT, PMT and enough data for the player are stored.
    def ready(self, min_bytes: int = 256 * 1024) -> bool:
        if self.ts_filter is None or self.storage is None:
            return False
        # If the programme cannot be determined, the player chooses from the PAT.
        psi_ready = self.ts_filter.pat_seen and (self.ts_filter.pmt_seen or self.ts_filter.pass_all)
        return psi_ready and self.storage.snapshot().published_position >= min_bytes

    # Inputs: none.
    # Returns: None.
    # Purpose: Update state and positions from the storage.
    def refresh(self) -> None:
        if self.storage is None or self.state in (SessionState.STOPPING, SessionState.STOPPED):
            return
        st = self.storage.snapshot()
        self.write_position = st.write_position
        if st.mode is StorageMode.RAM:
            self.ram_position, self.disk_position = st.write_position, 0
        elif st.mode is StorageMode.COPYING:
            self.ram_position = st.transition_position - st.copied_position
            self.disk_position = st.write_position - st.transition_position + st.copied_position
        else:
            self.ram_position = 0
            self.disk_position = min(st.write_position, self.storage.disk_limit)
        if self.index is not None and st.valid_start:
            self.index.prune(st.valid_start)
        if st.error is not None:
            self.state = SessionState.ERROR
        elif st.mode is StorageMode.RAM:
            self.state = SessionState.RAM_ACTIVE
        elif st.mode is StorageMode.COPYING:
            self.state = SessionState.DISK_TRANSITION
        else:
            self.state = SessionState.DISK_ACTIVE

    # Inputs: wait.
    # Returns: None.
    # Purpose: End the session: stop filter and writer, free RAM, delete the file.
    def stop(self, wait: bool = False) -> None:
        if self.state is SessionState.STOPPED:
            return
        self.state = SessionState.STOPPING
        if self.input_queue is not None:
            self.input_queue.close()
        if self.filter_thread is not None:
            self.filter_thread.join(timeout=5)
        if self.storage is not None:
            self.storage.close(wait=wait)
        self.state = SessionState.STOPPED


class TimeShiftManager:
    """Owns the local stream server and exactly one active session."""

    # Inputs: none.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self) -> None:
        self.stream = LocalStreamServer()
        self.session: TimeShiftSession | None = None
        self.cleaned_directories: set[Path] = set()

    # Inputs: none.
    # Returns: str.
    # Purpose: URL of the selected point in the active timeshift stream.
    @property
    def source_url(self) -> str:
        session = self.session
        if session is None:
            raise RuntimeError("Kein aktiver Timeshift-Stream")
        return self.stream.source_url(session.session_id, 0)

    # Inputs: position.
    # Returns: str.
    # Purpose: URL of a selected byte position in the active stream.
    def stream_url(self, position: int) -> str:
        session = self.session
        if session is None:
            raise RuntimeError("Kein aktiver Timeshift-Stream")
        return self.stream.source_url(session.session_id, position)

    # Inputs: directory.
    # Returns: None.
    # Purpose: Delete timeshift files left behind by an earlier run.
    def _cleanup_directory(self, directory: Path) -> None:
        if directory in self.cleaned_directories:
            return
        self.cleaned_directories.add(directory)
        stale: list[Path] = []
        if directory.is_dir():
            stale += directory.glob(f"{mvt_common.APP_NAME}-timeshift-*.ts")
            # Files of the former ffmpeg/HLS timeshift.
            stale += directory.glob("seg*.ts")
            stale += directory.glob("chunk[0-9]*")
            stale += directory.glob(".mvt_cleanup_*")
            stale += [directory / name for name in ("live.m3u8", "live.m3u8.tmp", "tsplay.m3u8")]
            stale += directory.glob("tssnap*.m3u8")
            stale.append(directory / "mpv_native_cache")

        def remove() -> None:
            for path in stale:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    try:
                        path.unlink()
                    except OSError:
                        pass

        threading.Thread(target=remove, name="MvT-TV-Cleanup", daemon=True).start()

    # Inputs: channel_id, program_info, config, on_pids.
    # Returns: TimeShiftSession.
    # Purpose: End the previous session and start a new RAM session.
    def start_session(self, channel_id: str, program_info: ProgramInfo,
                      config: TimeShiftConfig,
                      on_pids: Callable[[set[int]], None] | None = None) -> TimeShiftSession:
        self.stop_session()
        self._cleanup_directory(config.disk_path.parent)
        session_id = uuid.uuid4().hex[:12]
        config = replace(config, disk_path=config.disk_path.parent / f"{mvt_common.APP_NAME}-timeshift-{session_id}.ts")
        session = TimeShiftSession(
            session_id=session_id, channel_id=channel_id, state=SessionState.STOPPED,
            start_time=time.time(), config=config, on_pids=on_pids,
        )
        session.start(program_info)
        self.session = session
        self.stream.attach(session.session_id, session.storage)
        return session

    # Inputs: wait.
    # Returns: None.
    # Purpose: End the active session and detach the stream source.
    def stop_session(self, wait: bool = False) -> None:
        session, self.session = self.session, None
        self.stream.attach(None, None)
        if session is not None:
            session.stop(wait=wait)

    # Inputs: none.
    # Returns: None.
    # Purpose: Program end: remove all timeshift data and stop the stream server.
    def shutdown(self) -> None:
        self.stop_session(wait=True)
        self.stream.close()
