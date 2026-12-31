"""
win_geometry.py
---------------
Window geometry: position relative to an anchor corner, compensation of
window manager offsets, window modes (normal/maximised/fullscreen) and
tooltips.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import tkinter as tk

from fkt.mvt_common import zoom_px

# Corner of the main window (and of the screen) that serves as the anchor point.
WINDOW_ANCHORS = {
    "top-left": "Text0226",
    "top-right": "Text0227",
    "bottom-left": "Text0228",
    "bottom-right": "Text0229",
}


# Tk geometry string "WxH+X+Y" (positions may be negative on multi-monitor setups).
GEOMETRY_RE = re.compile(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)")


# Inputs: geometry, anchor, screen_w, screen_h.
# Returns: tuple (width, height, margin_x, margin_y), or None if the geometry cannot be parsed.
# Purpose: (width, height, margin_x, margin_y): distance of the window corner `anchor` from the same corner of the screen.
def margins_from_geometry(geometry: str, anchor: str, screen_w: int, screen_h: int):
    """(width, height, margin_x, margin_y): distance of the window corner `anchor`
    from the same corner of the screen."""
    match = GEOMETRY_RE.fullmatch(geometry.strip())
    if not match:
        return None
    width, height, x, y = (int(value) for value in match.groups())
    # Right/bottom anchors measure the distance from the right/bottom screen edge.
    margin_x = screen_w - (x + width) if anchor.endswith("right") else x
    margin_y = screen_h - (y + height) if anchor.startswith("bottom") else y
    return width, height, margin_x, margin_y


# Inputs: width, height, margin_x, margin_y, anchor, screen_w, screen_h.
# Returns: str.
# Purpose: Convert saved screen-corner distances into the window position and size.
def geometry_from_margins(width: int, height: int, margin_x: int, margin_y: int,
                          anchor: str, screen_w: int, screen_h: int) -> str:
    # Right/bottom anchors count the margin back from the right/bottom screen edge.
    x = screen_w - margin_x - width if anchor.endswith("right") else margin_x
    y = screen_h - margin_y - height if anchor.startswith("bottom") else margin_y
    # Keep the title bar reachable if the screen is smaller than when saved.
    x = min(max(x, 100 - width), screen_w - 100)
    y = min(max(y, 0), screen_h - 60)
    return f"{width}x{height}+{x}+{y}"



class WindowGeometryMixin:
    """Window position and window modes of the main application (MvTTV)."""

    # ----- compensate window manager position offsets -----------------------
    # Inputs: geometry, offset.
    # Returns: str.
    # Purpose: Subtract the learned window-manager offset from a geometry's position (unparsable input is returned unchanged).
    @staticmethod
    def shifted_geometry(geometry: str, offset: tuple[int, int]) -> str:
        match = GEOMETRY_RE.fullmatch(geometry.strip())
        if not match:
            return geometry
        width, height, x, y = (int(value) for value in match.groups())
        return f"{width}x{height}+{x - offset[0]}+{y - offset[1]}"

    # Inputs: none.
    # Returns: tuple[int, int].
    # Purpose: Read the learned window-manager position offset "x,y" from the settings ((0, 0) if invalid).
    def load_window_offset(self) -> tuple[int, int]:
        match = re.fullmatch(r"(-?\d+)\s*,\s*(-?\d+)", self.config.get("window_offset").strip())
        return (int(match.group(1)), int(match.group(2))) if match else (0, 0)

    # Compare the position the window manager really reports with the requested
    # one and correct the window (once) if they differ.
    # Inputs: attempt.
    # Returns: None.
    # Purpose: Learn the window manager's position offset, persist it and move the window to the intended spot.
    def calibrate_window_position(self, attempt: int = 0) -> None:
        if self.window_mode != 1:
            return
        # Wait (up to ~2 s) until the window is mapped; before that the reported position is meaningless.
        if attempt < 10 and not self.root.winfo_ismapped():
            self.root.after(200, lambda: self.calibrate_window_position(attempt + 1))
            return
        # Measure the deviation between the requested and the actual window position.
        wanted = GEOMETRY_RE.fullmatch(self.intended_geometry.strip())
        actual = GEOMETRY_RE.fullmatch(self.root.geometry().strip())
        if not wanted or not actual:
            return
        want_x, want_y = int(wanted.group(3)), int(wanted.group(4))
        error_x = int(actual.group(3)) - want_x
        error_y = int(actual.group(4)) - want_y
        if (error_x == 0 and error_y == 0) or abs(error_x) > 150 or abs(error_y) > 150:
            return                      # exact, or the user moved the window meanwhile
        # Accumulate the error into the stored offset (clamped to +-150 px), save it and reposition.
        offset_x = max(-150, min(150, self.window_offset[0] + error_x))
        offset_y = max(-150, min(150, self.window_offset[1] + error_y))
        self.window_offset = (offset_x, offset_y)
        self.config.set("window_offset", f"{offset_x},{offset_y}")
        self.config.save()
        self.root.geometry(f"+{want_x - offset_x}+{want_y - offset_y}")

    # ----- window position relative to the anchor corner --------------------
    # Inputs: none.
    # Returns: str.
    # Purpose: Return the selected corner used to position the application window.
    def window_anchor(self) -> str:
        anchor = self.config.get("window_anchor").strip().lower()
        return anchor if anchor in WINDOW_ANCHORS else "top-right"

    # Saved size and distances to the anchor corner -> geometry for this screen.
    # Inputs: none.
    # Returns: str.
    # Purpose: Choose the saved or default size and position for the main window.
    def initial_geometry(self) -> str:
        size = re.fullmatch(r"(\d+)x(\d+)", self.config.get("window_size").strip())
        margin = re.fullmatch(r"(-?\d+)\s*,\s*(-?\d+)", self.config.get("window_margin").strip())
        # Prefer the anchor-relative values; fall back to the raw stored geometry string.
        if size and margin:
            return geometry_from_margins(
                int(size.group(1)), int(size.group(2)), int(margin.group(1)), int(margin.group(2)),
                self.window_anchor(), self.root.winfo_screenwidth(), self.root.winfo_screenheight(),
            )
        return self.config.get("window_geometry")

    # Inputs: geometry.
    # Returns: None.
    # Purpose: Save the current window position relative to its selected screen corner.
    def remember_window_position(self, geometry: str) -> None:
        self.config.set("window_geometry", geometry)
        # Additionally store size and corner distances so the position survives screen size changes.
        parsed = margins_from_geometry(geometry, self.window_anchor(),
                                       self.root.winfo_screenwidth(), self.root.winfo_screenheight())
        if parsed:
            width, height, margin_x, margin_y = parsed
            self.config.set("window_size", f"{width}x{height}")
            self.config.set("window_margin", f"{margin_x},{margin_y}")

    # ----- window modes ---------------------------------------------------
    # Inputs: flag.
    # Returns: None.
    # Purpose: Maximize or restore the application window.
    def _set_zoomed(self, flag: bool) -> None:
        # X11 uses the "-zoomed" attribute; other platforms only support state("zoomed").
        try:
            self.root.attributes("-zoomed", flag)
        except tk.TclError:
            try:
                self.root.state("zoomed" if flag else "normal")
            except tk.TclError:
                pass

    # Inputs: visible.
    # Returns: None.
    # Purpose: Show or hide the playback controls.
    def _show_controls(self, visible: bool) -> None:
        if visible:
            self.middle.pack_configure(padx=5, pady=5)
            self.controls.pack(fill="x", after=self.middle)
        else:
            self.controls.pack_forget()
            self.middle.pack_configure(padx=0, pady=0)

    # 1 = normal window, 2 = maximized with all window elements,
    # 3 = true fullscreen showing only the video.
    # Inputs: mode.
    # Returns: None.
    # Purpose: Apply the selected window size and display mode.
    def set_window_mode(self, mode: int) -> None:
        if mode == self.window_mode:
            return
        # Remember the normal window geometry so it can be restored later.
        if self.window_mode == 1:
            self.normal_geometry = self.root.geometry()
        # Switch the WM state; controls are toggled before resizing so the layout settles first.
        if mode == 1:
            self.root.attributes("-fullscreen", False)
            self._set_zoomed(False)
            self._show_controls(True)
            self.root.update_idletasks()
            self.root.geometry(self.shifted_geometry(self.normal_geometry, self.window_offset))
        elif mode == 2:
            self.root.attributes("-fullscreen", False)
            self._show_controls(True)
            self.root.update_idletasks()
            self._set_zoomed(True)
        else:
            self._set_zoomed(False)
            self._show_controls(False)
            self.root.update_idletasks()
            self.root.attributes("-fullscreen", True)
        self.window_mode = mode
        # Cancel any pending pointer-hide timer from the previous mode.
        if getattr(self, "_pointer_hide_after_id", None) is not None:
            self.root.after_cancel(self._pointer_hide_after_id)
            self._pointer_hide_after_id = None
        # Hide the pointer in maximized and fullscreen modes until it moves.
        timeout_ms = self._cursor_timeout_ms()
        if mode in (2, 3):
            self.root.configure(cursor="none" if timeout_ms else "")
        else:
            self.root.configure(cursor="")
        # Bind the global motion handler only once that re-shows the pointer.
        if mode in (2, 3) and not getattr(self, "_pointer_motion_bound", False):
            self.root.bind_all("<Motion>", self._show_pointer_on_motion, add="+")
            self._pointer_motion_bound = True
        self.root.focus_set()

    # Inputs: _event.
    # Returns: None.
    # Purpose: Show the pointer on movement and restart the configured idle timer.
    def _show_pointer_on_motion(self, _event: tk.Event) -> None:
        timeout_ms = self._cursor_timeout_ms()
        if self.window_mode in (2, 3) and timeout_ms:
            self.root.configure(cursor="")
            if getattr(self, "_pointer_hide_after_id", None) is not None:
                self.root.after_cancel(self._pointer_hide_after_id)
            self._pointer_hide_after_id = self.root.after(
                timeout_ms, self._hide_pointer_if_idle
            )

    # Inputs: none.
    # Returns: int.
    # Purpose: Return the configured cursor idle delay in milliseconds, or zero when disabled.
    def _cursor_timeout_ms(self) -> int:
        # Invalid or missing setting falls back to the default of 7 seconds.
        try:
            timeout_s = int(self.config.get("cursor_timeout_s"))
        except (ValueError, TypeError, AttributeError):
            timeout_s = 7
        return max(0, timeout_s) * 1000

    # Inputs: none.
    # Returns: None.
    # Purpose: Hide the pointer after the idle timer fired, if still in maximized/fullscreen mode.
    def _hide_pointer_if_idle(self) -> None:
        self._pointer_hide_after_id = None
        if self.window_mode in (2, 3) and self._cursor_timeout_ms() > 0:
            self.root.configure(cursor="none")

    # Key "f": normal window -> maximized -> true fullscreen -> normal window.
    # Inputs: none.
    # Returns: None.
    # Purpose: Switch between full-screen and windowed display.
    def toggle_fullscreen(self) -> None:
        self.set_window_mode(self.window_mode % 3 + 1)

    # ESC: close overlays first, then leave the fullscreen modes.
    # Inputs: none.
    # Returns: None.
    # Purpose: Leave full-screen mode when the Escape key is pressed.
    def on_escape(self) -> None:
        # Undo only the topmost thing: number entry, then overlays, then the window mode.
        if self.number_buffer:
            self.clear_number_buffer()
        elif self.now_next_window is not None:
            self.close_now_next()
        elif self.info_window is not None:
            self.close_program_info()
        elif self.list_frame is not None:
            self.close_channel_list()
        elif self.window_mode != 1:
            self.set_window_mode(1)



class ToolTip:
    """Tooltip that appears when the pointer rests on a widget for a while."""

    # Inputs: widget, text_provider, duration_provider, delay_ms.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, widget: tk.Misc, text_provider: callable,
                 duration_provider: callable, delay_ms: int = 2000) -> None:
        self.widget = widget
        self.text_provider = text_provider
        self.duration_provider = duration_provider
        self.delay_ms = delay_ms
        self.window: tk.Toplevel | None = None
        self.show_id: str | None = None
        self.hide_id: str | None = None
        # Start the delay on hover; any leave/click/destroy cancels the tooltip.
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._cancel, add="+")
        widget.bind("<ButtonPress>", self._cancel, add="+")
        widget.bind("<Destroy>", self._cancel, add="+")

    # Inputs: _event.
    # Returns: None.
    # Purpose: Schedule a help tooltip to appear after a short delay.
    def _schedule(self, _event: object = None) -> None:
        self._cancel()
        if self._duration() <= 0:
            return  # display time 0 disables tooltips
        self.show_id = self.widget.after(self.delay_ms, self._show)

    # Inputs: none.
    # Returns: None.
    # Purpose: Display the help tooltip beside its widget.
    def _show(self) -> None:
        self.show_id = None
        text = self.text_provider()
        if not text:
            return
        # Borderless, always-on-top popup window holding the tooltip label.
        window = tk.Toplevel(self.widget)
        window.wm_overrideredirect(True)
        try:
            window.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(window, text=text, background="#ffffe0", foreground="#000000",
                 relief="solid", borderwidth=1, padx=6, pady=2,
                 wraplength=zoom_px(420), justify="left").pack()
        # Center the tooltip horizontally just above the widget, then auto-hide after the display time.
        window.update_idletasks()
        x = self.widget.winfo_rootx() + (self.widget.winfo_width() - window.winfo_reqwidth()) // 2
        y = self.widget.winfo_rooty() - window.winfo_reqheight() - 4
        window.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.window = window
        self.hide_id = self.widget.after(max(200, int(self._duration() * 1000)), self._cancel)

    # Inputs: none.
    # Returns: float.
    # Purpose: Configured display time in seconds (0 = tooltips off).
    def _duration(self) -> float:
        try:
            return float(self.duration_provider())
        except (TypeError, ValueError):
            return 3.0

    # Inputs: _event.
    # Returns: None.
    # Purpose: Cancel a pending tooltip and hide it if it is visible.
    def _cancel(self, _event: object = None) -> None:
        # Stop both pending timers (show and auto-hide).
        for attribute in ("show_id", "hide_id"):
            after_id = getattr(self, attribute)
            if after_id is not None:
                try:
                    self.widget.after_cancel(after_id)
                except tk.TclError:
                    pass
                setattr(self, attribute, None)
        # Destroy a visible tooltip; the widget may already be gone during shutdown.
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
            self.window = None
