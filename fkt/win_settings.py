"""
win_settings.py
---------------
Settings dialog.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from fkt import mvt_common
from fkt.mvt_common import tr
from fkt.win_geometry import WINDOW_ANCHORS, ToolTip

# Text keys (language.json) of the tooltips in the settings dialog.
SETTING_HELP = {
    "language": "Text0400",
    "m3u_file": "Text0401",
    "exip_ip": "Text0402",
    "rtsp_port": "Text0403",
    "tvh_ip": "Text0404",
    "tvh_port": "Text0405",
    "tvh_playlist_path": "Text0406",
    "tvh_username": "Text0407",
    "tvh_password": "Text0408",
    "tvh_login_mode": "Text0409",
    "small_jump": "Text0410",
    "big_jump": "Text0411",
    "number_timeout_ms": "Text0412",
    "dvb_adapters": "Text0413",
    "lnb_lof_low": "Text0414",
    "lnb_lof_high": "Text0415",
    "lnb_switch": "Text0416",
    "timeshift_directory": "Text0417",
    "timeshift_size_gb": "Text0418",
    "timeshift_ram_size_gb": "Text0419",
    "recording_directory": "Text0420",
    "recording_max_gb": "Text0445",
    "ffmpeg_path": "Text0446",
    "rec_parallel_timeshift": "Text0447",
    "mpv_path": "Text0421",
    "vlc_path": "Text0422",
    "probe_s": "Text0423",
    "buffer_target_s": "Text0424",
    "speed_min": "Text0425",
    "speed_max": "Text0426",
    "now_next_timeout": "Text0427",
    "volume_step": "Text0428",
    "logo_bg": "Text0429",
    "zoom": "Text0430",
    "list_width": "Text0431",
    "list_font_size": "Text0432",
    "tooltip_s": "Text0433",
    "title_update_s": "Text0434",
    "ts_update_s": "Text0435",
    "player": "Text0436",
    "source_mode": "Text0437",
    "window_anchor": "Text0438",
    "view_start_mode": "Text0439",
    "timeshift_ram_phase": "Text0440",
    "adaptive_speed": "Text0441",
    "list_autoclose": "Text0442",
    "debug_cli": "Text0443",
    "cursor_timeout_s": "Text0444",
}

class SettingsDialog(tk.Toplevel):
    """Tk settings dialog for all user-adjustable app parameters."""

    # Inputs: parent, config.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, parent: tk.Misc, config) -> None:
        super().__init__(parent)
        self.title(tr("Text0200", app=mvt_common.APP_NAME))
        # Remember the size the user gave the dialog; never smaller than 200x200.
        self.min_size = 200
        saved = re.fullmatch(r"(\d+)x(\d+)", config.get("settings_size").strip())
        width, height = ((max(self.min_size, int(saved.group(1))), max(self.min_size, int(saved.group(2))))
                         if saved else (780, 680))
        self.initial_size = (width, height)
        self.geometry(f"{width}x{height}")
        self.minsize(self.min_size, self.min_size)
        self.resizable(True, True)
        self.result = False
        self.config = config

        # (text key of the label, setting)
        fields = [
            ("Text0201", "language"),
            ("Text0300", "m3u_file"),
            ("Text0301", "exip_ip"),
            ("Text0302", "rtsp_port"),
            ("Text0303", "tvh_ip"),
            ("Text0304", "tvh_port"),
            ("Text0305", "tvh_playlist_path"),
            ("Text0306", "tvh_username"),
            ("Text0307", "tvh_password"),
            ("Text0308", "tvh_login_mode"),
            ("Text0309", "small_jump"),
            ("Text0310", "big_jump"),
            ("Text0311", "number_timeout_ms"),
            ("Text0312", "dvb_adapters"),
            ("Text0313", "lnb_lof_low"),
            ("Text0314", "lnb_lof_high"),
            ("Text0315", "lnb_switch"),
            ("Text0316", "timeshift_directory"),
            ("Text0317", "timeshift_size_gb"),
            ("Text0318", "timeshift_ram_size_gb"),
            ("Text0319", "recording_directory"),
            ("Text0336", "recording_max_gb"),
            ("Text0337", "ffmpeg_path"),
            ("Text0320", "mpv_path"),
            ("Text0321", "vlc_path"),
            ("Text0322", "probe_s"),
            ("Text0323", "buffer_target_s"),
            ("Text0324", "speed_min"),
            ("Text0325", "speed_max"),
            ("Text0326", "now_next_timeout"),
            ("Text0327", "volume_step"),
            ("Text0328", "logo_bg"),
            ("Text0329", "zoom"),
            ("Text0330", "list_width"),
            ("Text0331", "list_font_size"),
            ("Text0332", "tooltip_s"),
            ("Text0333", "title_update_s"),
            ("Text0334", "ts_update_s"),
            ("Text0335", "cursor_timeout_s"),
        ]

        self.vars: dict[str, tk.StringVar] = {}

        # Scrollable area: a canvas with a vertical scrollbar hosts the settings frame.
        container = ttk.Frame(self)
        container.pack(fill="both", expand=True)
        canvas = tk.Canvas(container, highlightthickness=0)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        frame = ttk.Frame(canvas, padding=12)
        content_window = canvas.create_window((0, 0), window=frame, anchor="nw")
        # Keep the scroll region in sync with the content and stretch it to the canvas width.
        frame.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(content_window, width=event.width),
        )
        # Mouse-wheel scrolling is active only while the pointer is over the canvas.
        canvas.bind("<Enter>", lambda _event: self._bind_mousewheel(canvas))
        canvas.bind("<Leave>", lambda _event: self._unbind_mousewheel())
        canvas.bind("<Destroy>", lambda _event: self._unbind_mousewheel())

        # One row per text setting: label plus a widget suited to the value type.
        for row, (label, key) in enumerate(fields):
            label_widget = ttk.Label(frame, text=tr(label))
            label_widget.grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=4
            )
            var = tk.StringVar(value=config.get(key))
            self.vars[key] = var
            # Fixed choices get a read-only combobox; the password is masked.
            if key == "tvh_login_mode":
                entry = ttk.Combobox(frame, textvariable=var,
                                     values=("auto", "on", "off"),
                                     state="readonly", width=39)
            elif key == "language":
                # Stored as number 1..4; shown as "1 – Deutsch" etc.
                choices = [f"{i} – {name}" for i, name in enumerate(mvt_common.LANGUAGES, start=1)]
                var.set(choices[mvt_common.LANGUAGE])
                entry = ttk.Combobox(frame, textvariable=var, values=choices,
                                     state="readonly", width=39)
            elif key == "zoom":
                # Suggested values; any number between 0.1 and 3 may be typed.
                entry = ttk.Combobox(frame, textvariable=var, width=39, values=(
                    "0.1", "0.25", "0.5", "0.75", "0.9", "1.0", "1.1", "1.25",
                    "1.5", "1.75", "2.0", "2.5", "3.0"))
            else:
                entry = ttk.Entry(frame, textvariable=var, width=42,
                                  show="*" if key == "tvh_password" else "")
            entry.grid(
                row=row, column=1, sticky="ew", pady=4
            )
            self._help(key, label_widget, entry)

            # Path settings get a "..." button that opens a file or folder chooser.
            if key in ("m3u_file", "timeshift_directory", "recording_directory"):
                if key == "m3u_file":
                    ttk.Button(
                        frame, text="...", width=3,
                        command=self.choose_m3u
                    ).grid(row=row, column=2, padx=(5, 0))
                else:
                    ttk.Button(
                        frame, text="...", width=3,
                        command=lambda k=key: self.choose_directory(k)
                    ).grid(row=row, column=2, padx=(5, 0))

        row = len(fields)
        # Player selection (mpv or VLC); unknown stored values fall back to mpv.
        label_widget = ttk.Label(frame, text=tr("Text0202"))
        label_widget.grid(row=row, column=0, sticky="w", pady=4)
        player = self.config.get("player").lower()
        self.player_var = tk.StringVar(value=player if player in ("mpv", "vlc") else "mpv")
        player_frame = ttk.Frame(frame)
        player_frame.grid(row=row, column=1, sticky="w", pady=4)
        mpv_button = ttk.Radiobutton(player_frame, text="mpv", value="mpv", variable=self.player_var)
        mpv_button.pack(side="left")
        vlc_button = ttk.Radiobutton(player_frame, text="VLC", value="vlc", variable=self.player_var)
        vlc_button.pack(side="left", padx=(12, 0))
        self._help("player", label_widget, mpv_button, vlc_button)
        row += 1
        # Stream source: direct, Tvheadend or local DVB API, as a row of radio buttons.
        label_widget = ttk.Label(frame, text=tr("Text0203"))
        label_widget.grid(row=row, column=0, sticky="w", pady=4)
        self.source_var = tk.StringVar(value=self.config.get("source_mode"))
        source_frame = ttk.Frame(frame)
        source_frame.grid(row=row, column=1, sticky="w", pady=4)
        source_buttons = []
        for text, value in (("Text0204", "direct"), ("Text0205", "tvheadend"), ("Text0206", "dvbapi")):
            button = ttk.Radiobutton(source_frame, text=tr(text), value=value, variable=self.source_var)
            button.pack(side="left", padx=(12 if source_buttons else 0, 0))
            source_buttons.append(button)
        self._help("source_mode", label_widget, *source_buttons)
        row += 1
        # Window anchor: show translated labels, map back to the anchor key on save.
        label_widget = ttk.Label(frame, text=tr("Text0207"))
        label_widget.grid(row=row, column=0, sticky="w", pady=4)
        self.anchors = {key: tr(text) for key, text in WINDOW_ANCHORS.items()}
        self.anchor_var = tk.StringVar(
            value=self.anchors.get(self.config.get("window_anchor"), self.anchors["top-right"]))
        combo = ttk.Combobox(frame, textvariable=self.anchor_var, values=tuple(self.anchors.values()),
                             state="readonly", width=39)
        combo.grid(row=row, column=1, sticky="ew", pady=4)
        self._help("window_anchor", label_widget, combo)
        row += 1
        # View mode at start-up ("0".."3"), shown with translated labels; default "1".
        label_widget = ttk.Label(frame, text=tr("Text0208"))
        label_widget.grid(row=row, column=0, sticky="w", pady=4)
        self.view_modes = {
            "0": tr("Text0209"),
            "1": tr("Text0210"),
            "2": tr("Text0211"),
            "3": tr("Text0212"),
        }
        self.view_mode_var = tk.StringVar(
            value=self.view_modes.get(self.config.get("view_start_mode"), self.view_modes["1"]))
        combo = ttk.Combobox(frame, textvariable=self.view_mode_var,
                             values=tuple(self.view_modes.values()),
                             state="readonly", width=39)
        combo.grid(row=row, column=1, sticky="ew", pady=4)
        self._help("view_start_mode", label_widget, combo)
        row += 1

        # Boolean options are stored as "true"/"false" strings and shown as checkboxes.
        self.ram_var = tk.BooleanVar(value=self.config.get("timeshift_ram_phase").lower() == "true")
        self.adaptive_var = tk.BooleanVar(value=self.config.get("adaptive_speed").lower() == "true")
        self.list_autoclose_var = tk.BooleanVar(value=self.config.get("list_autoclose").lower() == "true")
        self.debug_var = tk.BooleanVar(value=self.config.get("debug_cli").lower() == "true")
        self.rec_parallel_var = tk.BooleanVar(
            value=self.config.get("rec_parallel_timeshift").lower() == "true")
        for text, variable, key in (
            (tr("Text0213"), self.ram_var, "timeshift_ram_phase"),
            (tr("Text0214"), self.adaptive_var, "adaptive_speed"),
            (tr("Text0215"), self.list_autoclose_var, "list_autoclose"),
            (tr("Text0216"), self.debug_var, "debug_cli"),
            (tr("Text0230"), self.rec_parallel_var, "rec_parallel_timeshift"),
        ):
            check = ttk.Checkbutton(frame, text=text, variable=variable)
            check.grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 4))
            self._help(key, check)
            row += 1

        # Key bindings: action name -> label text key; stored as "key_<action>".
        self.key_vars: dict[str, tk.StringVar] = {}
        key_labels = {
            "start": "Text0500",
            "stop": "Text0501",
            "pause": "Text0502",
            "next": "Text0503",
            "previous": "Text0504",
            "small_back": "Text0505",
            "small_forward": "Text0506",
            "big_back": "Text0507",
            "big_forward": "Text0508",
            "volume_up": "Text0509",
            "volume_down": "Text0510",
            "record": "Text0511",
            "record_other": "Text0513",
            "fullscreen": "Text0514",
            "info": "Text0515",
            "live": "Text0516",
            "aspect": "Text0517",
            "channel_list": "Text0518",
            "schedule": "Text0519",
        }
        key_frame = ttk.LabelFrame(frame, text=tr("Text0217"))
        key_frame.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        row += 1
        # Lay out the key entries in two columns of label/entry pairs.
        for i, (action, label) in enumerate(key_labels.items()):
            key_row, col = divmod(i, 2)
            key_label = ttk.Label(key_frame, text=tr(label))
            key_label.grid(row=key_row, column=col * 2, sticky="w", padx=5, pady=2)
            var = tk.StringVar(value=self.config.get("key_" + action))
            self.key_vars[action] = var
            key_entry = ttk.Entry(key_frame, textvariable=var, width=16)
            key_entry.grid(row=key_row, column=col * 2 + 1, padx=5, pady=2)
            text = tr("Text0218", label=tr(label))
            for widget in (key_label, key_entry):
                ToolTip(widget, lambda t=text: t, self._tooltip_seconds, delay_ms=600)

        # Keep the action buttons outside the canvas so only settings scroll.
        button_frame = ttk.Frame(self, padding=(0, 8, 0, 8))
        button_frame.pack(side="bottom", fill="x")
        button_group = ttk.Frame(button_frame)
        button_group.pack(anchor="center")
        # Soft colours: red for cancel, green for save (slightly darker on hover/press).
        style = ttk.Style(self)
        for name, normal, active, pressed in (
            ("Cancel.TButton", "#f6d5d5", "#f0c2c2", "#e6a9a9"),
            ("Save.TButton", "#d5f0d5", "#c2e8c2", "#a9dca9"),
        ):
            style.configure(name, background=normal)
            style.map(name, background=[("pressed", pressed), ("active", active)])
        ttk.Button(
            button_group, text=tr("Text0219"), command=self.destroy, style="Cancel.TButton"
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            button_group, text=tr("Text0220"), command=self.save, style="Save.TButton"
        ).pack(side="left", padx=4)
        # ESC closes the dialog without saving.
        self.bind("<Escape>", lambda _event: self.destroy())

        # Keep the dialog above its parent and make it modal.
        self.transient(parent)
        self.grab_set()

    # Inputs: key, *widgets.
    # Returns: None.
    # Purpose: Attach the description of a setting as tooltip to its widgets.
    def _help(self, key: str, *widgets: tk.Misc) -> None:
        if key not in SETTING_HELP:
            return
        text = tr(SETTING_HELP[key])
        for widget in widgets:
            ToolTip(widget, lambda t=text: t, self._tooltip_seconds, delay_ms=600)

    # Inputs: none.
    # Returns: float.
    # Purpose: Display time of the tooltips from the (saved) settings.
    def _tooltip_seconds(self) -> float:
        try:
            return float(self.config.get("tooltip_s").replace(",", "."))
        except ValueError:
            return 3.0

    # Store the dialog size if the user changed it (also when cancelled or closed with ESC).
    # Inputs: none.
    # Returns: None.
    # Purpose: Save the current size of the settings window.
    def _remember_size(self) -> None:
        try:
            width, height = self.winfo_width(), self.winfo_height()
        except tk.TclError:
            return
        # Ignore unmapped windows (size 1x1) and clamp to the minimum size.
        if not isinstance(width, int) or not isinstance(height, int) or width <= 1 or height <= 1:
            return
        size = (max(self.min_size, width), max(self.min_size, height))
        # Persist only real changes so the config file is not rewritten needlessly.
        if size != self.initial_size:
            self.config.set("settings_size", f"{size[0]}x{size[1]}")
            self.config.save()
            self.initial_size = size

    # Inputs: none.
    # Returns: None.
    # Purpose: Save the settings window size and close the window.
    def destroy(self) -> None:
        self._remember_size()
        super().destroy()

    # Bind wheel events only while the pointer is over the scrollable dialog.
    # Inputs: canvas.
    # Returns: None.
    # Purpose: Connect mouse-wheel events so the settings panel can scroll.
    def _bind_mousewheel(self, canvas: tk.Canvas) -> None:
        self.bind_all("<MouseWheel>", lambda event: self._on_mousewheel(canvas, event))
        self.bind_all("<Button-4>", lambda _event: canvas.yview_scroll(-1, "units"))
        self.bind_all("<Button-5>", lambda _event: canvas.yview_scroll(1, "units"))

    # Support both Windows wheel deltas and smaller macOS wheel deltas.
    # Inputs: canvas, event.
    # Returns: None.
    # Purpose: Scroll the settings panel in response to a mouse-wheel event.
    @staticmethod
    def _on_mousewheel(canvas: tk.Canvas, event: tk.Event) -> None:
        # Large deltas scroll in 120-unit notches; small ones scroll at least one unit.
        delta = int(event.delta)
        steps = int(delta / 120) if abs(delta) >= 120 else (1 if delta > 0 else -1)
        canvas.yview_scroll(-steps, "units")

    # Remove global wheel bindings when the pointer leaves the dialog canvas.
    # Inputs: none.
    # Returns: None.
    # Purpose: Disconnect mouse-wheel events from the settings panel.
    def _unbind_mousewheel(self) -> None:
        self.unbind_all("<MouseWheel>")
        self.unbind_all("<Button-4>")
        self.unbind_all("<Button-5>")

    # Open a file chooser for selecting the M3U playlist.
    # Inputs: none.
    # Returns: None.
    # Purpose: Ask the user to select a channel playlist file.
    def choose_m3u(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self,
            title=tr("Text0221"),
            filetypes=[("M3U", "*.m3u *.m3u8"), (tr("Text0222"), "*.*")],
        )
        if filename:
            self.vars["m3u_file"].set(filename)

    # Open a directory chooser for the timeshift or recording directory.
    # Inputs: key.
    # Returns: None.
    # Purpose: Ask the user to select a folder for recordings or timeshift data.
    def choose_directory(self, key: str = "timeshift_directory") -> None:
        directory = filedialog.askdirectory(
            parent=self,
            title=tr("Text0223"),
        )
        if directory:
            self.vars[key].set(directory)

    # Validate and save all settings entered in the dialog.
    # Inputs: none.
    # Returns: None.
    # Purpose: Save the settings selected in the dialog.
    def save(self) -> None:
        # Validate all numeric/format fields first; any ValueError aborts saving.
        try:
            # Plain numbers: ports, jump widths, timeouts and buffer sizes.
            int(self.vars["rtsp_port"].get())
            int(self.vars["tvh_port"].get())
            int(self.vars["small_jump"].get())
            int(self.vars["big_jump"].get())
            int(self.vars["number_timeout_ms"].get())
            float(self.vars["timeshift_size_gb"].get())
            float(self.vars["timeshift_ram_size_gb"].get())
            if float(self.vars["recording_max_gb"].get().replace(",", ".")) < 0:
                raise ValueError("recording_max_gb")
            int(self.vars["now_next_timeout"].get())
            volume_step = int(self.vars["volume_step"].get())
            if not (1 <= volume_step <= 100):
                raise ValueError("volume_step")
            # LNB frequencies and the adapter list ("auto" or comma-separated numbers).
            for key in ("lnb_lof_low", "lnb_lof_high", "lnb_switch"):
                float(self.vars[key].get().replace(",", "."))
            if not re.fullmatch(r"\s*(auto|\d+(\s*,\s*\d+)*)\s*", self.vars["dvb_adapters"].get().lower()):
                raise ValueError("dvb_adapters")
            # Range checks for buffering, appearance and timing values.
            target_s = float(self.vars["buffer_target_s"].get().replace(",", "."))
            if not (1.0 <= target_s <= 9.0):
                raise ValueError("target")
            if not (0.5 <= float(self.vars["probe_s"].get().replace(",", ".")) <= 5.0):
                raise ValueError("probe")
            if not re.fullmatch(r"#?[0-9a-fA-F]{6}", self.vars["logo_bg"].get().strip()):
                raise ValueError("logo_bg")
            if not (50 <= int(self.vars["list_width"].get()) <= 2000):
                raise ValueError("list_width")
            if not (6 <= int(self.vars["list_font_size"].get()) <= 72):
                raise ValueError("list_font_size")
            tooltip_s = float(self.vars["tooltip_s"].get().replace(",", "."))
            if not (tooltip_s == 0 or 0.5 <= tooltip_s <= 60):
                raise ValueError("tooltip")
            if not (0 <= int(self.vars["title_update_s"].get()) <= 3600):
                raise ValueError("title")
            if not (3 <= int(self.vars["ts_update_s"].get()) <= 600):
                raise ValueError("ts_update")
            if int(self.vars["cursor_timeout_s"].get()) < 0:
                raise ValueError("cursor_timeout")
            zoom = float(self.vars["zoom"].get().replace(",", "."))
            if not (mvt_common.ZOOM_MIN <= zoom <= mvt_common.ZOOM_MAX):
                raise ValueError("zoom")
            # Adaptive playback speed must stay within 0.5..1.0 (min) and 1.0..1.5 (max).
            speed_min = float(self.vars["speed_min"].get().replace(",", "."))
            speed_max = float(self.vars["speed_max"].get().replace(",", "."))
            if not (0.5 <= speed_min <= 1.0 and 1.0 <= speed_max <= 1.5):
                raise ValueError("speed")
        except ValueError:
            messagebox.showerror(
                tr("Text0224"),
                tr("Text0225"),
                parent=self,
            )
            return

        # Store text settings; the language combobox value is reduced to its number.
        for key, var in self.vars.items():
            value = var.get().strip()
            if key == "language":
                value = value.split(" ", 1)[0]
            self.config.set(key, value)
        self.config.set("player", self.player_var.get())
        for action, var in self.key_vars.items():
            self.config.set("key_" + action, var.get().strip())
        self.config.set("timeshift_ram_phase", "true" if self.ram_var.get() else "false")
        self.config.set("adaptive_speed", "true" if self.adaptive_var.get() else "false")
        self.config.set("source_mode", self.source_var.get())
        # Translate the displayed anchor/view-mode labels back to their stored keys.
        reverse_anchors = {label: key for key, label in self.anchors.items()}
        self.config.set("window_anchor", reverse_anchors.get(self.anchor_var.get(), "top-right"))
        reverse_modes = {label: key for key, label in self.view_modes.items()}
        self.config.set("view_start_mode", reverse_modes.get(self.view_mode_var.get(), "1"))
        self.config.set("list_autoclose", "true" if self.list_autoclose_var.get() else "false")
        self.config.set("debug_cli", "true" if self.debug_var.get() else "false")
        self.config.set("rec_parallel_timeshift", "true" if self.rec_parallel_var.get() else "false")

        # Write the config file and close the dialog, signalling success to the caller.
        self.config.save()
        self.result = True
        self.destroy()
