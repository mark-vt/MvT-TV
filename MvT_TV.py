#!/usr/bin/env python3
"""
MvT_TV.py
---------
DVB-S/S2 television client for SAT>IP (Kathrein EXIP), TVHeadend or a local
DVB adapter (Linux DVB API).

The program:
  * reads channels from an M3U playlist,
  * receives the MPEG-TS (SAT>IP RTSP/RTP, TVHeadend HTTP or /dev/dvb),
  * filters the selected programme and stores it in the timeshift:
    first in RAM (memfd), then in a disk file whose oldest part is released,
  * streams the selected timeshift position to the player over loopback HTTP,
  * displays the result in an embedded mpv (disp_mpv.py) or VLC (disp_vlc.py),
  * records by keeping the timeshift (including its history) and saves it as MP4,
  * provides keyboard and Tk controls,
  * stores settings and the last volume in an app-named config file.

Requirements:
  - mpv (or VLC)
  - python3-tk
"""

from __future__ import annotations

import configparser
import queue
import threading
import shutil
import sys
import time
from datetime import datetime, timedelta
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import parse_qs, urljoin, urlsplit

from fkt import mvt_common
from fkt.disp_mpv import MpvDisplay, default_ipc_path
from fkt.disp_vlc import VlcDisplay
from fkt.epg_parser import DvbSiParser
from fkt.inp_tuner import ReceiverLease, ThreadedConsumer, TunerManager
from fkt.inp_tvh import open_tvh_url
from fkt.mvt_common import dprint, tr
from fkt.rec_recorder import (ExportJob, RecordingDurationDialog, RecordingState,
                               export_recording, export_start, recording_filename, title_at)
from fkt.rec_schedule import ScheduleEntry, ScheduleWindow, due_recordings, load_schedule, save_schedule
from fkt.ts_filter import PTS_HZ, PTS_WRAP, ProgramInfo
from fkt.ts_session import SessionState, TimeShiftManager, TimeShiftSession
from fkt.ts_storage import TimeShiftConfig, mem_available_bytes
from fkt.win_chlist import ChannelListMixin
from fkt.win_geometry import WindowGeometryMixin, ToolTip
from fkt.win_info import InfoWindowsMixin
from fkt.win_settings import SettingsDialog


# Largest shift of a seek target to reach an I-frame (longest expected GOP).
KEYFRAME_MAX_SHIFT = 10.0

# Resolve script, invocation and symlink paths; a symlinked launcher may
# bring its own configuration and resources.
_SCRIPT_PATH = Path(__file__).absolute()
_INVOCATION_PATH = Path(sys.argv[0]).absolute()
_LINK_PATH = next(
    (path for path in (_INVOCATION_PATH, _SCRIPT_PATH) if path.is_symlink()),
    None,
)
_IS_LINK = _LINK_PATH is not None
_LINK_DIR = _LINK_PATH.parent if _LINK_PATH else _INVOCATION_PATH.parent
_TARGET_PATH = _LINK_PATH.resolve() if _LINK_PATH else _SCRIPT_PATH.resolve()
_TARGET_DIR = _TARGET_PATH.parent

# A symlink may carry its own configuration and assets. Check both the link
# name and the target program name, since links are often kept under a short
# alias while their configuration retains the program's original filename.
_LINK_CFG_NAME = next(
    (name for name in dict.fromkeys((
        _LINK_PATH.stem if _LINK_PATH else _INVOCATION_PATH.stem,
        _TARGET_PATH.stem,
    ))
     if (_LINK_DIR / f"{name}.cfg").is_file()),
    None,
)
# A link with its own .cfg uses that name and folder; otherwise the program's own.
if _IS_LINK and _LINK_CFG_NAME:
    APP_NAME = _LINK_CFG_NAME
    RESOURCE_DIR = _LINK_DIR
else:
    APP_NAME = _TARGET_PATH.stem or _SCRIPT_PATH.stem
    RESOURCE_DIR = _TARGET_DIR

CFG_FILE = RESOURCE_DIR / f"{APP_NAME}.cfg"
# Programmed recordings (rec_schedule.py), next to the configuration file.
SCHEDULE_FILE = RESOURCE_DIR / f"{APP_NAME}_schedule.json"
DEFAULT_M3U = RESOURCE_DIR / f"{APP_NAME}.m3u"
LOGO_DIR = RESOURCE_DIR / "logos"
# Publish app name and logo folder to the shared helper module.
mvt_common.APP_NAME = APP_NAME
mvt_common.LOGO_DIR = LOGO_DIR

# (label, mpv aspect override, VLC "vratio" value)
ASPECT_MODES = (
    ("Text0012", "-1", "default"),
    ("1:1", "1", "1:1"),
    ("5:4", "1.25", "5:4"),
    ("4:3", "1.33333", "4:3"),
    ("16:10", "1.6", "16:10"),
    ("16:9", "1.77778", "16:9"),
    ("2.21:1", "2.21", "221:100"),
    ("2.35:1", "2.35", "235:100"),
    ("2.39:1", "2.39", "239:100"),
)

# Default of every configuration key (stored as strings in the INI file).
DEFAULTS = {
    "m3u_file": str(DEFAULT_M3U),
    "exip_ip": "192.168.0.36",
    "rtsp_port": "554",
    "source_mode": "direct",
    "tvh_ip": "127.0.0.1",
    "tvh_port": "9981",
    "tvh_playlist_path": "/playlist",
    "tvh_username": "",
    "tvh_password": "",
    "tvh_login_mode": "auto",
    "small_jump": "10",
    "big_jump": "60",
    "number_timeout_ms": "2000",
    "timeshift_directory": str(Path.home() / ".cache" / APP_NAME),
    # First timeshift_ram_size_gb of a session stay in RAM (memfd), then disk.
    "timeshift_ram_phase": "true",
    # Timeshift history kept on disk; older data is released.
    "timeshift_size_gb": "16",
    "timeshift_ram_size_gb": "2",
    "dvb_adapters": "auto",
    "lnb_lof_low": "9750",
    "lnb_lof_high": "10600",
    "lnb_switch": "11700",
    "player": "mpv",
    "vlc_path": "vlc",
    "recording_directory": str(Path.home() / "Videos" / APP_NAME),
    # Largest recording in GB (0 = unlimited); beyond it the oldest part is dropped.
    "recording_max_gb": "0",
    # While a recording runs on another channel: timeshift (and a further
    # recording) on the watched channel, or only a short live buffer.
    "rec_parallel_timeshift": "true",
    "ffmpeg_path": "ffmpeg",
    # Programmed recordings start this much earlier and end this much later (minutes).
    "rec_pre_min": "5",
    "rec_post_min": "17",
    # Keyboard shortcuts in Tk key syntax (angle brackets optional).
    "key_start": "Return", "key_stop": "s", "key_pause": "space",
    "key_next": "n", "key_previous": "p", 
    "key_small_back": "Alt-Left",
    "key_small_forward": "Alt-Right", 
    "key_big_back": "Control-Left",
    "key_big_forward": "Control-Right", 
    "key_volume_up": "Up",
    "key_volume_down": "Down", "key_record": "r", "key_fullscreen": "f",
    "key_record_other": "Shift-R", "key_schedule": "A",
    "key_info": "i", "key_live": "l",
    "key_aspect": "a", "key_channel_list": "Control-l",
    # Channel list, tooltip, title refresh and mouse cursor behaviour.
    "list_width": "120", "list_font_size": "12", "list_autoclose": "true",
    "tooltip_s": "3", "title_update_s": "11",
    "cursor_timeout_s": "7",
    "view_start_mode": "1", "last_view_mode": "1",
    "debug_cli": "false", "aspect": "0",
    "logo_bg": "#A0A0A0",
    "zoom": "1.0",
    # 1 = Deutsch, 2 = English, 3 = Español, 4 = Français (see language.json).
    "language": "1",
    # Player settings and adaptive speed that keeps a small reserve behind live.
    "ts_update_s": "13",
    "mpv_path": "mpv",
    "probe_s": "2",
    "adaptive_speed": "true",
    "buffer_target_s": "2",
    "speed_min": "0.97",
    "speed_max": "1.03",
    "volume": "50",
    "volume_step": "5",
    "now_next_timeout": "4",
    "last_channel": "1",
    # Remembered window positions and sizes.
    "window_geometry": "1100x700+100+100",
    "window_anchor": "top-right",
    "window_size": "", "window_margin": "",
    "info_geometry": "",
    "schedule_geometry": "",
    "settings_size": "",
    "window_offset": "0,0",
}


class Config:
    """Configuration wrapper.

    The configuration is deliberately kept in a simple INI file so that it
    can also be edited manually. Values changed in the settings dialog are
    written back immediately when the user presses Save.
    """

    # Inputs: filename.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, filename: Path) -> None:
        self.filename = filename
        self.parser = configparser.ConfigParser()
        self.values = dict(DEFAULTS)
        self.load()

    # Read the configuration and fall back to defaults for missing values.
    # Inputs: none.
    # Returns: None.
    # Purpose: Read settings from the file and fill in any missing values with defaults.
    def load(self) -> None:
        self.parser.read(self.filename, encoding="utf-8")
        section = self.parser[APP_NAME] if APP_NAME in self.parser else {}
        for key, default in DEFAULTS.items():
            self.values[key] = str(section.get(key, default))
        # Migrate the earlier full TVHeadend URL setting to separate host/port fields.
        if "tvh_ip" not in section and section.get("tvh_url"):
            old_url = urlsplit(str(section.get("tvh_url")))
            if old_url.hostname:
                self.values["tvh_ip"] = old_url.hostname
                self.values["tvh_port"] = str(old_url.port or (443 if old_url.scheme == "https" else 9981))

    # Save the current configuration in a compact human-readable INI file.
    # Inputs: none.
    # Returns: None.
    # Purpose: Save the settings selected in the dialog.
    def save(self) -> None:
        self.parser[APP_NAME] = self.values
        with self.filename.open("w", encoding="utf-8") as f:
            self.parser.write(f)

    # Return one configuration value as a string.
    # Inputs: key.
    # Returns: str.
    # Purpose: Return the requested setting from the configuration.
    def get(self, key: str) -> str:
        return self.values.get(key, DEFAULTS[key])

    # Set one configuration value and keep it as a string for ConfigParser.
    # Inputs: key, value.
    # Returns: None.
    # Purpose: Save the supplied value in the configuration.
    def set(self, key: str, value: str) -> None:
        self.values[key] = value


# Inputs: url.
# Returns: set[int].
# Purpose: PIDs requested in a SAT>IP URL (pids=... and addpids=...).
def parse_url_pids(url: str) -> set[int]:
    """PIDs requested in a SAT>IP URL (pids=... and addpids=...)."""
    found: set[int] = set()
    try:
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return found
    # Collect every numeric PID from the comma-separated pids/addpids values.
    for key in ("pids", "addpids"):
        for value in query.get(key, []):
            for part in value.split(","):
                part = part.strip()
                if part.isdigit():
                    found.add(int(part))
    return found


class Channel:
    """One entry from the M3U playlist.

    The URL is retained unchanged wherever possible because SAT>IP URLs can
    contain receiver-specific parameters. The displayed name is taken from
    EXTINF when available.
    """

    # Inputs: name, url.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url
        self.service_id: int | None = None
        self.pids = parse_url_pids(url)


