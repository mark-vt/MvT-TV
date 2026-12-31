"""
rec_recorder.py
---------------
Recording: a recording is a timeshift session whose history is kept. When
it ends, the recorded range (including the timeshift history that existed
when REC was pressed) is exported to an MP4 file. Also contains the dialog
that sets how long a running recording continues.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable

from fkt.mvt_common import dprint, tr
from fkt.ts_filter import TSIndex
from fkt.ts_storage import HybridStorage


@dataclass
class RecordingState:
    """A running recording of one timeshift session."""

    channel_name: str
    # Oldest stored byte position when REC was pressed (prepended timeshift).
    start_position: int
    started_at: datetime
    # EPG events of the programme service ({"start", "end", "title"}).
    events: list[dict] = field(default_factory=list)
    # Scheduled end (real time) and the Tk timer that ends the recording.
    stop_at: datetime | None = None
    stop_after_id: str | None = None
    # Title from the recording schedule (instead of the EPG title).
    title: str | None = None


# Inputs: text.
# Returns: str.
# Purpose: Replace blanks, non-ASCII and other unsafe characters by "_".
def safe_filename_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", text.strip())


# Inputs: events, when.
# Returns: str | None.
# Purpose: Title of the EPG event running at the given time.
def title_at(events: list[dict], when: datetime) -> str | None:
    # Compare in local time with timezone info, as the EPG event times are timezone-aware.
    when = when.astimezone()
    for event in events:
        if event["start"] <= when < event["end"]:
            return str(event["title"])
    return None


# Inputs: directory, start, channel, title.
# Returns: Path.
# Purpose: YYYY-MM-DD_HH_MM_SS_Sendername_Sendungsname.mp4 (unused name).
def recording_filename(directory: Path, start: datetime, channel: str, title: str | None) -> Path:
    # Name parts: start timestamp, channel and (if known) the programme title.
    parts = [f"{start:%Y-%m-%d_%H_%M_%S}", safe_filename_part(channel)]
    if title:
        parts.append(safe_filename_part(title))
    stem = "_".join(part for part in parts if part)
    path = directory / f"{stem}.mp4"
    # Append _2, _3, ... so an existing recording is never overwritten.
    number = 2
    while path.exists():
        path = directory / f"{stem}_{number}.mp4"
        number += 1
    return path


@dataclass
class ExportJob:
    """Range of a session's storage that is written to a recording file."""

    storage: HybridStorage
    start: int
    end: int
    filename: Path
    ffmpeg: str


# Inputs: index, start_position.
# Returns: tuple[int, datetime | None].
# Purpose: Begin the export at a keyframe and tell the wall time of that point.
def export_start(index: TSIndex | None, start_position: int) -> tuple[int, datetime | None]:
    # Without an index the raw start position is used and the wall time is unknown.
    if index is None:
        return start_position, None
    # Move back to the nearest keyframe so the file starts with a decodable picture.
    keyframe = index.keyframe_from_position(start_position)
    position = keyframe[1] if keyframe is not None else start_position
    entry = index.entry_from_position(position)
    wall = datetime.fromtimestamp(entry.wall) if entry is not None and entry.wall else None
    return position, wall


# Inputs: job, cancelled.
# Returns: Path.
# Purpose: Remux the stored MPEG-TS range into the MP4 file (or a TS file
#          when ffmpeg is missing); runs in a worker thread.
def export_recording(job: ExportJob, cancelled: Callable[[], bool] = lambda: False) -> Path:
    job.filename.parent.mkdir(parents=True, exist_ok=True)
    # Read the stored range in 1 MiB blocks.
    chunk = 1024 * 1024

    # Inputs: none.
    # Returns: generator of bytes.
    # Purpose: Yield the stored data from job.start to job.end; stops early on cancel or missing data.
    def chunks():
        position = job.start
        while position < job.end and not cancelled():
            data = job.storage.read(position, min(chunk, job.end - position), wait=False)
            if not data:
                break
            yield data
            position += len(data)

    # Fallback without ffmpeg: copy the raw MPEG-TS range into a .ts file.
    ffmpeg = shutil.which(job.ffmpeg) or (job.ffmpeg if Path(job.ffmpeg).is_file() else None)
    if ffmpeg is None:
        target = job.filename.with_suffix(".ts")
        dprint(f"[Aufnahme] ffmpeg fehlt – speichere {target.name} als MPEG-TS", flush=True)
        with target.open("wb") as file:
            for data in chunks():
                file.write(data)
        return target

    # Write to a ".part" file first so an incomplete MP4 never carries the final name.
    partial = job.filename.with_name(job.filename.name + ".part")
    # MP4 holds video and audio; DVB subtitles, teletext and data streams are dropped.
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-fflags", "+genpts+discardcorrupt", "-f", "mpegts", "-i", "pipe:0",
           "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-sn", "-dn",
           "-f", "mp4", str(partial)]
    dprint("[Aufnahme] " + " ".join(cmd), flush=True)
    # Feed the TS data to ffmpeg via stdin and collect its stderr in a temporary file.
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=log)
        assert process.stdin is not None
        try:
            for data in chunks():
                process.stdin.write(data)
        # ffmpeg exited early (error); its return code and log are evaluated below.
        except BrokenPipeError:
            pass
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
        returncode = process.wait()
        log.seek(0)
        errors = log.read().decode("utf-8", "replace").strip()
    # On failure or cancel delete the partial file and report ffmpeg's last error line.
    if returncode != 0 or cancelled():
        try:
            partial.unlink()
        except OSError:
            pass
        raise RuntimeError(errors.splitlines()[-1] if errors else f"ffmpeg {returncode}")
    # Success: atomically give the finished file its final name.
    partial.replace(job.filename)
    return job.filename


