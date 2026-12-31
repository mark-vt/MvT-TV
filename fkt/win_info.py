"""
win_info.py
-----------
Programme information: assignment of DVB-SI/EPG data to the channel,
Now & Next overlay, programme information window and channel logos.

Part of MvT_TV.
"""

from __future__ import annotations

import queue
import re
import time
import tkinter as tk
import unicodedata
from datetime import datetime
from pathlib import Path
from tkinter import ttk

from fkt import mvt_common
from fkt.mvt_common import dprint, tr, zoom_font, zoom_px


class InfoWindowsMixin:
    """Programme information windows of the main application (MvTTV).

    Expects the attributes root, config, dvb, channels, channel_index,
    epg_updates, now_next_* and info_window of the application object.
    """

    # Queue DVB updates from worker threads; Tk calls must stay on the UI thread.
    # Inputs: service_id, service_name, current, following.
    # Returns: None.
    # Purpose: Pass updated programme information to the main user-interface thread.
    def on_now_next(self, service_id: int, service_name: str, current: object,
                    following: object) -> None:
        self.epg_updates.put((service_id, service_name, current, following))

    # Apply queued DVB updates on Tk's main thread.
    # Inputs: none.
    # Returns: None.
    # Purpose: Apply queued programme-guide updates to the visible channel information.
    def process_epg_updates(self) -> None:
        latest = None
        # Drain the queue and keep only the newest update; older ones are obsolete.
        while True:
            try:
                latest = self.epg_updates.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._handle_now_next(*latest)
        # Poll again in 250 ms as long as the main window still exists.
        try:
            if self.root.winfo_exists():
                self.root.after(250, self.process_epg_updates)
        except tk.TclError:
            pass

    # Match DVB service information to the current channel on the UI thread.
    # Inputs: service_id, service_name, current, following.
    # Returns: None.
    # Purpose: Update the programme information shown for the selected channel.
    def _handle_now_next(self, service_id: int, service_name: str,
                         current: object, following: object) -> None:
        if self.channel_index < 0 or self.channel_index >= len(self.channels):
            return
        channel = self.channels[self.channel_index]
        # Once the service is known, ignore EIT data of all other services in
        # the multiplex. Otherwise similar names (e.g. "ZDF" / "ZDFneo") make
        # the overlay switch back and forth and rebuild itself endlessly.
        if channel.service_id is None:
            # Resolves via PMT PID or exact name and stores the result.
            resolved = self.find_service_id()
            if channel.service_id is None and resolved != service_id:
                # Only a partial name match (or nothing) is known: accept it
                # for the service it points to, ignore all others.
                return
        elif service_id != channel.service_id:
            return
        # Refresh the overlay only if it is visible or waiting for EPG data.
        if self.now_next_pending or self.now_next_window is not None:
            self.show_now_next()

    # Debug aid: explain why no programme information could be assigned.
    # Inputs: index.
    # Returns: None.
    # Purpose: Check why a playlist channel has not matched a receiver service.
    def _diagnose_service(self, index: int) -> None:
        if not self.running or index != self.channel_index or index >= len(self.channels):
            return
        channel = self.channels[index]
        service_id = self.find_service_id()
        # Nothing to diagnose if EPG events for the resolved service exist.
        if service_id is not None and self.dvb.events.get(service_id):
            return
        # Log what is known: URL PIDs, PAT, services with EIT data and SDT names.
        names = {sid: name for sid, name in list(self.dvb.service_names.items())}
        dprint(f"[N&N] Keine Programminfo für '{channel.name}' (Service-ID: {service_id}). "
               f"URL-PIDs={sorted(channel.pids)} PAT={dict(self.dvb.pat_programs)} "
               f"EIT-Services={sorted(self.dvb.events)} SDT-Namen={names}", flush=True)

    # Find the best service ID for the selected M3U channel from parsed SDT data.
    # Inputs: none.
    # Returns: int | None.
    # Purpose: Find the receiver service number that matches a playlist channel.
    def find_service_id(self) -> int | None:
        if self.channel_index < 0 or self.channel_index >= len(self.channels):
            return None
        channel = self.channels[self.channel_index]
        # A previously resolved service ID is reused as is.
        if channel.service_id is not None:
            return channel.service_id
        # Most reliable: the M3U URL requests the PMT PID of the service, and the
        # PAT tells which service number that PMT belongs to. This also works for
        # channels whose SDT name differs from the M3U name (e.g. regional
        # variants of the ARD third programmes).
        if channel.pids:
            matches = [program for program, pmt_pid in dict(self.dvb.pat_programs).items()
                       if pmt_pid in channel.pids]
            if len(matches) == 1:
                channel.service_id = matches[0]
                dprint(f"[N&N] '{channel.name}': Service-ID {matches[0]} über PMT-PID "
                       f"(SDT-Name: {self.dvb.service_names.get(matches[0], '?')})", flush=True)
                return matches[0]
        target = self.normalize_name(channel.name)
        names = dict(self.dvb.service_names)
        # Exact name first, then partial match.
        for service_id, name in names.items():
            if target and target == self.normalize_name(name):
                channel.service_id = service_id
                return service_id
        for service_id, name in names.items():
            if target and target in self.normalize_name(name):
                # Partial matches are not stored: the exact entry may still
                # arrive with a later SDT section.
                return service_id
        return None

    # Return a filesystem-friendly normalized sender name for logo lookup.
    # Inputs: name.
    # Returns: str.
    # Purpose: Make a channel name easier to compare by removing formatting differences.
    @staticmethod
    def normalize_name(name: str) -> str:
        text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
        return re.sub(r"[^a-z0-9]+", "", text.lower())

    # Background colour behind the logo in the Now/Next overlay (hex, with or without #).
    # Inputs: none.
    # Returns: str.
    # Purpose: Return the configured background color for channel logos.
    def logo_background(self) -> str:
        value = self.config.get("logo_bg").strip().lstrip("#")
        if re.fullmatch(r"[0-9a-fA-F]{6}", value):
            return "#" + value.upper()
        return "#A0A0A0"

    # Logos are shrunk (subsample) or enlarged (zoom) to about max_width * zoom.
    # Inputs: image, max_width.
    # Returns: tk.PhotoImage.
    # Purpose: Fit a channel logo to the zoomed display size.
    @staticmethod
    def _scaled_logo(image: tk.PhotoImage, max_width: int) -> tk.PhotoImage:
        target = zoom_px(max_width)
        width = image.width()
        # Too wide: shrink by an integer factor; otherwise enlarge only by 2x or more.
        if width > target:
            return image.subsample(max(1, round(width / target)))
        factor = target // max(1, width)
        return image.zoom(factor) if factor >= 2 else image

    # Locate the PNG logo using the SDT/M3U service name, including a normalized fallback.
    # Inputs: service_name, channel_name.
    # Returns: Path | None.
    # Purpose: Find an image file that matches the channel name.
    def find_logo(self, service_name: str, channel_name: str) -> Path | None:
        candidates = [name for name in (service_name, channel_name) if name]
        # Second pass without a trailing " HD" if nothing was found.
        stripped = [re.sub(r"\s+HD$", "", name.strip(), flags=re.IGNORECASE)
                    for name in candidates]
        for name in candidates + [n for n in stripped if n not in candidates]:
            if not name:
                continue
            # Try the exact file name first, then any PNG whose normalized name matches.
            direct = mvt_common.LOGO_DIR / f"{name.strip()}.png"
            if direct.exists():
                return direct
            normalized = self.normalize_name(name)
            for path in mvt_common.LOGO_DIR.glob("*.png"):
                if self.normalize_name(path.stem) == normalized:
                    return path
        return None

    # Display the Now/Next overlay for the configured number of seconds.
    # Inputs: none.
    # Returns: None.
    # Purpose: Display the current and upcoming programmes for the channel.
    def show_now_next(self) -> None:
        service_id = self.find_service_id()
        if service_id is None:
            return
        events = self.dvb.events.get(service_id, [])
        now = datetime.now().astimezone()
        current = None
        following = None
        # Pick the event running now and the earliest event starting later.
        for event in sorted(events, key=lambda e: e["start"]):
            if event["start"] <= now < event["end"]:
                current = event
            elif event["start"] > now and following is None:
                following = event
        service_name = self.dvb.service_names.get(service_id, "") or self.channels[self.channel_index].name
        if current is None and following is None:
            return
        # Inputs: event.
        # Returns: tuple | None.
        # Purpose: Build a comparable key of the displayed event fields.
        def event_key(event: object) -> tuple | None:
            if not event:
                return None
            return (
                event["id"], event["title"], event["start"], event["end"],
                event.get("short_description", ""),
            )

        signature = (service_id, event_key(current), event_key(following))
        # The overlay already shows exactly this content: avoid a needless rebuild.
        if (self.now_next_window is not None
                and self.now_next_window.winfo_exists()
                and signature == self.now_next_signature):
            return
        rebuilt = self.now_next_window is not None
        self.close_now_next()
        dprint(f"[N&N] {'neu aufgebaut' if rebuilt else 'angezeigt'}: "
              f"{service_name} | jetzt={current['title'] if current else '-'} | "
              f"danach={following['title'] if following else '-'}", flush=True)
        win = tk.Toplevel(self.root)
        self.now_next_window = win
        self.now_next_signature = signature
        self.now_next_pending = False
        # Borderless, always-on-top dark overlay window.
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(background="#101010")
        frame = ttk.Frame(win, padding=14)
        frame.pack(fill="both", expand=True)

        logo = self.find_logo(service_name, self.channels[self.channel_index].name)
        # Show the channel logo on the left; unreadable image files are skipped.
        if logo:
            try:
                image = tk.PhotoImage(file=str(logo))
                image = self._scaled_logo(image, 180)
                # The overlay has a fixed logo ceiling, independent of UI zoom.
                shrink = max(1, (max(image.width(), image.height()) + 199) // 200)
                if shrink > 1:
                    image = image.subsample(shrink)
                label_logo = tk.Label(frame, image=image, background=self.logo_background())
                label_logo.image = image
                label_logo.grid(row=0, column=0, rowspan=3, padx=(0, 14), sticky="n")
            except tk.TclError:
                pass

        clock = tk.StringVar()
        # Clock and station name share the same font, the station right of the clock.
        # The station name is passed as plain text: a local StringVar would be
        # garbage-collected after this method returns and the label would turn empty.
        clock_font = zoom_font("Sans", 18, "bold")
        ttk.Label(frame, textvariable=clock, font=clock_font, foreground="#0000CD").grid(
            row=0, column=1, sticky="w",
        )
        ttk.Label(frame, text=service_name, font=clock_font).grid(row=0, column=2, sticky="w", padx=(20, 0))
        progress = None
        # Percentage of the current programme that has already been broadcast.
        if current:
            duration = (current["end"] - current["start"]).total_seconds()
            if duration > 0:
                elapsed = (now - current["start"]).total_seconds()
                progress = max(0, min(100, int(elapsed * 100 / duration)))
        self._add_event_line(frame, 1, tr("Text0100"), current, progress)
        self._add_event_line(frame, 4, tr("Text0101"), following)
        self._update_overlay_clock(clock)

        # Place the overlay at the bottom left of the main window.
        self.root.update_idletasks()
        x = self.root.winfo_rootx() + 25
        y = self.root.winfo_rooty() + self.root.winfo_height() - win.winfo_reqheight() - 70
        win.geometry(f"{win.winfo_reqwidth()}x{win.winfo_reqheight()}+{x}+{y}")
        # Auto-close after the configured number of seconds.
        timeout = max(1, int(self.config.get("now_next_timeout"))) * 1000
        if rebuilt and self.now_next_shown_at is not None:
            # A rebuild must not restart the timer, otherwise the overlay
            # would never disappear while updates keep arriving.
            elapsed = int((time.monotonic() - self.now_next_shown_at) * 1000)
            timeout = max(300, timeout - elapsed)
        else:
            self.now_next_shown_at = time.monotonic()
        self.now_next_after_id = self.root.after(timeout, self.close_now_next)

    # Toggle a persistent detail window for the event currently on air.
    # Inputs: none.
    # Returns: None.
    # Purpose: Show or hide the detailed programme information window.
    def toggle_program_info(self) -> None:
        # Second press closes an already open window.
        if self.info_window is not None and self.info_window.winfo_exists():
            self.close_program_info()
            return

        service_id = self.find_service_id()
        now = datetime.now().astimezone()
        current = None
        following = None
        # Find the running event and the earliest upcoming one (events may be unsorted).
        if service_id is not None:
            for event in self.dvb.events.get(service_id, []):
                if event["start"] <= now < event["end"]:
                    current = event
                elif event["start"] > now and (
                    following is None or event["start"] < following["start"]
                ):
                    following = event
        # Prefer the SDT name, then the playlist name, then a generic fallback text.
        service_name = (
            self.dvb.service_names.get(service_id, "") if service_id is not None else ""
        ) or (self.channels[self.channel_index].name if self.channels else tr("Text0102"))

        # Reuse the last window geometry only if it has the full "WxH+X+Y" form.
        saved_geometry = self.config.get("info_geometry").strip()
        has_saved_geometry = re.fullmatch(r"\d+x\d+[+-]\d+[+-]\d+", saved_geometry) is not None
        # Create the resizable, always-on-top detail window.
        win = tk.Toplevel(self.root)
        self.info_window = win
        win.title(tr("Text0103"))
        win.attributes("-topmost", True)
        win.configure(background="#101010")
        win.minsize(500, 350)
        win.resizable(True, True)
        win.protocol("WM_DELETE_WINDOW", self.close_program_info)
        # Re-apply the saved geometry once after mapping, since the window
        # manager may reposition the window when it first appears.
        if has_saved_geometry:
            # Inputs: _event.
            # Returns: None.
            # Purpose: Restore the saved geometry once when the window is first mapped.
            def restore_geometry(_event: tk.Event) -> None:
                win.unbind("<Map>", restore_binding_id)
                win.after_idle(lambda: win.geometry(saved_geometry))

            restore_binding_id = win.bind("<Map>", restore_geometry, add="+")
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill="both", expand=True)

        logo = self.find_logo(service_name, self.channels[self.channel_index].name)
        # Show the channel logo on the left; unreadable image files are skipped.
        if logo:
            try:
                image = tk.PhotoImage(file=str(logo))
                image = self._scaled_logo(image, 150)
                label_logo = tk.Label(frame, image=image, background=self.logo_background())
                label_logo.image = image
                label_logo.grid(row=0, column=0, rowspan=3, padx=(0, 16), sticky="n")
            except tk.TclError:
                pass

        # Header labels go into the first column if there is no logo.
        content_column = 1 if logo else 0
        ttk.Label(frame, text=tr("Text0103"), font=zoom_font("Sans", 10, "bold")).grid(
            row=0, column=content_column, sticky="w"
        )
        ttk.Label(frame, text=service_name, font=zoom_font("Sans", 14, "bold")).grid(
            row=1, column=content_column, sticky="w", pady=(2, 8)
        )
        frame.columnconfigure(content_column, weight=1)
        frame.rowconfigure(2, weight=1)
        # Scrollable, word-wrapped text area that grows with the window.
        text_frame = ttk.Frame(frame)
        text_frame.grid(row=2, column=content_column, sticky="nsew", pady=(4, 0))
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)
        info_text = tk.Text(
            text_frame, wrap="word", width=88, height=20,
            font=zoom_font("Sans", 15), padx=10, pady=8,
            background="#181818", foreground="#eeeeee",
            insertbackground="#eeeeee", relief="flat", borderwidth=0,
            spacing1=2, spacing3=5,
        )
        info_scrollbar = ttk.Scrollbar(
            text_frame, orient="vertical", command=info_text.yview,
        )
        info_text.configure(yscrollcommand=info_scrollbar.set)
        info_text.grid(row=0, column=0, sticky="nsew")
        info_scrollbar.grid(row=0, column=1, sticky="ns")
        # Text styles for section headings, titles, times and short descriptions.
        info_text.tag_configure("section", font=zoom_font("Sans", 11, "bold"), foreground="#f0c75e")
        info_text.tag_configure("title", font=zoom_font("Sans", 19, "bold"), foreground="#ffffff")
        info_text.tag_configure("time", font=zoom_font("Sans", 12, "bold"), foreground="#c8c8c8")
        info_text.tag_configure("short_description", font=zoom_font("Sans", 12, "bold"))

        # Inputs: label, event, missing.
        # Returns: None.
        # Purpose: Append one programme section (time, title, descriptions) to the text area.
        def add_event_section(label: str, event: object, missing: str) -> None:
            info_text.insert("end", label + "\n", "section")
            if event is None:
                info_text.insert("end", missing + "\n\n")
                return
            # Collect the display fields of the event.
            event_title = str(event.get("title", tr("Text0104")))
            event_time = (
                f"{event['start'].strftime('%H:%M')} – "
                f"{event['end'].strftime('%H:%M')}"
            )
            event_description = str(event.get("description", "")).strip()
            short_description = str(event.get("short_description", "")).strip()
            # Write time and title on one line, then short and long description.
            info_text.insert("end", event_time + "  ", "time")
            info_text.insert("end", event_title + "\n", "title")
            if short_description:
                info_text.insert("end", short_description + "\n", "short_description")
            info_text.insert(
                "end",
                (event_description or tr("Text0105")) + "\n\n",
            )

        # Fill in Now and Next, then make the text read-only.
        add_event_section(
            tr("Text0100"), current,
            tr("Text0106"),
        )
        add_event_section(
            tr("Text0107"), following,
            tr("Text0108"),
        )
        info_text.configure(state="disabled")

        # Close button plus Escape and "i" as keyboard shortcuts for closing.
        ttk.Button(frame, text=tr("Text0109"), command=self.close_program_info).grid(
            row=3, column=content_column, sticky="e", pady=(12, 0)
        )
        win.bind("<Escape>", self.close_program_info_event)
        win.bind("<KeyPress-i>", self.close_program_info_event)
        win.bind("<KeyPress-I>", self.close_program_info_event)

        self.root.update_idletasks()
        # Use the saved geometry, or size the window to its content (limited to
        # the screen) and centre it horizontally in the upper third of the main window.
        if has_saved_geometry:
            win.geometry(saved_geometry)
        else:
            width = min(max(zoom_px(700), win.winfo_reqwidth()), max(500, self.root.winfo_screenwidth() - 80))
            height = min(max(zoom_px(500), win.winfo_reqheight()), max(400, self.root.winfo_screenheight() - 100))
            x = self.root.winfo_rootx() + max(20, (self.root.winfo_width() - width) // 2)
            y = self.root.winfo_rooty() + max(20, (self.root.winfo_height() - height) // 3)
            win.geometry(f"{width}x{height}+{x}+{y}")

    # Close the persistent programme detail window, if it is open.
    # Inputs: none.
    # Returns: None.
    # Purpose: Close the detailed programme information window.
    def close_program_info(self) -> None:
        if self.info_window is not None:
            # Persist the current window geometry for the next opening.
            try:
                geometry = self.info_window.geometry()
            except tk.TclError:
                geometry = ""
            if re.fullmatch(r"\d+x\d+[+-]\d+[+-]\d+", geometry):
                self.config.set("info_geometry", geometry)
                self.config.save()
            try:
                self.info_window.destroy()
            except tk.TclError:
                pass
            self.info_window = None

    # Inputs: _event.
    # Returns: str.
    # Purpose: Close the programme information window after a user event.
    def close_program_info_event(self, _event: tk.Event) -> str:
        self.close_program_info()
        return "break"

    # Add one Now/Next event line to the overlay.
    # Inputs: parent, row, label, event, progress.
    # Returns: None.
    # Purpose: Add one programme line with its label to the Now/Next overlay.
    def _add_event_line(self, parent: tk.Misc, row: int, label: str, event: object,
                        progress: int | None = None) -> None:
        # Line text: "HH:MM – HH:MM   Title", or a placeholder without an event.
        if not event:
            text = tr("Text0110")
        else:
            text = f"{event['start'].strftime('%H:%M')} – {event['end'].strftime('%H:%M')}   {event['title']}"
        ttk.Label(parent, text=label, width=8, font=zoom_font("Sans", 10, "bold")).grid(row=row, column=1, sticky="w")
        ttk.Label(parent, text=text, font=zoom_font("Sans", 17)).grid(row=row, column=2, sticky="w", padx=(20, 0))
        # Below the line: progress percentage under the label, short description under the text.
        if progress is not None:
            ttk.Label(parent, text=f"{progress} %", font=zoom_font("Sans", 14)).grid(
                row=row + 1, column=1, sticky="w", pady=(0, 4),
            )
        if event:
            short_description = str(event.get("short_description", "")).strip()
            if short_description:
                ttk.Label(
                    parent, text=short_description, font=zoom_font("Sans", 14),
                    wraplength=zoom_px(700), justify="left",
                ).grid(row=row + 1, column=2, sticky="w", padx=(20, 0), pady=(2, 8))

    # Keep the displayed clock current while the Now/Next overlay is visible.
    # Inputs: variable.
    # Returns: None.
    # Purpose: Refresh the clock shown in the information window.
    def _update_overlay_clock(self, variable: tk.StringVar) -> None:
        if self.now_next_window is None or not self.now_next_window.winfo_exists():
            return
        variable.set(datetime.now().strftime("%H:%M"))
        self.root.after(1000, lambda: self._update_overlay_clock(variable))

    # Close the Now/Next overlay and cancel its pending timeout.
    # Inputs: none.
    # Returns: None.
    # Purpose: Close the current and next programme display.
    def close_now_next(self) -> None:
        # Cancel the auto-close timer, then destroy the overlay window.
        if self.now_next_after_id is not None:
            try:
                self.root.after_cancel(self.now_next_after_id)
            except tk.TclError:
                pass
            self.now_next_after_id = None
        if self.now_next_window is not None:
            try:
                self.now_next_window.destroy()
            except tk.TclError:
                pass
            self.now_next_window = None
        self.now_next_signature = None
