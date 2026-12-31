"""
ts_session.py
-------------
TimeShift: session life cycle and the manager of the active sessions:
the played session plus sessions that keep recording in the background
(spec chapter 9).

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
from typing import TYPE_CHECKING, Any, Callable

from fkt import mvt_common
from fkt.mvt_common import ByteQueue, tr
from fkt.ts_filter import ProgramInfo, TSFilter, TSIndex
from fkt.ts_storage import HybridStorage, StorageMode, TimeShiftConfig
from fkt.ts_stream import LocalStreamServer

if TYPE_CHECKING:
    from fkt.inp_tuner import ReceiverLease


# Life-cycle states of a session; mostly derived from the storage mode.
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
    """Timeshift session of one programme (spec chapter 9).

    A recording is a session whose history is kept (and exported) instead of
    being released; it may continue in the background while another
    channel is played.
    """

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
    # Receiver lease that feeds this session.
    lease: ReceiverLease | None = field(default=None, repr=False)
    channel_index: int = -1
    # False: short live buffer only (no seeking, no recording).
    timeshift_enabled: bool = True
    # Recording state (owned by the application) or None.
    recording: Any = field(default=None, repr=False)
    # Number of running exports that still read from this session.
    exports: int = 0

    # Inputs: program_info.
    # Returns: None.
    # Purpose: Create storage, index and filter and start the filter thread.
    def start(self, program_info: ProgramInfo) -> None:
        # Build index, hybrid storage and TS filter; the filter writes into the storage.
        assert self.config is not None
        self.state = SessionState.INITIALIZING
        self.index = TSIndex(self.config.index_interval_ms)
        self.storage = HybridStorage(self.config, name=self.session_id)
        self.storage.start()
        self.ts_filter = TSFilter(self._store, index=self.index, on_pids=self._pids_found)
        self.ts_filter.configure(program_info)
        # Receive backlog: a few seconds of a high bit-rate programme.
        self.input_queue = ByteQueue(32 * 1024 ** 2)
        # Filter runs in its own thread so the receive callback never blocks on parsing.
        self.filter_thread = threading.Thread(
            target=self._filter_loop, name="MvT-TV-TSFilter", daemon=True)
        self.filter_thread.start()
        self.refresh()

    # Inputs: data.
    # Returns: None.
    # Purpose: Receive consumer: queue raw TS data without blocking.
    def feed(self, data: bytes) -> None:
        # Queue overflow means data was dropped: report it unless the session is closing.
        queue_ = self.input_queue
        if queue_ is not None and not queue_.put(data) and not queue_.closed and self.storage:
            self.storage.warn(tr("Text0152", bytes=queue_.overflow_bytes))

    # Inputs: none.
    # Returns: None.
    # Purpose: Thread body: move queued receive data through the TS filter until closed.
    def _filter_loop(self) -> None:
        assert self.input_queue is not None and self.ts_filter is not None
        while True:
            # Idle timeout: flush partial filter output; a closed queue ends the loop.
            data = self.input_queue.get(timeout=0.1)
            if data is None:
                if self.input_queue.closed:
                    break
                self.ts_filter.flush()
                continue
            self.ts_filter.feed(data)
        # Drain the filter's remaining buffered data before the thread exits.
        self.ts_filter.stop()

    # Inputs: block.
    # Returns: None.
    # Purpose: Filter output callback: append a filtered block to the storage.
    def _store(self, block: bytes) -> None:
        if self.storage is not None:
            self.storage.put(block)

    # Inputs: pids.
    # Returns: None.
    # Purpose: Forward the PIDs detected by the filter to the session's callback.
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
        # Stopped or stopping sessions keep their last known values.
        if self.storage is None or self.state in (SessionState.STOPPING, SessionState.STOPPED):
            return
        st = self.storage.snapshot()
        self.write_position = st.write_position
        # Split the stored amount into RAM and disk shares depending on the storage phase.
        if st.mode is StorageMode.RAM:
            self.ram_position, self.disk_position = st.write_position, 0
        elif st.mode is StorageMode.COPYING:
            # During the copy, the part not yet copied still lives in RAM.
            self.ram_position = st.transition_position - st.copied_position
            self.disk_position = st.write_position - st.transition_position + st.copied_position
        else:
            self.ram_position = 0
            self.disk_position = st.write_position - st.valid_start
        # Drop index entries for data the disk ring has already released.
        if self.index is not None and st.valid_start:
            self.index.prune(st.valid_start)
        # Map storage mode (or a storage error) to the session state.
        if st.error is not None:
            self.state = SessionState.ERROR
        elif st.mode is StorageMode.RAM:
            self.state = SessionState.RAM_ACTIVE
        elif st.mode is StorageMode.COPYING:
            self.state = SessionState.DISK_TRANSITION
        else:
            self.state = SessionState.DISK_ACTIVE

    # Inputs: none.
    # Returns: None.
    # Purpose: Release the receiver; stored data stays readable.
    def release_source(self) -> None:
        # Take the lease first so a second call cannot release it twice.
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()
        # Closing the queue lets the filter thread finish its remaining data.
        if self.input_queue is not None:
            self.input_queue.close()

    # Inputs: wait.
    # Returns: None.
    # Purpose: End the session: stop filter and writer, free RAM, delete the file.
    def stop(self, wait: bool = False) -> None:
        if self.state is SessionState.STOPPED:
            return
        # Stop the producer first, then wait for the filter before closing the storage.
        self.release_source()
        self.state = SessionState.STOPPING
        if self.input_queue is not None:
            self.input_queue.close()
        if self.filter_thread is not None:
            self.filter_thread.join(timeout=5)
        if self.storage is not None:
            self.storage.close(wait=wait)
        self.state = SessionState.STOPPED


class TimeShiftManager:
    """Owns the local stream server and all active sessions."""

    # Inputs: none.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self) -> None:
        self.stream = LocalStreamServer()
        self.sessions: dict[str, TimeShiftSession] = {}
        self.cleaned_directories: set[Path] = set()

    # Inputs: session, position.
    # Returns: str.
    # Purpose: URL of a selected byte position in a session's stream.
    def stream_url(self, session: TimeShiftSession, position: int) -> str:
        if session.session_id not in self.sessions:
            raise RuntimeError("Kein aktiver Timeshift-Stream")
        return self.stream.source_url(session.session_id, position)

    # Inputs: directory.
    # Returns: None.
    # Purpose: Delete timeshift files left behind by an earlier run.
    def _cleanup_directory(self, directory: Path) -> None:
        # Clean each directory only once per program run.
        if directory in self.cleaned_directories:
            return
        self.cleaned_directories.add(directory)
        stale: list[Path] = []
        # Collect stale files of earlier runs and older timeshift implementations.
        if directory.is_dir():
            stale += directory.glob(f"{mvt_common.APP_NAME}-timeshift-*.ts")
            # Files of the former ffmpeg/HLS timeshift.
            stale += directory.glob("seg*.ts")
            stale += directory.glob("chunk[0-9]*")
            stale += directory.glob(".mvt_cleanup_*")
            stale += [directory / name for name in ("live.m3u8", "live.m3u8.tmp", "tsplay.m3u8")]
            stale += directory.glob("tssnap*.m3u8")
            stale.append(directory / "mpv_native_cache")

        # Inputs: none.
        # Returns: None.
        # Purpose: Delete the collected stale files and directories, ignoring errors.
        def remove() -> None:
            for path in stale:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    try:
                        path.unlink()
                    except OSError:
                        pass

        # Delete in the background so starting the session is not delayed.
        threading.Thread(target=remove, name="MvT-TV-Cleanup", daemon=True).start()

    # Inputs: channel_id, program_info, config, on_pids.
    # Returns: TimeShiftSession.
    # Purpose: Start an additional session; existing sessions keep running.
    def start_session(self, channel_id: str, program_info: ProgramInfo,
                      config: TimeShiftConfig,
                      on_pids: Callable[[set[int]], None] | None = None) -> TimeShiftSession:
        self._cleanup_directory(config.disk_path.parent)
        # Each session gets a unique id and its own disk file next to the configured path.
        session_id = uuid.uuid4().hex[:12]
        config = replace(config, disk_path=config.disk_path.parent / f"{mvt_common.APP_NAME}-timeshift-{session_id}.ts")
        session = TimeShiftSession(
            session_id=session_id, channel_id=channel_id, state=SessionState.STOPPED,
            start_time=time.time(), config=config, on_pids=on_pids,
        )
        # Register the session only after it started, then expose it via the stream server.
        session.start(program_info)
        self.sessions[session_id] = session
        self.stream.attach(session.session_id, session.storage)
        return session

    # Inputs: session, wait.
    # Returns: None.
    # Purpose: End a session and detach its stream source.
    def stop_session(self, session: TimeShiftSession | None, wait: bool = False) -> None:
        if session is None:
            return
        # Unregister and detach first so no new stream readers can reach the session.
        self.sessions.pop(session.session_id, None)
        self.stream.detach(session.session_id)
        session.stop(wait=wait)

    # Inputs: none.
    # Returns: None.
    # Purpose: Program end: remove all timeshift data and stop the stream server.
    def shutdown(self) -> None:
        for session in list(self.sessions.values()):
            self.stop_session(session, wait=True)
        self.stream.close()