class RecordingDurationDialog(tk.Toplevel):
    """Ask how long the running recording continues (measured in real time)."""

    # Durations in minutes. Up to 90 they are shown in minutes, then in hours.
    CHOICES = (5, 10, 15, 30, 45, 60, 90, 120, 180, 240, 300, 360, 480, 600, 720)

    # Inputs: parent, channel_name, stop_at.
    # Returns: None.
    # Purpose: Create the dialog; result holds the duration in minutes, "clear" or None.
    def __init__(self, parent: tk.Misc, channel_name: str, stop_at: datetime | None) -> None:
        super().__init__(parent)
        self.title(tr("Text0089"))
        self.resizable(False, False)
        self.result: float | str | None = None
        # Header text: channel name and, if set, the currently scheduled end time.
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        text = tr("Text0090", channel=channel_name)
        if stop_at is not None:
            text += "\n" + tr("Text0075", time=f"{stop_at:%H:%M}")
        ttk.Label(frame, text=text).grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 8))
        # Grid of preset durations, five buttons per row.
        for i, minutes in enumerate(self.CHOICES):
            row, column = divmod(i, 5)
            if minutes <= 90:
                label = tr("Text0077", n=minutes)
            else:
                label = tr("Text0078", n=minutes // 60)
            ttk.Button(frame, text=label, width=8,
                       command=lambda m=minutes: self._choose(m)).grid(
                row=row + 1, column=column, padx=2, pady=2, sticky="ew")
        # Row for a free-form duration entry below the presets.
        row = len(self.CHOICES) // 5 + 2
        ttk.Label(frame, text=tr("Text0079")).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.custom_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=self.custom_var, width=12)
        entry.grid(row=row, column=3, sticky="ew", pady=(8, 0))
        ttk.Button(frame, text=tr("Text0080"), width=8, command=self._choose_custom).grid(
            row=row, column=4, padx=2, pady=(8, 0), sticky="ew")
        entry.bind("<Return>", lambda _event: self._choose_custom())
        # Bottom row: "clear scheduled end" (only if one exists) and cancel.
        bottom = ttk.Frame(frame)
        bottom.grid(row=row + 1, column=0, columnspan=5, pady=(10, 0))
        if stop_at is not None:
            ttk.Button(bottom, text=tr("Text0081"),
                       command=lambda: self._choose("clear")).pack(side="left", padx=4)
        ttk.Button(bottom, text=tr("Text0082"), command=self.destroy).pack(side="left", padx=4)
        # Modal dialog: Escape closes, input focus starts in the custom entry.
        self.bind("<Escape>", lambda _event: self.destroy())
        self.transient(parent)
        self.grab_set()
        entry.focus_set()

    # Inputs: value.
    # Returns: None.
    # Purpose: Store the selection and close the dialog.
    def _choose(self, value: float | str) -> None:
        self.result = value
        self.destroy()

    # Inputs: none.
    # Returns: None.
    # Purpose: Accept the user-defined duration if it can be parsed.
    def _choose_custom(self) -> None:
        minutes = self.parse_minutes(self.custom_var.get())
        if minutes is None or minutes <= 0:
            messagebox.showerror(tr("Text0083"), tr("Text0084"), parent=self)
            return
        self._choose(minutes)

    # Inputs: text.
    # Returns: float | None.
    # Purpose: Convert "75", "1:30", "2h", "1,5h", "45m" or "1h15m" into minutes.
    @staticmethod
    def parse_minutes(text: str) -> float | None:
        text = text.strip().lower().replace(",", ".").replace(" ", "")
        if not text:
            return None
        # "h:mm" notation.
        match = re.fullmatch(r"(\d+):([0-5]?\d)", text)
        if match:
            return int(match.group(1)) * 60 + int(match.group(2))
        # Hours and/or minutes with optional "h"/"m"/"min" units; a bare number means minutes.
        match = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)(?:m|min)?)?", text)
        if not match or not any(match.groups()):
            return None
        hours, minutes = match.group(1), match.group(2)
        total = float(hours or 0) * 60 + float(minutes or 0)
        return total if total >= 0 else None
