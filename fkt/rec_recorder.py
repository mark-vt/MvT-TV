"""
rec_recorder.py
---------------
Recording: independent recorder of one programme and the dialog that
asks when a running recording shall end.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import TYPE_CHECKING

from fkt.mvt_common import ByteQueue, tr
from fkt.ts_filter import ProgramInfo, TSFilter

if TYPE_CHECKING:
    from fkt.inp_tuner import ReceiverLease
    from MvT_TV import Channel


class Recorder:
    """Independent recording of one programme into a regular TS file.

    The recorder has its own programme filter and writer thread and does not
    depend on the timeshift; switching the viewed channel does not affect it.
    """

    # Inputs: channel, filename.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, channel: Channel, filename: Path) -> None:
        self.channel = channel
        self.filename = filename
        self.file = filename.open("wb")
        self.paused = False
        self.error: str | None = None
        self.lease: ReceiverLease | None = None
        self.ts_filter = TSFilter(self._write, keep_si=True, on_pids=self._pids_found,
                                  flush_bytes=1024 * 1024, flush_interval=1.0)
        self.ts_filter.configure(ProgramInfo(set(channel.pids), channel.service_id))
        self.queue = ByteQueue(64 * 1024 * 1024)
        self.thread = threading.Thread(target=self._run, name="MvT-TV-Recorder", daemon=True)
        self.thread.start()

    # Inputs: data.
    # Returns: None.
    # Purpose: Receive consumer: queue raw TS data without blocking.
    def feed(self, data: bytes) -> None:
        if not self.queue.put(data) and not self.queue.closed:
            self.error = tr("Text0071", bytes=self.queue.overflow_bytes)

    def _run(self) -> None:
        while True:
            data = self.queue.get(timeout=1.0)
            if data is None:
                if self.queue.closed:
                    break
                self.ts_filter.flush()
                continue
            self.ts_filter.feed(data)
        self.ts_filter.stop()

    def _pids_found(self, pids: set[int]) -> None:
        if self.lease is not None:
            self.lease.add_pids(pids)

    def _write(self, block: bytes) -> None:
        if self.paused or self.file.closed:
            return
        try:
            self.file.write(block)
        except OSError as exc:
            self.error = tr("Text0072", error=exc)

    # Inputs: none.
    # Returns: bool.
    # Purpose: Pause or resume writing; returns the new pause state.
    def toggle_pause(self) -> bool:
        self.paused = not self.paused
        return self.paused

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop receiving, write the remaining data and close the file.
    def stop(self) -> None:
        if self.lease is not None:
            self.lease.release()
            self.lease = None
        self.queue.close()
        self.thread.join(timeout=5)
        if not self.file.closed:
            self.file.flush()
            self.file.close()


class RecordingStopDialog(tk.Toplevel):
    """Ask when the running recording shall end (now or after a delay)."""

    # Delays in minutes; 0 = now. Up to 90 they are shown in minutes, then in hours.
    CHOICES = (0, 5, 15, 30, 45, 60, 90, 120, 180, 240, 300, 420, 600, 720)

    # Inputs: parent, channel_name, stop_at.
    # Returns: None.
    # Purpose: Create the dialog; result holds the delay in minutes, "clear" or None.
    def __init__(self, parent: tk.Misc, channel_name: str, stop_at: datetime | None) -> None:
        super().__init__(parent)
        self.title(tr("Text0073"))
        self.resizable(False, False)
        self.result: float | str | None = None
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        text = tr("Text0074", channel=channel_name)
        if stop_at is not None:
            text += "\n" + tr("Text0075", time=f"{stop_at:%H:%M}")
        ttk.Label(frame, text=text).grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 8))
        for i, minutes in enumerate(self.CHOICES):
            row, column = divmod(i, 5)
            if minutes == 0:
                label = tr("Text0076")
            elif minutes <= 90:
                label = tr("Text0077", n=minutes)
            else:
                label = tr("Text0078", n=minutes // 60)
            ttk.Button(frame, text=label, width=8,
                       command=lambda m=minutes: self._choose(m)).grid(
                row=row + 1, column=column, padx=2, pady=2, sticky="ew")
        row = len(self.CHOICES) // 5 + 2
        ttk.Label(frame, text=tr("Text0079")).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.custom_var = tk.StringVar()
        entry = ttk.Entry(frame, textvariable=self.custom_var, width=12)
        entry.grid(row=row, column=3, sticky="ew", pady=(8, 0))
        ttk.Button(frame, text=tr("Text0080"), width=8, command=self._choose_custom).grid(
            row=row, column=4, padx=2, pady=(8, 0), sticky="ew")
        entry.bind("<Return>", lambda _event: self._choose_custom())
        bottom = ttk.Frame(frame)
        bottom.grid(row=row + 1, column=0, columnspan=5, pady=(10, 0))
        if stop_at is not None:
            ttk.Button(bottom, text=tr("Text0081"),
                       command=lambda: self._choose("clear")).pack(side="left", padx=4)
        ttk.Button(bottom, text=tr("Text0082"), command=self.destroy).pack(side="left", padx=4)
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
        if minutes is None:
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
        match = re.fullmatch(r"(\d+):([0-5]?\d)", text)
        if match:
            return int(match.group(1)) * 60 + int(match.group(2))
        match = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)(?:m|min)?)?", text)
        if not match or not any(match.groups()):
            return None
        hours, minutes = match.group(1), match.group(2)
        total = float(hours or 0) * 60 + float(minutes or 0)
        return total if total >= 0 else None