class MvTTV(InfoWindowsMixin, ChannelListMixin, WindowGeometryMixin):
    """Main application coordinating playlist, receivers, timeshift and player."""

    # Inputs: root.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_NAME)
        # Use the first icons folder (link folder, then program folder) holding the icon set.
        icon_dir = next(
            (directory / "icons" for directory in (RESOURCE_DIR, _TARGET_DIR)
             if (directory / "icons" / "icon_512.png").is_file()),
            None,
        )
        self._window_icons: list[tk.PhotoImage] = []
        # Load all icon sizes so the window manager can pick the best one.
        if icon_dir is not None:
            for filename in ("icon__32.png", "icon__64.png", "icon_128.png",
                             "icon_256.png", "icon_512.png"):
                path = icon_dir / filename
                if path.is_file():
                    self._window_icons.append(tk.PhotoImage(file=str(path)))
            if self._window_icons:
                self.root.iconphoto(True, *self._window_icons)

        # Load settings and determine the startup window geometry.
        self.config = Config(CFG_FILE)
        mvt_common.DEBUG_CLI = self.config.get("debug_cli").lower() == "true"
        initial_geometry = self.initial_geometry()
        # Some window managers place the window including the title bar but report
        # the position without it, so the window would sink by one title bar height
        # with every restart. The measured difference is stored and compensated.
        self.window_offset = self.load_window_offset()
        self.intended_geometry = initial_geometry
        self.root.geometry(self.shifted_geometry(initial_geometry, self.window_offset))
        self.channels: list[Channel] = []
        # Resume at the last watched channel (stored 1-based).
        try:
            self.channel_index = max(0, int(self.config.get("last_channel")) - 1)
        except ValueError:
            self.channel_index = 0

        # Receiver pool, live/EPG stream consumers, timeshift manager and player.
        self.tuners = TunerManager(self.config)
        self.live_lease: ReceiverLease | None = None
        self.epg_consumer: ThreadedConsumer | None = None
        self.timeshift: TimeShiftManager | None = None
        self.session: TimeShiftSession | None = None
        self.mpv: MpvDisplay | VlcDisplay | None = None
        # Sessions that keep recording while another channel is played.
        self.background: list[TimeShiftSession] = []
        # Running MP4 exports (thread, job).
        self.exports: list[tuple[threading.Thread, ExportJob]] = []
        self.epg_updates: queue.Queue = queue.Queue()
        # EPG parser and state of the now/next and programme info windows.
        self.dvb = DvbSiParser(self.on_now_next)
        self.now_next_window: tk.Toplevel | None = None
        self.now_next_after_id: str | None = None
        self.now_next_signature: tuple | None = None
        self.now_next_shown_at: float | None = None
        self.info_window: tk.Toplevel | None = None
        self.now_next_pending = False

        # Numeric channel entry, key overlay and playback state.
        self.number_buffer = ""
        self.number_after_id: str | None = None
        self.key_overlay_after_id: str | None = None
        self.running = False
        self.paused = False
        self.live_status_text = tr("Text0003")
        self.buffer_status_after_id: str | None = None
        # "live" or "timeshift" (playing behind the live edge).
        self.view_mode = "live"
        self.adaptive_cfg: dict[str, float] | None = None
        self.pause_started = 0.0
        self.stream_base_pts: float | None = None
        # Player supervision, seek timing and once-only problem reporting.
        self.player_restarts = 0
        self.watch_after_id: str | None = None
        self.no_data_after_id: str | None = None
        self.last_seek = 0.0
        self.reported_problems: set[str] = set()
        self.last_received = -1
        self.last_received_at = 0.0
        self.reported_cc_errors = 0
        # Results of finished exports (from worker threads) and their poll timer.
        self.export_results: queue.Queue = queue.Queue()
        self.export_poll_id: str | None = None
        # Recording schedule: entries, occurrences already started (or covered
        # by a running recording), occurrences waiting for a free stream.
        self.schedule_entries: list[ScheduleEntry] = load_schedule(SCHEDULE_FILE)
        self.schedule_started: set[str] = set()
        self.schedule_waiting: set[str] = set()
        self.schedule_window: ScheduleWindow | None = None
        # Channel list mode: "watch" tunes the channel, "record" records it.
        self.list_purpose = "watch"

        # Channel list panel, window mode, aspect ratio, title.
        self.list_frame: tk.Frame | None = None
        self.channel_listbox: tk.Listbox | None = None
        self.channel_search_entry: tk.Entry | None = None
        self.channel_search_var = tk.StringVar(value="")
        self.channel_list_indices: list[int] = []
        self.channel_search_after_id: str | None = None
        self.window_mode = 1             # 1 window, 2 maximized, 3 true fullscreen
        self.normal_geometry = initial_geometry
        self.title_after_id: str | None = None
        self._overlay_bound = False
        # Restore the saved aspect ratio, clamped to the available modes.
        try:
            self.aspect_index = max(0, min(len(ASPECT_MODES) - 1, int(self.config.get("aspect"))))
        except ValueError:
            self.aspect_index = 0

        # Tk variables bound to the status, channel, aspect and timeshift labels.
        self.status_var = tk.StringVar(value=tr("Text0001"))
        self.channel_var = tk.StringVar(value=tr("Text0002"))
        self.aspect_var = tk.StringVar(value=tr(ASPECT_MODES[self.aspect_index][0]))
        self.ts_var = tk.StringVar(value="")
        self.ts_after_id: str | None = None
        self.source_mode_var = tk.StringVar(value=self.config.get("source_mode"))

        # Apply language and zoom, then re-translate texts created before.
        mvt_common.set_language(self.config.get("language"))
        self.live_status_text = tr("Text0003")
        self.status_var.set(tr("Text0001"))
        self.channel_var.set(tr("Text0002"))
        self.aspect_var.set(tr(ASPECT_MODES[self.aspect_index][0]))
        mvt_common.apply_zoom(self.root, mvt_common.parse_zoom(self.config.get("zoom")))
        # Build the UI, install shortcuts, load channels and start the periodic timers.
        self.build_ui()
        self.bind_keys()
        self.root.after(5000, self._schedule_tick)
        self.load_playlist()
        self.root.after(250, self.process_epg_updates)
        self.restart_title_timer()
        self.restart_ts_timer()
        # Initial window mode: "0" restores the last used mode, otherwise the configured one.
        start_mode = self.config.get("view_start_mode")
        try:
            mode = int(self.config.get("last_view_mode")) if start_mode == "0" else int(start_mode)
        except ValueError:
            mode = 1
        # Maximize/fullscreen after a short delay; a normal window instead calibrates
        # the title bar offset.
        if mode in (2, 3):
            self.root.after(150, lambda: self.set_window_mode(mode))
        else:
            self.root.after(500, self.calibrate_window_position)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # Start the last selected channel automatically after the Tk window
        # has been realized, so mpv has a valid embedding window ID.
        if self.channels:
            self.root.after(200, self.start)

    # Build the main Tkinter window and its controls.
    # Inputs: none.
    # Returns: None.
    # Purpose: Create the main window and its playback controls.
    def build_ui(self) -> None:
        # The middle area holds the video and, on request, the channel list.
        self.middle = tk.Frame(self.root)
        self.middle.pack(fill="both", expand=True, padx=5, pady=5)
        self.video_frame = tk.Frame(
            self.middle, background="black", width=1000, height=560
        )
        self.video_frame.pack(side="left", fill="both", expand=True)
        self.video_frame.pack_propagate(False)

        # Control row below the video with buttons and status display.
        controls = ttk.Frame(self.root, padding=(5, 5))
        controls.pack(fill="x")
        self.controls = controls

        # Button definitions: symbol, callback and ttk style.
        button_style = ttk.Style(self.root)
        self.style_scrollbars(button_style)
        self.volume_buttons: dict[str, ttk.Button] = {}
        buttons = [
            ("▶", self.start, "Icon.TButton"),
            ("●", self.toggle_recording, "Record.Icon.TButton"),
            ("■", self.stop_key, "Stop.Icon.TButton"),
            ("Ⅱ", self.pause, "Icon.TButton"),
            ("P+", self.next_channel, "Icon.TButton"),
            ("P-", self.previous_channel, "Icon.TButton"),
            ("<<", lambda: self.seek(-self.big_jump()), "Icon.TButton"),
            ("<", lambda: self.seek(-self.small_jump()), "Icon.TButton"),
            (">", lambda: self.seek(self.small_jump()), "Icon.TButton"),
            (">>", lambda: self.seek(self.big_jump()), "Icon.TButton"),
            ("█▆▃▁", lambda: self.change_volume(-self.volume_step()), "Icon.TButton"),
            ("▁▃▆█", lambda: self.change_volume(self.volume_step()), "Icon.TButton"),
            ("☰", self.toggle_channel_list, "Icon.TButton"),
            ("⏲", self.open_schedule, "Icon.TButton"),
            ("⚙", self.open_settings, "Icon.TButton"),
        ]

        # Volume buttons get image icons later (apply_zoom_to_controls), so they
        # are created without text and remembered for that.
        for symbol, command, style_name in buttons:
            if symbol in ("█▆▃▁", "▁▃▆█"):
                button = ttk.Button(controls, command=command, style=style_name, width=3)
                self.volume_buttons[symbol] = button
                button.pack(side="left", padx=2)
                self._add_button_tooltip(button, symbol)
                continue
            button = ttk.Button(controls, text=symbol, command=command,
                                style=style_name, width=3)
            button.pack(side="left", padx=2)
            self._add_button_tooltip(button, symbol)
        # Right part of the button row: key display (far right), aspect ratio,
        # and the right-aligned status text next to the buttons.
        self.key_overlay = tk.Label(
            controls, text="", foreground="white", background="#222222",
            padx=8, pady=4,
        )
        self.key_overlay.pack(side="right", padx=(8, 4))
        # Plain dark green text without a frame, same font size as the status text.
        self.aspect_label = ttk.Label(
            controls, textvariable=self.aspect_var, foreground="#006400",
            anchor="center",
        )
        self.aspect_label.pack(side="right", padx=(8, 0))
        ToolTip(self.aspect_label,
                lambda: self.format_keys(("aspect",)), self._tooltip_seconds)
        # Two-line info area: status text on top, timeshift figures below.
        info_area = ttk.Frame(controls)
        info_area.pack(side="right", fill="x", expand=True, padx=(8, 0))
        ttk.Label(info_area, textvariable=self.status_var, anchor="e").pack(fill="x")
        ttk.Label(info_area, textvariable=self.ts_var, anchor="e").pack(fill="x")
        self.apply_zoom_to_controls()

    # Fonts and icons of the control row that do not follow the Tk standard fonts.
    # Inputs: none.
    # Returns: None.
    # Purpose: Resize symbol buttons, key display and volume icons to the zoom factor.
    def apply_zoom_to_controls(self) -> None:
        # Symbol buttons use the default font family at 1.5 times its size.
        default_font = tkfont.nametofont("TkDefaultFont")
        icon_font = (
            default_font.actual("family"),
            max(1, round(abs(int(default_font.actual("size"))) * 1.5)),
            default_font.actual("weight"),
        )
        style = ttk.Style(self.root)
        style.configure("Icon.TButton", font=icon_font)
        style.configure("Record.Icon.TButton", font=icon_font, foreground="#c62828")
        style.configure("Stop.Icon.TButton", font=icon_font, foreground="#000000")
        self.key_overlay.configure(
            font=mvt_common.zoom_font("TkDefaultFont", 10, "bold"),
            padx=mvt_common.zoom_px(8), pady=mvt_common.zoom_px(4),
        )
        # Draw the volume ramps as small images so their size does not depend
        # on font glyph metrics or get clipped by the narrow buttons.
        size = mvt_common.zoom_px(20)
        scale = size / 20
        self.volume_down_icon = tk.PhotoImage(width=size, height=size)
        self.volume_up_icon = tk.PhotoImage(width=size, height=size)
        for image, heights in (
            (self.volume_down_icon, (16, 12, 8, 4)),
            (self.volume_up_icon, (4, 8, 12, 16)),
        ):
            # Four bars of rising or falling height, drawn as filled rectangles.
            for i, height in enumerate(heights):
                left = round((1 + i * 5) * scale)
                right = max(left + 1, round((4 + i * 5) * scale))
                bottom = max(1, round(18 * scale))
                top = min(bottom - 1, round((18 - height) * scale))
                image.put("#222222", to=(left, top, right, bottom))
        self.volume_buttons["█▆▃▁"].configure(image=self.volume_down_icon)
        self.volume_buttons["▁▃▆█"].configure(image=self.volume_up_icon)

    # Make the background (trough) of all scrollbars somewhat darker; the
    # slider keeps its colour.
    # Inputs: style.
    # Returns: None.
    # Purpose: Set the appearance of the application scrollbars.
    def style_scrollbars(self, style: ttk.Style) -> None:
        # Find the theme's trough colour (first style that defines one wins).
        trough = ""
        for name in ("Vertical.TScrollbar", "TScrollbar"):
            trough = style.lookup(name, "troughcolor") or trough
        # Darken it to 82 %; fall back to a fixed grey if Tk cannot parse the colour.
        try:
            red, green, blue = (value / 65535 for value in self.root.winfo_rgb(trough or "#c3c3c3"))
            dark = "#%02x%02x%02x" % tuple(round(255 * c * 0.82) for c in (red, green, blue))
        except (tk.TclError, TypeError, ValueError):
            dark = "#a0a0a0"
        for name in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(name, troughcolor=dark)

    # ----- tooltips -----------------------------------------------------
    # Button symbol -> configured actions whose shortcuts appear in its tooltip.
    _BUTTON_ACTIONS = {
        "▶": ("start",), "●": ("record", "record_other"), "■": ("stop",), "Ⅱ": ("pause",),
        "P+": ("next",), "P-": ("previous",), "<<": ("big_back",),
        "<": ("small_back",), ">": ("small_forward",), ">>": ("big_forward",),
        "█▆▃▁": ("volume_down",), "▁▃▆█": ("volume_up",),
        "☰": ("channel_list",), "⏲": ("schedule",),
    }

    # Inputs: none.
    # Returns: float.
    # Purpose: Return how long the pointer must wait before a tooltip appears.
    def _tooltip_seconds(self) -> float:
        try:
            return float(self.config.get("tooltip_s").replace(",", "."))
        except ValueError:
            return 3.0

    # Inputs: sequence.
    # Returns: str.
    # Purpose: Convert a Tk keyboard shortcut into readable text.
    @staticmethod
    def format_key(sequence: str) -> str:
        names = {"Control": "Ctrl", "Return": "Enter", "space": "Space"}
        # Split "<Control-KeyPress-x>" into its parts and drop the KeyPress marker.
        parts = sequence.strip().strip("<>").split("-")
        if parts and parts[0] == "KeyPress":
            parts = parts[1:]
        shown = []
        # Friendly modifier names, single letters in upper case.
        for part in parts:
            if part in names:
                shown.append(names[part])
            elif len(part) == 1:
                shown.append(part.upper())
            else:
                shown.append(part)
        return "+".join(shown)

    # Inputs: actions.
    # Returns: str.
    # Purpose: Create the keyboard shortcut text shown in the interface.
    def format_keys(self, actions: tuple) -> str:
        keys = [self.format_key(self.config.get("key_" + action))
                for action in actions if self.config.get("key_" + action).strip()]
        return " / ".join(keys)

    # Inputs: button, symbol.
    # Returns: None.
    # Purpose: Attach a keyboard shortcut hint to a button.
    def _add_button_tooltip(self, button: tk.Misc, symbol: str) -> None:
        # The settings key "E" is fixed and not configurable.
        if symbol == "⚙":
            ToolTip(button, lambda: "E", self._tooltip_seconds)
            return
        actions = self._BUTTON_ACTIONS.get(symbol, ())
        ToolTip(button, lambda a=actions: self.format_keys(a), self._tooltip_seconds)

    # Install the requested keyboard shortcuts for navigation, volume and player control.
    # Inputs: none.
    # Returns: None.
    # Purpose: Connect configured keyboard shortcuts to their actions.
    def bind_keys(self) -> None:
        # The key overlay listens to every key press; bind it only once because
        # bind_keys runs again after the settings changed.
        if not self._overlay_bound:
            self.root.bind_all("<KeyPress>", self.show_key_overlay, add="+")
            self._overlay_bound = True
        # Configuration action name -> callback.
        actions = {
            "start": self.start, "stop": self.stop_key, "pause": self.pause,
            "next": self.next_channel, "previous": self.previous_channel,
            "small_back": lambda: self.seek(-self.small_jump()),
            "small_forward": lambda: self.seek(self.small_jump()),
            "big_back": lambda: self.seek(-self.big_jump()),
            "big_forward": lambda: self.seek(self.big_jump()),
            "volume_up": lambda: self.change_volume(self.volume_step()),
            "volume_down": lambda: self.change_volume(-self.volume_step()),
            "record": self.toggle_recording, "fullscreen": self.toggle_fullscreen,
            "record_other": self.choose_recording_channel,
            "schedule": self.open_schedule,
            "info": self.toggle_program_info,
            "live": self.go_live,
            "aspect": self.cycle_aspect,
            "channel_list": self.toggle_channel_list,
        }
        # Bind each configured key; bare names are wrapped in <...>, empty keys stay unbound.
        for action, callback in actions.items():
            key = self.config.get("key_" + action).strip()
            if key:
                sequence = key if key.startswith("<") else f"<{key}>"
                self.root.bind(
                    sequence,
                    lambda event, fn=callback: self.run_key_action(event, fn),
                )
        # The settings dialog is always reachable with e/E, independent of the configuration.
        self.root.bind(
            "<KeyPress-e>",
            lambda event: self.run_key_action(event, self.open_settings),
        )
        self.root.bind(
            "<KeyPress-E>",
            lambda event: self.run_key_action(event, self.open_settings),
        )
        # With the default info key "i", accept the upper-case "I" as well.
        info_key = self.config.get("key_info").strip()
        if info_key.lower() == "i":
            self.root.bind(
                "<KeyPress-I>",
                lambda event: self.run_key_action(event, self.toggle_program_info),
            )
        # Escape undoes the topmost state: number entry, popups, channel list, window mode.
        self.root.bind(
            "<Escape>",
            lambda event: self.run_key_action(event, self.on_escape),
        )

        # Digit keys build a channel number for direct tuning.
        for digit in "0123456789":
            self.root.bind(
                f"<KeyPress-{digit}>",
                lambda event, d=digit: self.run_key_action(
                    event, lambda: self.number_digit(d)
                ),
            )

    # Paint key feedback before a potentially slow action such as channel tuning.
    # Inputs: event, callback.
    # Returns: str.
    # Purpose: Run the selected keyboard action and report whether it was handled.
    def run_key_action(self, event: tk.Event, callback: callable) -> str:
        # Keys typed into the channel search field must not trigger shortcuts.
        if self._channel_search_has_focus():
            return "break"
        # Paint the key now and keep it visible until the (possibly slow) action finished.
        self.show_key_overlay(event, arm_timeout=False)
        self.root.update_idletasks()
        try:
            callback()
        finally:
            self.arm_key_overlay_timeout()
        return "break"

    # Show the last pressed key briefly so slow channel changes are visible to the user.
    # Inputs: event, arm_timeout.
    # Returns: None.
    # Purpose: Show the keyboard shortcut guide on screen.
    def show_key_overlay(self, event: tk.Event, arm_timeout: bool = True) -> None:
        if self._channel_search_has_focus():
            return
        # Readable key name: single letters upper case, "space" spelled out.
        key = event.keysym or event.char or "?"
        if len(key) == 1:
            key = key.upper()
        elif key == "space":
            key = "Space"
        self.key_overlay.configure(text=tr("Text0013", key=key))
        self.key_overlay.update_idletasks()
        if arm_timeout:
            self.arm_key_overlay_timeout()

    # Inputs: none.
    # Returns: bool.
    # Purpose: Return whether typing currently belongs to the channel search field.
    def _channel_search_has_focus(self) -> bool:
        return (
            self.channel_search_entry is not None
            and self.root.focus_get() == self.channel_search_entry
        )

    # Inputs: none.
    # Returns: None.
    # Purpose: Schedule the shortcut guide to close after a delay.
    def arm_key_overlay_timeout(self) -> None:
        if self.key_overlay_after_id is not None:
            self.root.after_cancel(self.key_overlay_after_id)
        self.key_overlay_after_id = self.root.after(2000, self.hide_key_overlay)

    # Inputs: none.
    # Returns: None.
    # Purpose: Hide the keyboard shortcut guide.
    def hide_key_overlay(self) -> None:
        self.key_overlay_after_id = None
        self.key_overlay.configure(text="")

    # Load and parse the configured M3U file into the channel list.
    # Inputs: none.
    # Returns: None.
    # Purpose: Read channel names and stream addresses from the playlist.
    def load_playlist(self) -> None:
        self.channels.clear()
        playlist_url = ""
        # TVHeadend: download the playlist from the server (with optional login).
        if self.config.get("source_mode").lower() == "tvheadend":
            host = self.config.get("tvh_ip").strip()
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"  # Support IPv6 literal addresses.
            base_url = f"http://{host}:{int(self.config.get('tvh_port'))}"
            playlist_url = urljoin(base_url + "/", self.config.get("tvh_playlist_path").strip().lstrip("/"))
            try:
                with open_tvh_url(
                    playlist_url,
                    self.config.get("tvh_username"),
                    self.config.get("tvh_password"),
                    self.config.get("tvh_login_mode"),
                    timeout=10,
                ) as response:
                    lines = response.read().decode("utf-8", errors="replace").splitlines()
            except Exception as exc:
                self.status_var.set(tr("Text0020", error=exc))
                return
        else:
            # Local M3U file; a relative path is resolved against the resource folder.
            filename = Path(self.config.get("m3u_file")).expanduser()
            if not filename.is_absolute():
                filename = RESOURCE_DIR / filename.name
            elif not filename.is_file():
                # The application folder may have been renamed or moved while
                # the config retained its old absolute playlist path.
                relocated = RESOURCE_DIR / filename.name
                if relocated.is_file():
                    filename = relocated
                    self.config.set("m3u_file", str(filename))
                    self.config.save()
            try:
                lines = filename.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as exc:
                self.status_var.set(tr("Text0021", error=exc))
                return

        # Parse the M3U: #EXTINF supplies the name for the following URL line,
        # other directives are ignored.
        pending_name = tr("Text0022")

        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("#EXTINF:"):
                comma = line.find(",")
                if comma >= 0:
                    pending_name = line[comma + 1:].strip() or pending_name
                continue
            if line.startswith("#"):
                continue
            # Stream URL: resolve relative TVHeadend URLs against the playlist URL and
            # reset the name for the next entry.
            if line.lower().startswith(("rtsp://", "http://", "https://")):
                stream_url = urljoin(playlist_url, line) if playlist_url else line
                self.channels.append(Channel(pending_name, stream_url))
                pending_name = tr("Text0022")

        self.status_var.set(tr("Text0023", count=len(self.channels)))

    # Inputs: none.
    # Returns: None.
    # Purpose: Switch between the configured stream sources.
    def change_source_mode(self) -> None:
        mode = self.source_mode_var.get()
        was_running = self.running
        self.stop()
        self.config.set("source_mode", mode)
        self.config.save()
        self.load_playlist()
        self.channel_index = 0
        # Continue playback with the first channel of the new source.
        if was_running and self.channels:
            self.start_channel(0)

    # Return the configured small jump in seconds.
    # Inputs: none.
    # Returns: int.
    # Purpose: Return the number of seconds used for a short seek.
    def small_jump(self) -> int:
        return max(1, int(self.config.get("small_jump")))

    # Return the configured big jump in seconds.
    # Inputs: none.
    # Returns: int.
    # Purpose: Return the number of seconds used for a long seek.
    def big_jump(self) -> int:
        return max(1, int(self.config.get("big_jump")))

    # Return the configured volume change in percent.
    # Inputs: none.
    # Returns: int.
    # Purpose: Use the same volume step for buttons and keyboard shortcuts.
    def volume_step(self) -> int:
        return max(1, min(100, int(self.config.get("volume_step"))))

    # PLAY (spec): no function at the live edge, continue a paused playback
    # at the paused point, jump to live from timeshift, otherwise start the
    # selected channel. A running session (and its timeshift) is never restarted.
    # Inputs: none.
    # Returns: None.
    # Purpose: Start the relevant player, server, timer, or application action.
    def start(self) -> None:
        # Already playing: resume from pause or return to live, never restart the session.
        if self.running and self.mpv is not None:
            if self.paused:
                self.pause()
            elif self._behind_live():
                self.go_live()
            return
        # Try to (re)load the playlist; without channels show a source-specific error.
        if not self.channels:
            self.load_playlist()
        if not self.channels:
            message = (tr("Text0024")
                       if self.config.get("source_mode").lower() == "tvheadend"
                       else tr("Text0025"))
            messagebox.showerror(
                APP_NAME, message
            )
            return

        if self.channel_index < 0:
            self.channel_index = 0

        self.start_channel(self.channel_index)

    # Stop playback of the current channel while keeping the window open.
    # A recording session is not ended: it continues in the background
    # (spec). Channel changes may preserve the player process until its
    # replacement stream is ready.
    # Inputs: wait_cleanup, preserve_player.
    # Returns: None.
    # Purpose: Stop the relevant player or service and release its resources.
    def stop(self, wait_cleanup: bool = False, preserve_player: bool = False) -> None:
        self.running = False
        self.paused = False
        self.view_mode = "live"
        # Cancel the playback watch, no-data and buffer status timers.
        for attribute in ("watch_after_id", "no_data_after_id", "buffer_status_after_id"):
            after_id = getattr(self, attribute)
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
                setattr(self, attribute, None)
        # Close the EPG popups of the old channel.
        self.now_next_pending = False
        self.close_now_next()
        self.close_program_info()

        # Spec 9.3/9.4: player first, then the source, then the session.
        if self.mpv and not preserve_player:
            self.mpv.stop()
            self.mpv = None
        session, self.session = self.session, None
        self.live_lease = None
        # Detach the EPG consumer from the old receiver and stop its thread.
        if self.epg_consumer:
            if session is not None and session.lease is not None:
                session.lease.remove_consumer(self.epg_consumer.feed)
            self.epg_consumer.stop()
            self.epg_consumer = None

        # Stop the old stream readers before dropping their EPG state.
        self.dvb.reset()
        for channel in self.channels:
            channel.service_id = None
        # Discard EPG updates still queued for the old channel.
        while True:
            try:
                self.epg_updates.get_nowait()
            except queue.Empty:
                break

        # A recording session moves to the background; any other session is ended.
        if session is not None:
            if session.recording is not None:
                self.background.append(session)
            else:
                # RAM is freed at once; the disk file is deleted in the
                # background unless the application is closing.
                self._dispose_session(session, wait_cleanup)
        # Reset playback position and problem reporting for the next channel.
        self.stream_base_pts = None
        self.reported_problems.clear()
        self.last_received = -1
        self.reported_cc_errors = 0

        # Status "stopped", noting recordings that still run in the background.
        self.status_var.set(tr("Text0004") + (tr("Text0005") if self._recording_sessions() else ""))
        self.update_title()
        self.ts_var.set("")

    # Inputs: none.
    # Returns: list[TimeShiftSession].
    # Purpose: All sessions with a running recording (played one first).
    def _recording_sessions(self) -> list[TimeShiftSession]:
        sessions = ([self.session] if self.session is not None else []) + self.background
        return [session for session in sessions if session.recording is not None]

    # Inputs: session, wait.
    # Returns: None.
    # Purpose: End a session that is neither played nor recording.
    def _dispose_session(self, session: TimeShiftSession, wait: bool = False) -> None:
        if session in self.background:
            self.background.remove(session)
        if session.exports:
            # The export still reads the data; the session ends with it.
            session.release_source()
            return
        if self.timeshift is not None:
            self.timeshift.stop_session(session, wait=wait)

    # Build the timeshift parameters from the settings.
    # Inputs: limited.
    # Returns: tuple[TimeShiftConfig, str].
    # Purpose: Return the timeshift configuration and a note for the status line.
    def _timeshift_config(self, limited: bool = False) -> tuple[TimeShiftConfig, str]:
        directory = Path(self.config.get("timeshift_directory")).expanduser()
        if limited:
            # Only a short live buffer in RAM: no timeshift while recording.
            return TimeShiftConfig(ram_only=True, disk_limit=64 * 1024 ** 2,
                                   disk_path=directory / f"{APP_NAME}-timeshift.ts"), tr("Text0085")
        # Optional RAM phase: size from the settings, capped below.
        ram_bytes = 0
        note = ""
        if self.config.get("timeshift_ram_phase").lower() == "true":
            ram_bytes = int(float(self.config.get("timeshift_ram_size_gb").replace(",", ".")) * 1024 ** 3)
            available = mem_available_bytes()
            # Never take more than half of the currently available memory.
            if available is not None and ram_bytes > available // 2:
                ram_bytes = available // 2
                note = tr("Text0040", size=self.format_gb(ram_bytes))
        config = TimeShiftConfig(
            ram_limit=ram_bytes,
            disk_path=directory / f"{APP_NAME}-timeshift.ts",
            disk_limit=self._timeshift_bytes(),
        )
        return config, note

    # Inputs: none.
    # Returns: int.
    # Purpose: Configured timeshift history in bytes.
    def _timeshift_bytes(self) -> int:
        return int(float(self.config.get("timeshift_size_gb").replace(",", ".")) * 1024 ** 3)

    # Inputs: session, timeout.
    # Returns: bool.
    # Purpose: Wait until PAT, PMT and the first data of the programme are stored.
    def _wait_session_ready(self, session: TimeShiftSession, timeout: float) -> bool:
        # Poll until the session is playable, the receiver fails or the timeout expires.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # The player time origin is taken from an indexed keyframe. If
            # playback starts before the first keyframe is indexed, using the
            # fallback PTS 0 makes the live lag look like the stream's full
            # MPEG-TS timestamp (often roughly 25 hours).
            if (session.ready() and session.index is not None
                    and session.index.last_keyframe() is not None):
                return True
            receiver = session.lease.receiver if session.lease else None
            if receiver is not None and receiver.error is not None:
                return False
            time.sleep(0.05)
        return False

    # Inputs: session.
    # Returns: str.
    # Purpose: Explain why no playable data was received.
    def _no_data_message(self, session: TimeShiftSession) -> str:
        # Base message depends on the input source.
        source_mode = self.config.get("source_mode").lower()
        if source_mode == "tvheadend":
            message = tr("Text0030")
        elif source_mode == "dvbapi":
            message = tr("Text0031")
        else:
            message = tr("Text0032")
        # Append receiver state and TS filter statistics (PAT/PMT seen, packets) for diagnosis.
        details = []
        if session.lease is not None:
            details.append(session.lease.receiver.describe())
            if session.lease.receiver.error:
                details.append(tr("Text0033", error=session.lease.receiver.error))
        if session.ts_filter is not None:
            ts_filter = session.ts_filter
            details.append(tr("Text0034", pat=tr("Text0035" if ts_filter.pat_seen else "Text0036"),
                              pmt=tr("Text0035" if ts_filter.pmt_seen else "Text0036"),
                              received=ts_filter.packets_in, passed=ts_filter.packets_out))
            if session.storage is not None and session.storage.state.error:
                details.append(session.storage.state.error)
        return message + ("\n\n" + "\n".join(details) if details else "")

    # Inputs: channel, index, limited.
    # Returns: TimeShiftSession, note for the status line.
    # Purpose: Start a session for a channel and wait until it holds playable data.
    def _open_session(self, channel: Channel, index: int,
                      limited: bool = False) -> tuple[TimeShiftSession, str]:
        # Create the timeshift manager lazily on first use.
        if self.timeshift is None:
            self.timeshift = TimeShiftManager()
        ts_config, note = self._timeshift_config(limited)
        # PIDs found later in the PMT are added to the receiver; the holder lets the
        # callback reach the lease that is only acquired afterwards.
        lease_holder: list[ReceiverLease] = []
        session = self.timeshift.start_session(
            channel.name, ProgramInfo(set(channel.pids), channel.service_id), ts_config,
            on_pids=lambda pids: lease_holder[0].add_pids(pids) if lease_holder else None,
        )
        session.channel_index = index
        session.timeshift_enabled = not limited
        # Acquire a receiver and wait for playable data; on failure end the session again.
        try:
            session.lease = self.tuners.acquire(channel, [session.feed])
            lease_holder.append(session.lease)
            if not self._wait_session_ready(session, 15.0):
                raise RuntimeError(self._no_data_message(session))
        except Exception:
            self.timeshift.stop_session(session)
            raise
        return session, note

    # Start a specific M3U channel by zero-based list index (spec 9.3).
    # A recording on the current channel continues if another stream can be
    # opened; otherwise the channel stays. Returning to a channel that is
    # still recording resumes its session at the live edge.
    # Inputs: index.
    # Returns: None.
    # Purpose: Tune the receiver and start playback of the selected channel.
    def start_channel(self, index: int) -> None:
        if not (0 <= index < len(self.channels)):
            return

        channel = self.channels[index]
        if self.running and index == self.channel_index and self.session is not None:
            # Same channel: keep the session and its timeshift buffer.
            self._sync_list_selection()
            return
        # Keep a running player, and note a recording here and a background session of the target.
        t_switch = time.monotonic()
        preserve = self.mpv is not None and self.mpv.alive()
        recording_here = self.session is not None and self.session.recording is not None
        waiting = next((s for s in self.background if self._session_is(s, index)), None)

        try:
            # Fail early if the configured player program is missing.
            player_kind = self.config.get("player").lower()
            player_path = self.config.get("vlc_path" if player_kind == "vlc" else "mpv_path")
            if shutil.which(player_path) is None and not Path(player_path).exists():
                raise RuntimeError(tr("Text0026", player=player_kind, path=player_path))

            # Resume the target's background session, open a second stream so the current
            # recording goes on, or simply switch to a new session.
            if waiting is not None:
                self.stop(preserve_player=preserve)
                self.background.remove(waiting)
                session, storage_note = waiting, ""
            elif recording_here:
                # The recording must go on: a further stream is required.
                try:
                    session, storage_note = self._open_session(
                        channel, index, limited=self._parallel_limited())
                except Exception as exc:
                    messagebox.showwarning(tr("Text0086"), tr("Text0087", error=exc), parent=self.root)
                    return
                self.stop(preserve_player=preserve)
            else:
                self.stop(preserve_player=preserve)
                session, storage_note = self._open_session(
                    channel, index, limited=self._parallel_limited())
            dprint(f"[Start] Programm-TS bereit nach {time.monotonic() - t_switch:.1f} s", flush=True)
            self._play_session(session, storage_note, t_switch)
        except Exception as exc:
            self.stop()
            # Show the failure with a source-specific title.
            titles = {"tvheadend": "Text0027", "dvbapi": "Text0028"}
            title = tr(titles.get(self.config.get("source_mode").lower(), "Text0029"))
            messagebox.showerror(title, str(exc), parent=self.root)

    # Inputs: none.
    # Returns: bool.
    # Purpose: True if a new played channel only gets a short live buffer
    #          because another channel is being recorded (setting).
    def _parallel_limited(self) -> bool:
        return (bool(self._recording_sessions())
                and self.config.get("rec_parallel_timeshift").lower() != "true")

    # Inputs: session, storage_note, t_switch.
    # Returns: None.
    # Purpose: Make a ready session the played one and start the player at live.
    def _play_session(self, session: TimeShiftSession, storage_note: str, t_switch: float) -> None:
        index = session.channel_index
        channel = self.channels[index]
        player_kind = self.config.get("player").lower()
        # Make the session the played one and feed its stream to the EPG parser.
        self.session = session
        self.live_lease = session.lease
        self.epg_consumer = ThreadedConsumer(self.dvb.feed, "MvT-TV-EPG")
        if session.lease is not None:
            session.lease.add_consumer(self.epg_consumer.feed)

        # The player starts at once, slightly slowed down, and builds a
        # small reserve behind the live edge while playing.
        adaptive_cfg: dict[str, float] | None = None
        if player_kind != "vlc" and self.config.get("adaptive_speed").lower() == "true":
            try:
                adaptive_cfg = {
                    "target": max(1.0, min(9.0, float(self.config.get("buffer_target_s").replace(",", ".")))),
                    "min": max(0.5, min(1.0, float(self.config.get("speed_min").replace(",", ".")))),
                    "max": max(1.0, min(1.5, float(self.config.get("speed_max").replace(",", ".")))),
                }
                # mpv read-ahead: always clearly above the target reserve.
                adaptive_cfg["cap"] = max(10.0, adaptive_cfg["target"] + 6.0)
            except ValueError:
                adaptive_cfg = None
        # Start (or reuse) the player at the live edge.
        self.adaptive_cfg = adaptive_cfg
        self.player_restarts = 0
        self._start_player()

        dprint(f"[Start] Player gestartet nach {time.monotonic() - t_switch:.1f} s", flush=True)
        # Remember the channel and update the labels and status.
        self.channel_index = index
        self.config.set("last_channel", str(index + 1))
        self.channel_var.set(
            f"{index + 1}: {channel.name}"
        )
        self.live_status_text = tr("Text0003") + storage_note
        self.status_var.set(self.live_status_text)
        dprint(f"[{APP_NAME}] channel {index + 1}: {channel.name}", flush=True)
        # Mark playback active and refresh title and timeshift figures.
        self.running = True
        self.view_mode = "live"
        self.paused = False
        self.update_title()
        self.update_ts_info()
        # Debug mode: log a service diagnosis once the stream has settled.
        if mvt_common.DEBUG_CLI:
            self.root.after(12000, lambda i=index: self._diagnose_service(i))
        self.apply_aspect_soon()
        self._sync_list_selection()
        if self.title_interval() > 0:
            # EPG data usually arrives a few seconds after tuning.
            self.root.after(4000, self.update_title)
        # Start supervision and buffer status timers; show now/next shortly after tuning.
        self.watch_after_id = self.root.after(1000, self._playback_watch)
        if adaptive_cfg:
            self.buffer_status_after_id = self.root.after(1000, self._update_buffer_status)
        self.now_next_pending = True
        self.root.after(1500, self.show_now_next)

    # Start the player on the local timeshift stream.
    # Inputs: none.
    # Returns: None.
    # Purpose: Create the configured display backend and open the timeshift source.
    def _start_player(self) -> None:
        assert self.timeshift is not None and self.session is not None
        player_kind = self.config.get("player").lower()
        player_path = self.config.get("vlc_path" if player_kind == "vlc" else "mpv_path")
        # Start at the keyframe one live margin behind the newest indexed keyframe.
        index = self.session.index
        latest = index.last_keyframe() if index is not None else None
        start = (
            index.keyframe_entry(latest[0] - self._live_margin(), after=True)
            if index is not None and latest is not None else None
        )
        # If the target lies after the newest indexed I-frame, start at that
        # newest frame. Falling back to the oldest frame can start far behind
        # live, especially just after tuning.
        start = start or latest or (index.first_keyframe() if index is not None else None) or (0.0, 0)
        source = self.timeshift.stream_url(self.session, start[1])
        self.stream_base_pts = start[0]
        # A running player only switches its source; otherwise create a new player of
        # the configured kind embedded in the video frame.
        if self.mpv is not None and self.mpv.alive():
            self.mpv.replace_source(source)
            self.mpv.resume()
        else:
            if self.mpv is not None:
                self.mpv.stop()
            player_class = VlcDisplay if player_kind == "vlc" else MpvDisplay
            self.mpv = player_class(player_path, int(self.config.get("volume")),
                                    default_ipc_path(APP_NAME), log=dprint)
            self.mpv.set_event_callback(
                lambda event, _message: dprint(
                    f"[{self.mpv.name if self.mpv else '?'}] {event}", flush=True,
                )
            )
            self.video_frame.update_idletasks()
            self.mpv.start(
                self.video_frame.winfo_id(), source,
                probe_s=float(self.config.get("probe_s").replace(",", ".") or 2),
                adaptive=self.adaptive_cfg,
            )
        self.last_seek = time.monotonic()

    # Show buffer reserve and playback speed in the status line while live.
    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the on-screen message showing the live reserve.
    def _update_buffer_status(self) -> None:
        self.buffer_status_after_id = None
        if not self.running or not isinstance(self.mpv, MpvDisplay) or not self.mpv.adaptive:
            return
        # Only at live, and only while the status line shows the live text (no message).
        if (not self.paused and self.view_mode == "live" and self.mpv.buffer_ahead is not None
                and self.status_var.get().startswith(self.live_status_text)):
            self.status_var.set(tr(
                "Text0041", live=self.live_status_text,
                buffer=f"{self.mpv.buffer_ahead:.1f}", speed=f"{self.mpv.current_speed:.2f}",
            ))
        self.buffer_status_after_id = self.root.after(1000, self._update_buffer_status)

    # ----- playback position relative to the live edge ----------------------
    # Inputs: none.
    # Returns: float.
    # Purpose: Reserve behind the live edge that "Live" playback keeps.
    def _live_margin(self) -> float:
        if self.adaptive_cfg:
            return self.adaptive_cfg["target"]
        return 2.0

    # VLC reports whole seconds and keeps about 2-5 s of its own cache behind
    # the newest data, so it needs a wider band before it counts as timeshift.
    # Inputs: none.
    # Returns: float.
    # Purpose: Distance to the live edge above which playback counts as timeshift.
    def _live_threshold(self) -> float:
        if isinstance(self.mpv, VlcDisplay):
            return max(8.0, self._live_margin() + 6.0)
        return max(5.0, self._live_margin() + 3.0)

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Absolute PTS at the current playback point.
    def _playback_position(self) -> float | None:
        player = self.mpv
        if player is None:
            return None
        position = player.get_position()
        base = self.stream_base_pts
        if position is None:
            # The (re)opened stream has not started yet: it starts at the
            # selected keyframe.
            return base
        if isinstance(player, VlcDisplay):
            # VLC counts seconds from the start of the current input.
            return None if base is None else base + position
        # mpv reports the stream PTS; align its 33 bit wrap to the index time line.
        reference = self._live_position()
        if reference is None:
            reference = base
        if reference is not None:
            wrap_seconds = PTS_WRAP / PTS_HZ
            position += round((reference - position) / wrap_seconds) * wrap_seconds
        return position

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Most recent indexed PTS, projected to the current live edge.
    def _live_position(self) -> float | None:
        session = self.session
        if session is None or session.index is None:
            return None
        # Drop index entries whose data the storage has already released.
        index = session.index
        if session.storage is not None:
            index.prune(session.storage.snapshot().valid_start)
        last = index.last()
        if last is None:
            return None
        # Newest packet PTS, unwrapped relative to the newest keyframe; without a PTS
        # fall back to that keyframe.
        latest_keyframe = index.last_keyframe()
        if last.pts is None:
            return None if latest_keyframe is None else latest_keyframe[0]
        pts = last.pts / PTS_HZ
        if latest_keyframe is not None:
            wrap_seconds = PTS_WRAP / PTS_HZ
            pts += round((latest_keyframe[0] - pts) / wrap_seconds) * wrap_seconds
        # Extrapolate by the time since that packet arrived (at most 1 s).
        return pts + min(1.0, max(0.0, time.time() - last.wall))

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Oldest keyframe PTS still held by the timeshift.
    def _oldest_position(self) -> float | None:
        session = self.session
        if session is None or session.index is None:
            return None
        if session.storage is not None:
            session.index.prune(session.storage.snapshot().valid_start)
        first = session.index.first_keyframe()
        return None if first is None else first[0]

    # Inputs: target, not_before.
    # Returns: tuple[float, int] | None.
    # Purpose: Select the indexed I-frame and byte position for a stream seek.
    def _keyframe_target(self, target: float,
                         not_before: float | None = None) -> tuple[float, int] | None:
        session = self.session
        if session is None or session.index is None:
            return None
        if session.storage is not None:
            session.index.prune(session.storage.snapshot().valid_start)
        # Prefer the keyframe at/before the target; a forward seek must land after
        # the current position.
        keyframe = session.index.keyframe_entry(target)
        if keyframe is None or (not_before is not None and keyframe[0] <= not_before):
            keyframe = session.index.keyframe_entry(target, after=True)
        # No keyframe close enough to the target: do not seek.
        if keyframe is None or abs(keyframe[0] - target) > KEYFRAME_MAX_SHIFT:
            return None
        dprint(f"[Seek] Ziel {target:.3f} s -> I-Frame {keyframe[0]:.3f} s", flush=True)
        return keyframe

    # Inputs: keyframe.
    # Returns: bool.
    # Purpose: Reopen the local stream at an indexed position without restarting the player.
    def _set_stream_position(self, keyframe: tuple[float, int]) -> bool:
        if self.mpv is None or self.timeshift is None:
            return False
        # Reopen the loopback stream at the keyframe's byte offset.
        try:
            source = self.timeshift.stream_url(self.session, keyframe[1])
            self.mpv.replace_source(source)
        except (RuntimeError, ValueError) as exc:
            dprint(f"[Seek] Streamwechsel fehlgeschlagen: {exc}", flush=True)
            self.status_var.set(str(exc))
            return False
        self.stream_base_pts = keyframe[0]
        self.last_seek = time.monotonic()
        return True

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Seconds between playback and the live edge.
    def _lag(self) -> float | None:
        live, position = self._live_position(), self._playback_position()
        if live is None or position is None:
            return None
        return max(0.0, live - position)

    # Inputs: none.
    # Returns: str.
    # Purpose: Status text while playing behind the live edge.
    def _timeshift_status(self) -> str:
        lag = self._lag()
        if lag is None:
            return tr("Text0042")
        return tr("Text0043", seconds=f"{lag:.0f}")

    # Inputs: none.
    # Returns: bool.
    # Purpose: True while playback runs (or would run) clearly behind the live edge.
    def _behind_live(self) -> bool:
        if self.view_mode == "timeshift":
            return True
        lag = self._lag()
        return lag is not None and lag > self._live_threshold()

    # Spec 14: a player that ended unexpectedly is restarted at the live edge.
    # Inputs: none.
    # Returns: None.
    # Purpose: Restart the player or end playback after repeated failures.
    def _restart_player(self) -> None:
        self.player_restarts += 1
        # Give up after three restarts instead of looping forever.
        if self.player_restarts > 3:
            self.stop()
            self.status_var.set(tr("Text0045"))
            return
        dprint(f"[Player] unerwartet beendet – Neustart {self.player_restarts}", flush=True)
        try:
            self._start_player()
        except RuntimeError as exc:
            self.stop()
            self.status_var.set(tr("Text0046", error=exc))
            return
        self.apply_aspect_soon()
        self.paused = False
        self.view_mode = "live"
        self.status_var.set(self.live_status_text)

    # Runs every second while a channel is playing.
    # Inputs: none.
    # Returns: None.
    # Purpose: Track the live distance, supervise player, stream and storage.
    def _playback_watch(self) -> None:
        self.watch_after_id = None
        if not self.running:
            return
        # Update the session state from its storage.
        session = self.session
        if session is not None:
            session.refresh()
        # The loopback stream server died: playback cannot continue.
        if self.timeshift is not None and not self.timeshift.stream.is_alive:
            self.stop()
            self.status_var.set(tr("Text0047"))
            return
        # Restart a crashed player; otherwise derive live/timeshift mode from the lag.
        if self.mpv is not None and not self.mpv.alive():
            self._restart_player()
            if not self.running:
                return
        elif self.mpv is not None:
            lag = self._lag()
            behind = lag is not None and lag > self._live_threshold()
            # Update the status on live/timeshift transitions; adaptive speed only at live.
            if not self.paused:
                if behind:
                    self.view_mode = "timeshift"
                    self.status_var.set(self._timeshift_status())
                elif self.view_mode == "timeshift":
                    self.view_mode = "live"
                    self.status_var.set(self.live_status_text)
            self.mpv.set_live(not behind and not self.paused)
        self._report_problems()
        self.watch_after_id = self.root.after(1000, self._playback_watch)

    # Inputs: none.
    # Returns: None.
    # Purpose: Show new timeshift, source or recording problems once.
    def _report_problems(self) -> None:
        messages = []
        session = self.session
        # Storage errors/warnings and continuity errors of the played session.
        if session is not None and session.storage is not None:
            state = session.storage.state
            if state.error:
                messages.append(tr("Text0048", error=state.error))
            elif state.warning:
                messages.append(tr("Text0049", warning=state.warning))
            ts_filter = session.ts_filter
            if ts_filter is not None and ts_filter.cc_errors:
                # Shown once per session; the count is logged on every change.
                messages.append(tr("Text0050"))
                if ts_filter.cc_errors != self.reported_cc_errors:
                    self.reported_cc_errors = ts_filter.cc_errors
                    dprint(f"[TS-Filter] Continuity-Counter-Fehler: {ts_filter.cc_errors}", flush=True)
        # No new bytes from the receiver for over 8 s: report a stalled source.
        lease = self.live_lease
        if lease is not None:
            received = lease.receiver.bytes_received
            now = time.monotonic()
            if received != self.last_received:
                self.last_received, self.last_received_at = received, now
            elif now - self.last_received_at > 8.0:
                messages.append(tr("Text0051"))
        # Storage errors of background (recording) sessions.
        for other in self.background:
            if other.storage is not None and other.storage.state.error:
                messages.append(tr("Text0048", error=other.storage.state.error))
        # Show each message only once per channel.
        for message in messages:
            if message not in self.reported_problems:
                self.reported_problems.add(message)
                self.status_var.set(message)
                dprint(f"[Status] {message}", flush=True)

    # Stop key: while behind live (or paused) the first press returns to
    # live, the next one stops playback.
    # Inputs: none.
    # Returns: None.
    # Purpose: Stop playback in response to the configured keyboard shortcut.
    def stop_key(self) -> None:
        session = self.session
        if self.running and session is not None and session.recording is not None:
            # Spec: end the recording after confirmation, continue at live.
            if self._ask_recording_stop(session):
                self.go_live()
            return
        # Paused or behind live: this press only returns to live.
        if self.running and (self.paused or self._behind_live()):
            self.go_live()
            return
        self.stop()

    # Inputs: none.
    # Returns: None.
    # Purpose: Jump from delayed playback to the live broadcast.
    def go_live(self) -> None:
        if not self.mpv or not self.running:
            return
        live, position = self._live_position(), self._playback_position()
        # Resume first so playback continues at the live edge.
        if self.paused:
            self.mpv.resume()
            self.paused = False
        # Reopen the stream only if playback is noticeably behind the live margin.
        if live is not None and position is not None and live - position > self._live_margin() + 1.0:
            target = self._keyframe_target(live - self._live_margin(), position)
            if target is not None:
                self._set_stream_position(target)
        self.view_mode = "live"
        self.mpv.set_live(True)
        self.status_var.set(self.live_status_text)
        self.update_ts_info()

    # Inputs: none.
    # Returns: bool.
    # Purpose: False (with a note) if the played channel has no timeshift
    #          because another channel is being recorded (setting).
    def _timeshift_allowed(self) -> bool:
        if self.session is not None and not self.session.timeshift_enabled:
            self.status_var.set(tr("Text0094"))
            return False
        return True

    # Pause keeps receiving; playing on continues behind the live edge.
    # Inputs: none.
    # Returns: None.
    # Purpose: Pause or resume the current channel.
    def pause(self) -> None:
        if not self.mpv or not self.running or not self._timeshift_allowed():
            return
        self.paused = self.mpv.toggle_pause()
        # Paused: leave live mode; on resume the lag decides between live and timeshift.
        if self.paused:
            self.pause_started = time.time()
            self.mpv.set_live(False)
            self.status_var.set(tr("Text0006"))
        else:
            lag = self._lag()
            if lag is not None and lag > self._live_threshold():
                self.view_mode = "timeshift"
                self.status_var.set(self._timeshift_status())
            else:
                self.status_var.set(self.live_status_text)
        self.update_ts_info()

    # REC (spec): record the played channel; the timeshift history held at
    # that moment is prepended. Pressed again, it asks how long the
    # recording continues.
    # Inputs: none.
    # Returns: None.
    # Purpose: Start a recording or set the remaining recording time.
    def toggle_recording(self) -> None:
        session = self.session
        if not self.running or session is None or not self.channels:
            self.status_var.set(tr("Text0060"))
            return
        # Already recording: ask for the remaining duration instead.
        if session.recording is not None:
            self._ask_recording_duration(session)
            return
        # A short live buffer (parallel recording) cannot be recorded.
        if not session.timeshift_enabled:
            self.status_var.set(tr("Text0088"))
            return
        self._begin_recording(session)

    # Inputs: none.
    # Returns: None.
    # Purpose: Open the channel list to choose another channel for recording.
    def choose_recording_channel(self) -> None:
        if not self.channels:
            return
        self.close_channel_list()
        self.list_purpose = "record"
        self.open_channel_list()
        self.status_var.set(tr("Text0062"))

    # Inputs: channel.
    # Returns: None.
    # Purpose: Record a channel chosen in the list; another channel is
    #          recorded in a background session that is not played.
    def _start_recording(self, channel: Channel) -> None:
        index = self.channels.index(channel)
        # The played channel: record it via REC unless it already records.
        if self.running and self.session is not None and index == self.channel_index:
            if self.session.recording is None:
                self.toggle_recording()
            else:
                self.status_var.set(tr("Text0061"))
            return
        # Already recorded in a background session.
        if any(self._session_is(session, index) for session in self.background):
            self.status_var.set(tr("Text0061"))
            return
        # Open a separate background session for the other channel and record it.
        try:
            session, _note = self._open_session(channel, index)
        except Exception as exc:
            messagebox.showerror(tr("Text0064"), str(exc), parent=self.root)
            return
        self.background.append(session)
        self._begin_recording(session)

    # Inputs: session, index.
    # Returns: bool.
    # Purpose: True if the session belongs to the channel at this list index.
    def _session_is(self, session: TimeShiftSession, index: int) -> bool:
        return (session.channel_index == index and 0 <= index < len(self.channels)
                and session.channel_id == self.channels[index].name)

    # Inputs: none.
    # Returns: int | None.
    # Purpose: Largest recording in bytes (None = unlimited).
    def _recording_bytes(self) -> int | None:
        try:
            limit = float(self.config.get("recording_max_gb").replace(",", "."))
        except ValueError:
            return None
        return int(limit * 1024 ** 3) if limit > 0 else None

    # Inputs: session.
    # Returns: list[dict].
    # Purpose: Known EPG events of the session's programme.
    def _epg_events(self, session: TimeShiftSession) -> list[dict]:
        # The played session looks up its service ID; a background session uses the
        # ID cached on its channel.
        if session is self.session:
            service_id = self.find_service_id()
        elif self._session_is(session, session.channel_index):
            service_id = self.channels[session.channel_index].service_id
        else:
            service_id = None
        if service_id is None:
            return []
        return list(self.dvb.events.get(service_id, []))

    # Inputs: session, title, from_now.
    # Returns: None.
    # Purpose: Keep the session's history as a recording: the whole timeshift
    #          (REC key) or only from now on (programmed recording).
    def _begin_recording(self, session: TimeShiftSession, title: str | None = None,
                         from_now: bool = False) -> None:
        assert session.storage is not None
        snapshot = session.storage.snapshot()
        start = snapshot.write_position if from_now else snapshot.valid_start
        # Beyond the maximum size the oldest recorded part is dropped.
        session.storage.set_retention(self._recording_bytes())
        # Attach the recording state together with the EPG events known so far.
        name = session.channel_id
        session.recording = RecordingState(name, start, datetime.now(), self._epg_events(session),
                                           title=title)
        dprint(f"[Aufnahme] Start {name} ab Byte {start}", flush=True)
        self.reported_problems.clear()
        self.status_var.set(tr("Text0065", channel=name))
        self.update_ts_info()

    # Inputs: session.
    # Returns: None.
    # Purpose: Ask how long the recording continues (measured in real time).
    def _ask_recording_duration(self, session: TimeShiftSession) -> None:
        recording = session.recording
        if recording is None:
            return
        # Modal dialog; ignore it if cancelled or the recording ended meanwhile.
        dialog = RecordingDurationDialog(self.root, recording.channel_name, recording.stop_at)
        self.root.wait_window(dialog)
        if session.recording is not recording or dialog.result is None:
            return
        # Replace any previous end: "clear" removes it, minutes schedule a new end.
        self._cancel_recording_timer(recording)
        if dialog.result == "clear":
            self.status_var.set(tr("Text0066"))
            return
        recording.stop_at = datetime.now() + timedelta(minutes=dialog.result)
        recording.stop_after_id = self.root.after(
            int(dialog.result * 60_000), lambda: self._finish_recording(session))
        self.status_var.set(tr("Text0067", time=f"{recording.stop_at:%H:%M}"))

    # Inputs: recording.
    # Returns: None.
    # Purpose: Remove a scheduled end of the recording.
    def _cancel_recording_timer(self, recording: RecordingState) -> None:
        if recording.stop_after_id is not None:
            try:
                self.root.after_cancel(recording.stop_after_id)
            except tk.TclError:
                pass
        recording.stop_after_id = None
        recording.stop_at = None

    # Inputs: session.
    # Returns: bool.
    # Purpose: STOP during a recording: ask and end it; True if it was ended.
    def _ask_recording_stop(self, session: TimeShiftSession) -> bool:
        recording = session.recording
        if recording is None:
            return False
        if not messagebox.askyesno(tr("Text0073"), tr("Text0074", channel=recording.channel_name),
                                   parent=self.root):
            return False
        # The recording may have ended while the dialog was open.
        if session.recording is recording:
            self._finish_recording(session)
        return True

    # End a recording and export everything recorded up to the live edge
    # into one MP4 file. The played session goes on as a normal timeshift;
    # a background session ends once the export has read its data.
    # Inputs: session.
    # Returns: None.
    # Purpose: Finish a recording and start its export.
    def _finish_recording(self, session: TimeShiftSession) -> None:
        recording = session.recording
        if recording is None or session.storage is None:
            return
        # Detach the recording; the session continues as a normal timeshift.
        self._cancel_recording_timer(recording)
        session.recording = None
        storage = session.storage
        state = storage.snapshot()
        # Export from the keyframe at or before the oldest recorded data still held; pin
        # it against release and restore the normal timeshift limit.
        start, wall = export_start(session.index, max(recording.start_position, state.valid_start))
        storage.set_pin(start)
        storage.set_retention(self._timeshift_bytes())
        # Name the file after the programme at the export start (fallback: recording start).
        events = recording.events + (self._epg_events(session) if session is self.session else [])
        when = wall or recording.started_at
        title = recording.title or title_at(events, when) or title_at(events, recording.started_at)
        directory = Path(self.config.get("recording_directory")).expanduser()
        job = ExportJob(storage, start, state.write_position,
                        recording_filename(directory, when, recording.channel_name, title),
                        self.config.get("ffmpeg_path") or "ffmpeg")
        # Count the export; a background session is released but its data stays until
        # the export has finished.
        session.exports += 1
        if session is not self.session:
            self._dispose_session(session)
        # Write the MP4 in a worker thread; the Tk thread polls for its result.
        thread = threading.Thread(target=self._run_export, args=(job, session),
                                  name="MvT-TV-Export", daemon=True)
        self.exports.append((thread, job))
        thread.start()
        dprint(f"[Aufnahme] Ende {recording.channel_name}: Bytes {start}..{state.write_position}"
               f" -> {job.filename}", flush=True)
        self.status_var.set(tr("Text0091", file=job.filename.name))
        if self.export_poll_id is None:
            self.export_poll_id = self.root.after(500, self._poll_exports)
        self.update_ts_info()

    # Inputs: job, session.
    # Returns: None.
    # Purpose: Worker thread: write the file and report the result.
    def _run_export(self, job: ExportJob, session: TimeShiftSession) -> None:
        try:
            path, error = export_recording(job), None
        except Exception as exc:
            path, error = None, exc
        self.export_results.put((session, job, path, error))

    # Inputs: none.
    # Returns: None.
    # Purpose: Handle finished exports in the Tk thread.
    def _poll_exports(self) -> None:
        self.export_poll_id = None
        # Handle all results queued by the workers; keep polling while exports run.
        while True:
            try:
                session, job, path, error = self.export_results.get_nowait()
            except queue.Empty:
                break
            self._export_done(session, job, path, error)
        if self.exports:
            self.export_poll_id = self.root.after(500, self._poll_exports)

    # Inputs: session, job, path, error.
    # Returns: None.
    # Purpose: Release the exported range and tell the user the result.
    def _export_done(self, session: TimeShiftSession, job: ExportJob,
                     path: Path | None, error: Exception | None) -> None:
        self.exports = [(thread, other) for thread, other in self.exports if other is not job]
        session.exports = max(0, session.exports - 1)
        # Last export of this session: unpin its data and stop the session if it is
        # neither played nor recording any more.
        if session.exports == 0:
            if session.storage is not None:
                session.storage.set_pin(None)
            if (session is not self.session and session not in self.background
                    and self.timeshift is not None):
                self.timeshift.stop_session(session)
        # Report the outcome to the user.
        if error is not None:
            dprint(f"[Aufnahme] Export fehlgeschlagen: {error}", flush=True)
            messagebox.showerror(tr("Text0064"), tr("Text0093", file=job.filename.name, error=error),
                                 parent=self.root)
        elif path is not None:
            dprint(f"[Aufnahme] gespeichert: {path}", flush=True)
            self.status_var.set(tr("Text0092", file=path.name))

    # ----- programmed recordings (rec_schedule.py) -------------------------
    # Inputs: none.
    # Returns: None.
    # Purpose: Open the window for programming recordings.
    def open_schedule(self) -> None:
        # Only one schedule window: raise an existing one.
        if self.schedule_window is not None and self.schedule_window.winfo_exists():
            self.schedule_window.lift()
            self.schedule_window.focus_set()
            return
        if not self.channels:
            self.load_playlist()
        self.schedule_window = ScheduleWindow(
            self.root, self.schedule_entries, self._schedule_margin("rec_pre_min"),
            self._schedule_margin("rec_post_min"), [channel.name for channel in self.channels],
            self._save_schedule, geometry=self.config.get("schedule_geometry"),
            on_geometry=self._save_schedule_geometry)

    # Inputs: geometry.
    # Returns: None.
    # Purpose: Remember position and size of the schedule window.
    def _save_schedule_geometry(self, geometry: str) -> None:
        self.config.set("schedule_geometry", geometry)
        self.config.save()

    # Inputs: key.
    # Returns: int.
    # Purpose: Pre-/Post-Rec minutes from the settings.
    def _schedule_margin(self, key: str) -> int:
        try:
            return max(0, min(120, int(self.config.get(key))))
        except ValueError:
            return int(DEFAULTS[key])

    # Inputs: entries, pre, post.
    # Returns: None.
    # Purpose: Store the schedule edited in the window and check it at once.
    def _save_schedule(self, entries: list[ScheduleEntry], pre: int, post: int) -> None:
        self.schedule_entries = entries
        self.config.set("rec_pre_min", str(pre))
        self.config.set("rec_post_min", str(post))
        self.config.save()
        # Persist the entries; a write error is shown, the schedule stays active anyway.
        try:
            save_schedule(SCHEDULE_FILE, entries)
        except OSError as exc:
            messagebox.showerror(tr("Text0600"), str(exc), parent=self.root)
        self.status_var.set(tr("Text0619", count=len(entries)))
        self._schedule_tick(reschedule=False)

    # Runs every 10 s. A due recording that finds no free stream waits until
    # one is free; a running recording is never interrupted for it.
    # Inputs: reschedule.
    # Returns: None.
    # Purpose: Start programmed recordings whose time has come.
    def _schedule_tick(self, reschedule: bool = True) -> None:
        try:
            # Occurrences due now including pre/post margins; start those not started yet.
            now = datetime.now()
            due = due_recordings(self.schedule_entries, now,
                                 timedelta(minutes=self._schedule_margin("rec_pre_min")),
                                 timedelta(minutes=self._schedule_margin("rec_post_min")))
            for key, entry, _start, end in due:
                if key not in self.schedule_started:
                    self._start_scheduled(key, entry, end)
            # Forget waiting occurrences that are no longer due.
            due_keys = {key for key, *_rest in due}
            self.schedule_waiting &= due_keys
        finally:
            # Keep the 10 s timer running even if a check failed.
            if reschedule:
                self.root.after(10_000, self._schedule_tick)

    # Inputs: key, entry, end.
    # Returns: None.
    # Purpose: Start one programmed recording (played or background session).
    def _start_scheduled(self, key: str, entry: ScheduleEntry, end: datetime) -> None:
        # Find the channel by name; an unknown one is marked handled so the error appears once.
        index = next((i for i, channel in enumerate(self.channels) if channel.name == entry.channel), None)
        if index is None:
            self.schedule_started.add(key)
            self.status_var.set(tr("Text0620", channel=entry.channel))
            return
        # Reuse a session of that channel that records or has a full timeshift.
        sessions = ([self.session] if self.session is not None else []) + self.background
        session = next((s for s in sessions if self._session_is(s, index)
                        and (s.recording is not None or s.timeshift_enabled)), None)
        if session is not None and session.recording is not None:
            # Already recorded (e.g. by hand): that recording covers it.
            self.schedule_started.add(key)
            return
        # Otherwise open a background session; without a free stream retry next tick.
        if session is None:
            try:
                session, _note = self._open_session(self.channels[index], index)
            except Exception as exc:
                if key not in self.schedule_waiting:
                    self.schedule_waiting.add(key)
                    dprint(f"[Planung] {entry.channel}: kein freier Stream ({exc})", flush=True)
                    self.status_var.set(tr("Text0618", title=entry.title or entry.channel))
                return
            self.background.append(session)
        # Record from now on and stop automatically at the scheduled end.
        self.schedule_started.add(key)
        self.schedule_waiting.discard(key)
        self._begin_recording(session, title=entry.title or None, from_now=True)
        recording = session.recording
        recording.stop_at = end
        recording.stop_after_id = self.root.after(
            max(0, int((end - datetime.now()).total_seconds() * 1000)),
            lambda: self._finish_recording(session))
        dprint(f"[Planung] Start {entry.channel} „{entry.title}“ bis {end:%H:%M}", flush=True)
        self.update_ts_info()

    # Tune the next channel, wrapping from the end to the beginning.
    # Inputs: none.
    # Returns: None.
    # Purpose: Tune and play the next channel in the list.
    def next_channel(self) -> None:
        if not self.channels:
            return
        index = (self.channel_index + 1) % len(self.channels)
        self.start_channel(index)

    # Tune the previous channel, wrapping from the beginning to the end.
    # Inputs: none.
    # Returns: None.
    # Purpose: Tune and play the previous channel in the list.
    def previous_channel(self) -> None:
        if not self.channels:
            return
        index = (self.channel_index - 1) % len(self.channels)
        self.start_channel(index)

    # Seek inside the timeshift: backwards down to the oldest stored data,
    # forwards up to the live edge (spec 8.4).
    # Inputs: seconds.
    # Returns: None.
    # Purpose: Move playback forward or backward by the requested number of seconds.
    def seek(self, seconds: int) -> None:
        if not self.mpv or not self.running or not self._timeshift_allowed():
            return
        position = self._playback_position()
        if position is None:
            return
        # Forward to or past the live margin: go live instead.
        live = self._live_position()
        target = position + seconds
        if seconds > 0 and (live is None or target >= live - self._live_margin()):
            if self.view_mode == "live" and not self.paused:
                self.status_var.set(self.live_status_text)
            else:
                self.go_live()
            return
        # Before the oldest stored data: clamp the target to it.
        oldest = self._oldest_position()
        at_start = target < (oldest if oldest is not None else 0.0)
        if at_start:
            target = oldest if oldest is not None else 0.0
        # Seek to a nearby keyframe; forward seeks must land after the current position.
        keyframe = self._keyframe_target(target, position if seconds > 0 else None)
        if keyframe is None:
            return
        if self.paused:
            # Spec: after a jump playback always continues at once. Resume
            # before the source change so the new input starts unpaused.
            self.mpv.resume()
            self.paused = False
        if not self._set_stream_position(keyframe):
            return
        # Switch to timeshift mode if clearly behind live and show the distance.
        lag = None if live is None else max(0.0, live - keyframe[0])
        if lag is not None and lag > self._live_threshold():
            self.view_mode = "timeshift"
            self.mpv.set_live(False)
        if lag is not None:
            self.status_var.set(tr("Text0043", seconds=f"{lag:.0f}")
                                + (tr("Text0044") if at_start else ""))
        self.update_ts_info()

    # Change the mpv volume and keep the value for the next program start.
    # Inputs: amount.
    # Returns: None.
    # Purpose: Change the player volume and refresh the displayed value.
    def change_volume(self, amount: int) -> None:
        if not self.mpv:
            return
        self.mpv.add_volume(amount)
        self.config.set("volume", str(self.mpv.volume))
        self.status_var.set(tr("Text0008", volume=self.mpv.volume))

    # Add one digit to the channel number and arm/rearm the timeout.
    # Inputs: digit.
    # Returns: None.
    # Purpose: Add a digit to the channel number being entered.
    def number_digit(self, digit: str) -> None:
        # Start over once four digits were entered.
        max_digits = 4
        if len(self.number_buffer) >= max_digits:
            self.number_buffer = ""

        self.number_buffer += digit

        # Restart the timeout so the number runs after the last digit.
        if self.number_after_id is not None:
            self.root.after_cancel(self.number_after_id)

        timeout = max(
            1, int(self.config.get("number_timeout_ms"))
        )
        self.number_after_id = self.root.after(
            timeout, self.execute_number
        )

        self.status_var.set(tr("Text0009", number=self.number_buffer))

    # Execute the buffered channel number after the configured timeout.
    # Inputs: none.
    # Returns: None.
    # Purpose: Tune the channel whose number the user entered.
    def execute_number(self) -> None:
        self.number_after_id = None
        if not self.number_buffer:
            return

        try:
            number = int(self.number_buffer)
        finally:
            self.number_buffer = ""

        # Tune a valid channel number, otherwise report it.
        if 1 <= number <= len(self.channels):
            self.start_channel(number - 1)
        else:
            self.status_var.set(tr("Text0010", number=number))

    # Cancel an incomplete numeric channel entry.
    # Inputs: none.
    # Returns: None.
    # Purpose: Clear an unfinished channel number entry.
    def clear_number_buffer(self) -> None:
        if self.number_after_id is not None:
            self.root.after_cancel(self.number_after_id)
            self.number_after_id = None
        self.number_buffer = ""
        self.status_var.set(tr("Text0001"))

    # Open the configuration dialog and reload settings after saving.
    # Inputs: none.
    # Returns: None.
    # Purpose: Open the settings window.
    def open_settings(self) -> None:
        previous_source = self.config.get("source_mode")
        dialog = SettingsDialog(self.root, self.config)
        self.root.wait_window(dialog)
        # Saved: reload and apply debug, language, zoom, timers and key bindings.
        if dialog.result:
            self.config.load()
            mvt_common.DEBUG_CLI = self.config.get("debug_cli").lower() == "true"
            mvt_common.set_language(self.config.get("language"))
            self.aspect_var.set(tr(ASPECT_MODES[self.aspect_index][0]))
            if not self.running:
                self.channel_var.set(tr("Text0002"))
            # Zoom changed: close the popups (rebuilt at the new size) and rescale the controls.
            zoom = mvt_common.parse_zoom(self.config.get("zoom"))
            if zoom != mvt_common.ZOOM:
                self.close_now_next()
                self.close_program_info()
                mvt_common.apply_zoom(self.root, zoom)
                self.apply_zoom_to_controls()
            self.close_channel_list()
            self.restart_title_timer()
            self.restart_ts_timer()
            self.bind_keys()
            # A new source needs a stop and reload; otherwise just reload the playlist.
            if self.config.get("source_mode") != previous_source:
                self.source_mode_var.set(self.config.get("source_mode"))
                self.change_source_mode()
            else:
                self.load_playlist()
            self.status_var.set(tr("Text0007"))

    # ----- window title -------------------------------------------------
    # Inputs: none.
    # Returns: int.
    # Purpose: Return how often the window title is refreshed.
    def title_interval(self) -> int:
        try:
            return max(0, min(3600, int(float(self.config.get("title_update_s")))))
        except ValueError:
            return 11

    # Inputs: none.
    # Returns: str | None.
    # Purpose: Build the programme title shown in the main window.
    def current_program_title(self) -> str | None:
        service_id = self.find_service_id()
        if service_id is None:
            return None
        # Title of the EPG event running at this moment.
        now = datetime.now().astimezone()
        for event in list(self.dvb.events.get(service_id, [])):
            if event["start"] <= now < event["end"]:
                return str(event["title"])
        return None

    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the main window title with the channel and programme.
    def update_title(self) -> None:
        title = APP_NAME
        # While playing: add channel number, name and the current programme.
        if self.running and 0 <= self.channel_index < len(self.channels):
            channel = self.channels[self.channel_index]
            title = f"{APP_NAME} - {self.channel_index + 1}: {channel.name}"
            program = self.current_program_title()
            if program:
                title += f" - {program}"
        if self.root.title() != title:
            self.root.title(title)

    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the window title and schedule the next update.
    def _title_tick(self) -> None:
        self.title_after_id = None
        self.update_title()
        interval = self.title_interval()
        if interval > 0:
            self.title_after_id = self.root.after(interval * 1000, self._title_tick)

    # Inputs: none.
    # Returns: None.
    # Purpose: Restart the timer that refreshes the window title.
    def restart_title_timer(self) -> None:
        # Cancel the pending update and restart with the current interval.
        if self.title_after_id is not None:
            try:
                self.root.after_cancel(self.title_after_id)
            except tk.TclError:
                pass
            self.title_after_id = None
        interval = self.title_interval()
        if interval > 0:
            self.title_after_id = self.root.after(interval * 1000, self._title_tick)

    # ----- timeshift figures: "TS=available/distance to live" -------------
    # Inputs: seconds.
    # Returns: str.
    # Purpose: Display seconds as hours, minutes, and seconds.
    @staticmethod
    def format_hms(seconds: float | None) -> str:
        if seconds is None:
            return "--:--:--"
        total = max(0, int(round(seconds)))
        return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"

    # Inputs: none.
    # Returns: int.
    # Purpose: Return how often the timeshift status is refreshed.
    def ts_interval(self) -> int:
        try:
            return max(3, min(600, int(float(self.config.get("ts_update_s")))))
        except ValueError:
            return 13

    # Inputs: none.
    # Returns: float | None.
    # Purpose: Return the time between playback and the live broadcast.
    def timeshift_distance(self) -> float | None:
        if not self.running:
            return None
        return self._lag()

    # Gigabytes (1024^3) with decimal comma: at least 0,01 and no decimals from 10 on.
    # Inputs: num_bytes.
    # Returns: str.
    # Purpose: Display a byte count as gigabytes.
    @staticmethod
    def format_gb(num_bytes: float) -> str:
        gigabytes = max(0.01, num_bytes / 1024 ** 3)
        if round(gigabytes, 2) >= 10:
            return f"{gigabytes:.0f}"
        return f"{gigabytes:.2f}".replace(".", ",")

    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the timeshift status shown in the application.
    def update_ts_info(self) -> None:
        session = self.session
        if session is None or session.index is None or session.storage is None or not self.running:
            self.ts_var.set("")
            return
        session.refresh()
        # Available history: time span between oldest and newest index entry.
        first, last = session.index.first(), session.index.last()
        available = (last.time - first.time) if first and last else 0.0
        # Storage phase shown after the size.
        phase = {
            SessionState.RAM_ACTIVE: tr("Text0052"),
            SessionState.DISK_TRANSITION: tr("Text0053"),
            SessionState.DISK_ACTIVE: tr("Text0054"),
            SessionState.ERROR: tr("Text0055"),
        }.get(session.state, "")
        # Mark a recording of the played channel and count background recordings.
        marks = ""
        if session.recording is not None:
            marks += " · ● REC"
        others = [other for other in self.background if other.recording is not None]
        if others:
            marks += f" · ● +{len(others)}"
        self.ts_var.set(
            f"TS: {self.format_hms(available)} - {self.format_hms(self.timeshift_distance())}"
            f" - {self.format_gb(session.storage.used_bytes())} GB {phase}".rstrip() + marks
        )

    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the timeshift status and schedule the next update.
    def _ts_tick(self) -> None:
        self.ts_after_id = None
        self.update_ts_info()
        self.ts_after_id = self.root.after(self.ts_interval() * 1000, self._ts_tick)

    # Inputs: none.
    # Returns: None.
    # Purpose: Restart the timer that refreshes timeshift information.
    def restart_ts_timer(self) -> None:
        if self.ts_after_id is not None:
            try:
                self.root.after_cancel(self.ts_after_id)
            except tk.TclError:
                pass
        self.ts_after_id = self.root.after(self.ts_interval() * 1000, self._ts_tick)

    # ----- aspect ratio -------------------------------------------------
    # Inputs: none.
    # Returns: None.
    # Purpose: Select the next video shape option.
    def cycle_aspect(self) -> None:
        self.aspect_index = (self.aspect_index + 1) % len(ASPECT_MODES)
        label = tr(ASPECT_MODES[self.aspect_index][0])
        self.aspect_var.set(label)
        self.config.set("aspect", str(self.aspect_index))
        self.config.save()
        self.apply_aspect()
        self.status_var.set(tr("Text0011", label=label))

    # Inputs: none.
    # Returns: None.
    # Purpose: Apply the selected video shape to the player.
    def apply_aspect(self) -> None:
        if self.mpv is not None:
            self.mpv.set_aspect(ASPECT_MODES[self.aspect_index])

    # The player applies file-specific settings only once the file is open.
    # Inputs: none.
    # Returns: None.
    # Purpose: Schedule the video shape change after the player starts.
    def apply_aspect_soon(self) -> None:
        self.apply_aspect()
        self.root.after(400, self.apply_aspect)
        self.root.after(1800, self.apply_aspect)

    # Save the last volume and shut down all streaming components cleanly.
    # Inputs: none.
    # Returns: None.
    # Purpose: Stop playback and close the application cleanly.
    def on_close(self) -> None:
        # Ask before closing while recordings run.
        recordings = self._recording_sessions()
        if recordings and not messagebox.askokcancel(APP_NAME, tr("Text0096"), parent=self.root):
            return
        # Running recordings are ended and saved before the timeshift goes.
        for session in recordings:
            self._finish_recording(session)
        # Remember window position, view mode and volume.
        self.close_now_next()
        self.remember_window_position(
            self.root.geometry() if self.window_mode == 1 else self.normal_geometry)
        self.config.set("last_view_mode", str(self.window_mode))
        if self.mpv:
            self.config.set("volume", str(self.mpv.volume))
        self.config.save()
        # Program end: wait for the exports, then delete the whole timeshift.
        self.stop(wait_cleanup=True)
        # Keep the UI responsive while waiting for each export thread.
        if self.exports:
            self.status_var.set(tr("Text0097"))
            for thread, _job in list(self.exports):
                while thread.is_alive():
                    self.root.update()
                    thread.join(0.1)
            self._poll_exports()
        # Release the receivers and the timeshift, then close the window.
        self.tuners.shutdown()
        if self.timeshift is not None:
            self.timeshift.shutdown()
        self.root.destroy()


# Inputs: none.
# Returns: None.
# Purpose: Create the Tk application and enter its event loop.
def main() -> None:
    """Create the Tk application and enter its event loop."""
    # Let the network threads get the GIL back quickly from the Tk thread.
    sys.setswitchinterval(0.001)
    root = tk.Tk(className="MvT_TV")
    app = MvTTV(root)
    root.mainloop()


if __name__ == "__main__":
    main()
