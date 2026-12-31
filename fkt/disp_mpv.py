"""
disp_mpv.py
-----------
mpv display backend for MvT_TV.

mpv is embedded into a Tk window and controlled through its JSON IPC
interface (Unix domain socket). One persistent IPC connection is used for
commands, replies, observed properties and events; a dedicated reader thread
processes everything mpv sends.

The class offers the same public interface as ``disp_vlc.VlcDisplay`` so the
application can use either player without knowing which one is active.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from fkt.mvt_common import tr

# Properties that are kept up to date through "observe_property".
_OBSERVED = (
    "time-pos", "playback-time", "pause", "duration", "demuxer-cache-time",
    "demuxer-cache-idle", "paused-for-cache", "eof-reached", "demuxer-start-time",
)
# mpv events that are forwarded to the application callback.
_FORWARDED_EVENTS = ("file-loaded", "playback-restart", "seek", "end-file")
# Properties that describe the loaded file (not the player state such as pause).
_FILE_PROPERTIES = tuple(name for name in _OBSERVED if name != "pause")


class MpvDisplay:
    """Control an embedded mpv process through a persistent JSON IPC connection."""

    name = "mpv"
    # The player can seek inside the growing virtual timeshift file.
    supports_timeshift = True

    # Inputs: executable, volume, ipc_path, log.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, executable: str, volume: int, ipc_path: Path,
                 log: Callable[..., None] | None = None) -> None:
        self.executable = executable
        self.volume = max(0, min(100, int(volume)))
        self.ipc_path = Path(ipc_path)
        self.log = log or (lambda *_args, **_kwargs: None)
        self.process: subprocess.Popen[bytes] | None = None
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.reader_thread: threading.Thread | None = None
        self.request_id = 0
        self.pending: dict[int, list] = {}
        self.pending_lock = threading.Lock()
        self.props: dict[str, object] = {}
        self.event_callback: Callable[[str, dict], None] | None = None
        # Adaptive playback speed (keeps a small reserve at the live edge).
        self.adaptive: dict[str, float] | None = None
        self.live = True
        self.current_speed = 1.0
        self.buffer_ahead: float | None = None
        self.speed_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.ctl_reset = threading.Event()
        # True between "loadfile replace" and the "start-file" event of the
        # new input; property values arriving meanwhile belong to the old one.
        self.loading = False

    # ----- process and IPC --------------------------------------------------
    # Inputs: window_id, source, probe_s, adaptive.
    # Returns: None.
    # Purpose: Start mpv embedded in the given window and open the source.
    def start(self, window_id: int, source: str, probe_s: float = 2.0,
              adaptive: dict[str, float] | None = None) -> None:
        self.stop()
        # Reset the per-session state of a previous run.
        self.stop_event.clear()
        self.props.clear()
        self.adaptive = adaptive
        self.live = True
        self.current_speed = adaptive["min"] if adaptive else 1.0
        self.buffer_ahead = None
        self.loading = False
        # Remove a stale socket so _connect only sees the one created by the new mpv.
        try:
            self.ipc_path.unlink()
        except FileNotFoundError:
            pass
        # Read-ahead limit: the configured buffer cap in live mode, else 10 s.
        readahead = adaptive["cap"] if adaptive else 10.0
        # Embedded, input-less mpv with IPC control and fast stream probing.
        cmd = [
            self.executable,
            "--no-terminal",
            "--vo=gpu",
            "--gpu-context=x11egl",
            "--idle=yes",
            # At the end of a finished session the last picture stays visible.
            "--keep-open=yes",
            "--osd-level=1",
            # mpv must never react to keyboard or mouse; the app handles input.
            "--no-input-default-bindings",
            "--input-vo-keyboard=no",
            "--no-input-cursor",
            "--no-osc",
            "--volume=" + str(self.volume),
            "--input-ipc-server=" + str(self.ipc_path),
            f"--wid={window_id}",
            "--cache=yes",
            # time-pos reports the stream PTS, so the position does not depend
            # on the start point of the current (re)opened stream.
            "--rebase-start-time=no",
            f"--demuxer-readahead-secs={readahead:.0f}",
            f"--speed={self.current_speed:.2f}",
            # DVB data streams would otherwise make probing run for the full
            # default analysis time before the picture appears.
            f"--demuxer-lavf-analyzeduration={probe_s:g}",
            f"--demuxer-lavf-probesize={int(probe_s * 3_000_000)}",
            source,
        ]
        self.log("[mpv] " + " ".join(cmd), flush=True)
        self.process = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Once IPC is up, subscribe to the state properties and start the speed control.
        self._connect()
        for number, name in enumerate(_OBSERVED, start=1):
            self.command("observe_property", number, name)
        self.speed_thread = threading.Thread(
            target=self._speed_controller, name="MvT-TV-mpv-speed", daemon=True)
        self.speed_thread.start()

    # Inputs: source.
    # Returns: None.
    # Purpose: Load a new input into the running mpv instance.
    def replace_source(self, source: str) -> None:
        """Replace the current input without restarting the mpv process."""
        if not self.alive() or self.sock is None:
            raise RuntimeError(tr("Text0134", status="mpv ist nicht aktiv"))
        was_paused = self.paused
        # Forget the old file's values and ignore late updates for it until start-file.
        self.loading = True
        for name in _FILE_PROPERTIES:
            self.props.pop(name, None)
        self.buffer_ahead = None
        reply = self._send(["loadfile", source, "replace"], wait=True, timeout=2.0)
        if not isinstance(reply, dict) or reply.get("error") != "success":
            self.loading = False
            raise RuntimeError(f"mpv konnte den Stream nicht wechseln: {reply}")
        # Keep a paused player paused on the new input as well.
        if was_paused:
            self.command("set_property", "pause", True)
            self.props["pause"] = True

    # Inputs: timeout.
    # Returns: None.
    # Purpose: Connect the persistent IPC socket and start the reader thread.
    def _connect(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        # Poll until mpv has created its socket and accepts the connection, or time runs out.
        while time.monotonic() < deadline:
            # mpv exited during startup: report its exit code instead of waiting.
            if self.process is not None and self.process.poll() is not None:
                raise RuntimeError(tr("Text0134", status=self.process.returncode))
            if self.ipc_path.exists():
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.connect(str(self.ipc_path))
                except OSError:
                    sock.close()
                # Connected: keep the socket and process its messages in a reader thread.
                else:
                    self.sock = sock
                    self.reader_thread = threading.Thread(
                        target=self._reader, args=(sock,), name="MvT-TV-mpv-ipc", daemon=True)
                    self.reader_thread.start()
                    return
            time.sleep(0.05)
        # No IPC connection within the timeout: kill mpv and report the failure.
        self.stop()
        raise RuntimeError(tr("Text0135"))

    # Inputs: sock.
    # Returns: None.
    # Purpose: Read replies, property changes and events sent by mpv.
    def _reader(self, sock: socket.socket) -> None:
        pending = b""
        # Receive until the socket is closed or fails (mpv quit or stop() was called).
        while True:
            try:
                chunk = sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            pending += chunk
            # Messages are newline-terminated JSON; keep an incomplete tail for the next chunk.
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                self._handle_message(message)
        # Connection gone: wake all callers still waiting for a reply (they get None).
        with self.pending_lock:
            for slot in self.pending.values():
                slot[0].set()
            self.pending.clear()

    # Inputs: message.
    # Returns: None.
    # Purpose: Dispatch one decoded IPC message from mpv.
    def _handle_message(self, message: dict) -> None:
        request_id = message.get("request_id")
        # Command reply: hand it to the waiting _send call and wake it up.
        if request_id is not None and "event" not in message:
            with self.pending_lock:
                slot = self.pending.pop(request_id, None)
            if slot is not None:
                slot[1] = message
                slot[0].set()
            return
        event = message.get("event")
        # New input started: values of the previous file are now invalid.
        if event == "start-file":
            self.loading = False
            for name in _FILE_PROPERTIES:
                self.props.pop(name, None)
        # Cache observed property values; pass pause/EOF changes on to the app.
        elif event == "property-change":
            name = message.get("name")
            if isinstance(name, str):
                # Late value of the file being replaced: discard it.
                if self.loading and name in _FILE_PROPERTIES:
                    return
                self.props[name] = message.get("data")
                if self.event_callback is not None and name in ("pause", "eof-reached"):
                    self._notify("property-change", message)
        elif event in _FORWARDED_EVENTS:
            self._notify(event, message)

    # Inputs: event, message.
    # Returns: None.
    # Purpose: Forward an mpv event to the application without breaking the reader.
    def _notify(self, event: str, message: dict) -> None:
        callback = self.event_callback
        if callback is None:
            return
        try:
            callback(event, message)
        except Exception as exc:
            self.log(f"[mpv] Ereignis-Callback fehlgeschlagen: {exc}", flush=True)

    # Inputs: args, wait, timeout.
    # Returns: the mpv reply when waiting, otherwise None.
    # Purpose: Send one command over the persistent IPC connection.
    def _send(self, args: list[object], wait: bool = False, timeout: float = 1.0):
        sock = self.sock
        if sock is None:
            return None
        # Allocate a unique request id; register a reply slot [event, reply] before
        # sending so the reader cannot deliver the reply before we wait for it.
        with self.pending_lock:
            self.request_id += 1
            request_id = self.request_id
            slot = [threading.Event(), None]
            if wait:
                self.pending[request_id] = slot
        data = (json.dumps({"command": args, "request_id": request_id}) + "\n").encode("utf-8")
        # Serialise writes so commands from several threads are not interleaved.
        try:
            with self.send_lock:
                sock.sendall(data)
        except OSError:
            with self.pending_lock:
                self.pending.pop(request_id, None)
            return None
        if not wait:
            return None
        # Wait for the reply; on timeout the slot still holds None.
        slot[0].wait(timeout)
        with self.pending_lock:
            self.pending.pop(request_id, None)
        return slot[1]

    # Inputs: *args.
    # Returns: None.
    # Purpose: Send a control command to mpv without waiting for the reply.
    def command(self, *args: object) -> None:
        self._send(list(args))

    # Inputs: name.
    # Returns: the property value or None.
    # Purpose: Ask mpv for the current value of a property.
    def get_property(self, name: str):
        reply = self._send(["get_property", name], wait=True, timeout=0.5)
        if isinstance(reply, dict) and reply.get("error") == "success":
            return reply.get("data")
        return None

    # Inputs: callback.
    # Returns: None.
    # Purpose: Register the function that receives mpv events.
    def set_event_callback(self, callback: Callable[[str, dict], None] | None) -> None:
        self.event_callback = callback

    # Inputs: none.
    # Returns: bool.
    # Purpose: Check whether the mpv process is still running.
    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    # Inputs: none.
    # Returns: None.
    # Purpose: Quit mpv and release the IPC connection.
    def stop(self) -> None:
        # End the speed controller first (unless stop() is called from it).
        self.stop_event.set()
        if self.speed_thread is not None and self.speed_thread is not threading.current_thread():
            self.speed_thread.join(timeout=1)
        self.speed_thread = None
        # Ask mpv to quit via IPC; kill it if it does not exit within 2 s.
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
        # Close the IPC socket; the shutdown makes the blocked reader thread return.
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        if self.reader_thread is not None and self.reader_thread is not threading.current_thread():
            self.reader_thread.join(timeout=1)
        self.reader_thread = None
        # Remove the socket file so it does not linger after mpv has gone.
        try:
            self.ipc_path.unlink()
        except FileNotFoundError:
            pass

    # ----- playback control -------------------------------------------------
    # Inputs: none.
    # Returns: None.
    # Purpose: Pause playback.
    def pause(self) -> None:
        self.props["pause"] = True
        self.command("set_property", "pause", True)

    # Inputs: none.
    # Returns: None.
    # Purpose: Continue playback.
    def resume(self) -> None:
        self.props["pause"] = False
        self.command("set_property", "pause", False)

    # Inputs: none.
    # Returns: bool.
    # Purpose: Pause or resume playback and return the new pause state.
    def toggle_pause(self) -> bool:
        if self.paused:
            self.resume()
        else:
            self.pause()
        return self.paused

    # Inputs: none.
    # Returns: bool.
    # Purpose: Tell whether playback is paused.
    @property
    def paused(self) -> bool:
        return bool(self.props.get("pause"))

    # Inputs: seconds.
    # Returns: None.
    # Purpose: Jump to an absolute position of the mpv timeline.
    def seek_absolute(self, seconds: float) -> None:
        # The buffer reserve changes abruptly on a seek: restart the speed control.
        self.ctl_reset.set()
        self.command("seek", round(float(seconds), 3), "absolute")

    # Inputs: seconds.
    # Returns: None.
    # Purpose: Move playback forward or backward by the given seconds.
    def seek_relative(self, seconds: float) -> None:
        self.ctl_reset.set()
        self.command("seek", round(float(seconds), 3), "relative")

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the stream PTS (seconds) at the current playback position.
    def get_position(self) -> float | None:
        value = self.props.get("time-pos")
        return float(value) if isinstance(value, (int, float)) else None

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the duration currently known to mpv.
    def get_duration(self) -> float | None:
        value = self.props.get("duration")
        return float(value) if isinstance(value, (int, float)) else None

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the timestamp of the newest data read by the demuxer.
    def get_cache_end(self) -> float | None:
        value = self.props.get("demuxer-cache-time")
        return float(value) if isinstance(value, (int, float)) else None

    # Inputs: volume.
    # Returns: None.
    # Purpose: Set the playback volume in percent.
    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, int(volume)))
        self.command("set_property", "volume", self.volume)

    # Inputs: amount.
    # Returns: None.
    # Purpose: Change the volume by a relative amount.
    def add_volume(self, amount: int) -> None:
        self.set_volume(self.volume + amount)

    # Inputs: mode.
    # Returns: None.
    # Purpose: Set the displayed aspect ratio (entry of ASPECT_MODES).
    def set_aspect(self, mode: tuple) -> None:
        self.command("set_property", "video-aspect-override", mode[1])

    # Inputs: live.
    # Returns: None.
    # Purpose: Enable the live-edge speed control (True) or play at normal speed.
    def set_live(self, live: bool) -> None:
        if live and not self.live:
            self.ctl_reset.set()
        self.live = live

    # ----- live-edge speed control ------------------------------------------
    # Keep the reserve near the target by varying the playback speed. Too
    # little reserve: play slower so the buffer grows. Too much: play slightly
    # faster. Changes are smoothed and rate limited so that neither picture
    # nor (pitch-corrected) sound shows abrupt jumps.
    # Inputs: none.
    # Returns: None.
    # Purpose: Make small playback speed changes to stay close to the live edge.
    def _speed_controller(self) -> None:
        step = 0.01
        # Reserve as a fraction of the target; stage -3 = slowest speed,
        # 0 = normal speed, +3 = fastest speed.
        thresholds = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
        hysteresis = 0.04
        stage = -3
        smoothed: float | None = None
        # Re-evaluate every 0.5 s until stop() sets the stop event.
        while not self.stop_event.wait(0.5):
            if not self.alive():
                return
            # After a seek or return to live start again slow with no history.
            if self.ctl_reset.is_set():
                self.ctl_reset.clear()
                stage = -3
                smoothed = None
            # Measure the buffered reserve ahead of playback and smooth it (EMA).
            position = self.get_position()
            end = self.get_cache_end()
            if position is not None and end is not None:
                ahead = max(0.0, end - position)
                smoothed = ahead if smoothed is None else smoothed + 0.25 * (ahead - smoothed)
                self.buffer_ahead = smoothed
            cfg = self.adaptive
            if not cfg or self.paused:
                continue
            # Away from the live edge (timeshift) or without data: aim for normal speed.
            if not self.live or smoothed is None:
                desired = 1.0
            else:
                # Move the stage up or down across the reserve thresholds; the
                # hysteresis keeps it from flapping around a single threshold.
                ratio = smoothed / cfg.get("target", 2.0)
                while stage < 3 and ratio >= thresholds[stage + 3] + hysteresis:
                    stage += 1
                while stage > -3 and ratio < thresholds[stage + 2] - hysteresis:
                    stage -= 1
                # Map the stage linearly onto the configured min..1.0..max speed range.
                if stage < 0:
                    desired = 1.0 - (1.0 - cfg.get("min", 0.97)) * (-stage) / 3.0
                else:
                    desired = 1.0 + (cfg.get("max", 1.03) - 1.0) * stage / 3.0
            # Approach the desired speed by at most one step per cycle.
            new_speed = self.current_speed
            if desired > new_speed + step:
                new_speed += step
            elif desired < new_speed - step:
                new_speed -= step
            else:
                new_speed = desired
            new_speed = round(new_speed, 3)
            # Only send a command to mpv when the speed actually changes.
            if new_speed != self.current_speed:
                self.current_speed = new_speed
                self.command("set_property", "speed", new_speed)


# Inputs: app_name.
# Returns: Path.
# Purpose: Default location of the private mpv IPC socket of this process.
def default_ipc_path(app_name: str) -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime) / f"{app_name}_mpv_{os.getpid()}.sock"
