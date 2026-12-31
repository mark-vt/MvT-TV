"""
disp_vlc.py
-----------
VLC display backend for MvT_TV.

VLC is embedded into a Tk window and controlled through its "rc" remote
control interface on a local TCP port. The class offers the same public
interface as ``disp_mpv.MpvDisplay``.

VLC receives the same application-managed local HTTP stream as mpv. Seeking
reopens the stream through VLC's remote-control interface without restarting
the VLC process.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
import time
from typing import Callable

from fkt.mvt_common import tr


# VLC rc volume scale: 256 = 100 % (unity gain), 512 = 200 %.
VLC_VOLUME_PER_PERCENT = 2.56


class VlcDisplay:
    """Control VLC's remote-control interface and embed its video in Tk."""

    name = "vlc"
    supports_timeshift = True

    # Inputs: executable, volume, ipc_path, log.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, executable: str, volume: int, ipc_path: object = None,
                 log: Callable[..., None] | None = None) -> None:
        self.executable = executable
        self.volume = max(0, min(100, int(volume)))
        self.log = log or (lambda *_args, **_kwargs: None)
        self.process: subprocess.Popen[bytes] | None = None
        # Per-process rc port so several instances on one host do not collide.
        self.port = 42120 + (os.getpid() % 10000)
        self.sock: socket.socket | None = None
        self.lock = threading.Lock()
        self.event_callback: Callable[[str, dict], None] | None = None
        self.is_paused = False
        self.position: float | None = None
        # Incremented on every input change; discards answers about the old input.
        self.generation = 0
        self.poll_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        # Interface compatibility with MpvDisplay (no speed control in VLC).
        self.current_speed = 1.0
        self.buffer_ahead: float | None = None
        self.adaptive = None

    # Inputs: window_id, source, probe_s, adaptive.
    # Returns: None.
    # Purpose: Start VLC embedded in the given window and open the source.
    def start(self, window_id: int, source: str, probe_s: float = 2.0,
              adaptive: dict[str, float] | None = None) -> None:
        self.stop()
        # Reset the per-session state of a previous run.
        self.stop_event.clear()
        self.is_paused = False
        self.position = None
        # Embedded VLC without own UI or input handling, controlled via rc over TCP.
        cmd = [self.executable, "--intf=dummy", "--extraintf=rc",
               f"--rc-host=127.0.0.1:{self.port}",
               f"--drawable-xid={window_id}", "--no-video-title-show",
               "--no-keyboard-events", "--no-mouse-events",
               "--file-caching=1000",
               # Volume comes from this program, not from VLC's saved setting.
               "--no-volume-save", source]
        self.log("[vlc] " + " ".join(cmd), flush=True)
        self.process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        # Retry connecting to the rc port for up to 5 s while VLC starts up.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            # VLC exited during startup: report its exit code instead of waiting.
            if self.process.poll() is not None:
                return_code = self.process.returncode
                self.process = None
                raise RuntimeError(tr("Text0136", status=return_code))
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=0.5)
                break
            except OSError:
                time.sleep(0.05)
        # No rc connection within the timeout: kill VLC and report the failure.
        if self.sock is None:
            self.stop()
            raise RuntimeError(tr("Text0137"))
        # VLC 3 has no --volume start option; set it through the rc interface.
        self.set_volume(self.volume)
        # Background thread keeps the playback position up to date.
        self.poll_thread = threading.Thread(target=self._poll, name="MvT-TV-vlc-poll", daemon=True)
        self.poll_thread.start()

    # Inputs: source.
    # Returns: None.
    # Purpose: Load a new input into the running VLC instance.
    def replace_source(self, source: str) -> None:
        """Replace the current playlist input without restarting VLC."""
        if not self.alive() or self.sock is None:
            raise RuntimeError(tr("Text0136", status="VLC ist nicht aktiv"))
        was_paused = self.is_paused
        with self.lock:
            sock = self.sock
            if sock is None:
                raise RuntimeError(tr("Text0136", status="VLC-Verbindung fehlt"))
            # A get_time answer polled before this point belongs to the old input.
            self.generation += 1
            self.position = None
            # Swap the playlist entry: stop, empty the playlist, add the new URL and play.
            try:
                sock.sendall(f"stop\nclear\nadd {source}\nplay\n".encode())
            except OSError as exc:
                raise RuntimeError(tr("Text0136", status=exc)) from exc
        # "play" resumes playback; pause again if the player was paused before.
        if was_paused:
            self.command("pause")
        self.is_paused = was_paused

    # Inputs: none.
    # Returns: None.
    # Purpose: Read the playback position periodically.
    def _poll(self) -> None:
        # Ask VLC for the position every 0.5 s until stop() sets the stop event.
        while not self.stop_event.wait(0.5):
            if not self.alive():
                return
            # Remember the generation so an answer about a replaced input is dropped.
            generation = self.generation
            answer = self._query("get_time")
            with self.lock:
                if answer is not None and generation == self.generation:
                    self.position = float(answer)

    # Inputs: command.
    # Returns: int | None.
    # Purpose: Send an rc command and return the first numeric answer line.
    def _query(self, command: str) -> int | None:
        with self.lock:
            sock = self.sock
            if sock is None:
                return None
            try:
                # Discard unread output (status lines, late answers) so the next
                # numeric line really answers this command.
                sock.settimeout(0.0)
                try:
                    while sock.recv(65536):
                        pass
                except (BlockingIOError, socket.timeout):
                    pass
                sock.settimeout(0.5)
                sock.sendall((command + "\n").encode())
                # Collect output for up to 0.5 s until a line holding only a number
                # (optionally after the "> " prompt) appears.
                data = b""
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    chunk = sock.recv(4096)
                    if not chunk:
                        return None
                    data += chunk
                    match = re.search(rb"(?m)^\s*(?:>\s*)?(-?\d+)\s*$", data)
                    if match:
                        return int(match.group(1))
            except OSError:
                return None
        return None

    # Inputs: *args.
    # Returns: None.
    # Purpose: Send a control command to VLC.
    def command(self, *args: object) -> None:
        with self.lock:
            if self.sock is None:
                return
            try:
                self.sock.sendall((" ".join(map(str, args)) + "\n").encode())
            except OSError:
                pass

    # Inputs: callback.
    # Returns: None.
    # Purpose: Register the function that receives player events.
    def set_event_callback(self, callback: Callable[[str, dict], None] | None) -> None:
        self.event_callback = callback

    # Inputs: none.
    # Returns: bool.
    # Purpose: Check whether the VLC process is still running.
    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    # Inputs: none.
    # Returns: None.
    # Purpose: Quit VLC and release the control connection.
    def stop(self) -> None:
        self.stop_event.set()
        # Ask VLC to quit via rc; kill it if it does not exit within 2 s.
        if self.process is not None:
            self.command("quit")
            try:
                self.process.wait(timeout=2)
            except Exception:
                try:
                    self.process.kill()
                    self.process.wait(timeout=2)
                except Exception:
                    pass
            self.process = None
        # Close the rc connection under the lock so no command or query uses it meanwhile.
        with self.lock:
            if self.sock is not None:
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None
        self.poll_thread = None

    # Inputs: none.
    # Returns: None.
    # Purpose: Pause playback.
    def pause(self) -> None:
        # rc "pause" toggles, so only send it when the state actually changes.
        if not self.is_paused:
            self.command("pause")
            self.is_paused = True

    # Inputs: none.
    # Returns: None.
    # Purpose: Continue playback.
    def resume(self) -> None:
        if self.is_paused:
            self.command("pause")
            self.is_paused = False

    # Inputs: none.
    # Returns: bool.
    # Purpose: Pause or resume playback and return the new pause state.
    def toggle_pause(self) -> bool:
        if self.is_paused:
            self.resume()
        else:
            self.pause()
        return self.is_paused

    # Inputs: none.
    # Returns: bool.
    # Purpose: Tell whether playback is paused.
    @property
    def paused(self) -> bool:
        return self.is_paused

    # Inputs: seconds.
    # Returns: None.
    # Purpose: Jump to an absolute position of the VLC timeline.
    def seek_absolute(self, seconds: float) -> None:
        self.command("seek", str(max(0, int(seconds))))

    # Inputs: seconds.
    # Returns: None.
    # Purpose: Move playback forward or backward by the given seconds.
    def seek_relative(self, seconds: float) -> None:
        # rc has no relative seek: compute the target from the last polled position.
        position = self.get_position()
        if position is not None:
            self.seek_absolute(position + seconds)

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the current playback position in seconds.
    def get_position(self) -> float | None:
        return self.position

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the duration currently known to VLC.
    def get_duration(self) -> float | None:
        length = self._query("get_length")
        return float(length) if length else None

    # Inputs: none.
    # Returns: float | None.
    # Purpose: VLC does not report its read-ahead; unknown.
    def get_cache_end(self) -> float | None:
        return None

    # Inputs: volume.
    # Returns: None.
    # Purpose: Set the playback volume in percent.
    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, int(volume)))
        self.command("volume", str(round(self.volume * VLC_VOLUME_PER_PERCENT)))

    # Inputs: amount.
    # Returns: None.
    # Purpose: Change the volume by a relative amount.
    def add_volume(self, amount: int) -> None:
        self.set_volume(self.volume + amount)

    # Inputs: mode.
    # Returns: None.
    # Purpose: Set the displayed aspect ratio (entry of ASPECT_MODES).
    def set_aspect(self, mode: tuple) -> None:
        self.command("vratio", mode[2])

    # Inputs: live.
    # Returns: None.
    # Purpose: Interface compatibility; VLC has no live-edge speed control.
    def set_live(self, live: bool) -> None:
        return
