"""
win_chlist.py
-------------
Channel list panel with deferred search (used to watch or to record a channel).

Part of MvT_TV.
"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

from fkt import mvt_common
from fkt.mvt_common import zoom_px


class ChannelListMixin:
    """Channel list of the main application (MvTTV)."""

    # ----- channel list ---------------------------------------------------
    # Inputs: none.
    # Returns: None.
    # Purpose: Show or hide the channel list.
    def toggle_channel_list(self) -> None:
        if self.list_frame is not None:
            self.close_channel_list()
        else:
            self.open_channel_list()

    # Inputs: none.
    # Returns: None.
    # Purpose: Open the channel list beside the player.
    def open_channel_list(self) -> None:
        if self.list_frame is not None or not self.channels:
            return
        # Width and font size from the settings, scaled by the zoom; invalid values use defaults.
        try:
            width = zoom_px(max(50, int(self.config.get("list_width"))))
            size = max(1, round(max(6, int(self.config.get("list_font_size"))) * mvt_common.ZOOM))
        except ValueError:
            width, size = zoom_px(120), max(1, round(12 * mvt_common.ZOOM))
        # List panel on the right edge with a scrollbar, a channel listbox and a search entry above it.
        family = tkfont.nametofont("TkDefaultFont").actual("family")
        frame = tk.Frame(self.middle, width=width, background="#1b1b1b")
        # Packed before the video so the list keeps its width and the video shrinks.
        frame.pack(side="right", fill="y", before=self.video_frame)
        frame.pack_propagate(False)
        scrollbar = ttk.Scrollbar(frame, orient="vertical")
        listbox = tk.Listbox(
            frame, font=(family, size), activestyle="none", exportselection=False,
            background="#1b1b1b", foreground="#e8e8e8", selectbackground="#2f6fb5",
            selectforeground="#ffffff", borderwidth=0, highlightthickness=0,
            yscrollcommand=scrollbar.set,
        )
        search = tk.Entry(
            frame, textvariable=self.channel_search_var,
            font=(family, size, "bold"),
            background="#fff2b3", foreground="#181818",
            insertbackground="#181818", relief="flat", borderwidth=0,
            highlightthickness=2, highlightbackground="#d49b00",
            highlightcolor="#f0b400",
        )
        # Keep Tk's Entry editing bindings and global observers, but omit the
        # root bind tag where the application's keyboard shortcuts live.
        search_tags = search.bindtags()
        search.bindtags((search_tags[0], search_tags[1], search_tags[-1]))
        # Lay out search entry, scrollbar and list, then remember the widgets for later access.
        search.pack(side="top", fill="x", padx=4, pady=(4, 2))
        scrollbar.configure(command=listbox.yview)
        scrollbar.pack(side="right", fill="y")
        listbox.pack(side="left", fill="both", expand=True)
        self.list_frame = frame
        self.channel_listbox = listbox
        self.channel_search_entry = search
        # Start with an empty search showing all channels.
        self.channel_search_var.set("")
        self.channel_list_indices = list(range(len(self.channels)))
        self._render_channel_list()

        # Wait until typing pauses before applying the case-insensitive filter.
        # Inputs: _event.
        # Returns: None.
        # Purpose: (Re)start the 2-second timer that applies the search text.
        def schedule_search(_event: object = None) -> None:
            if self.channel_search_after_id is not None:
                self.root.after_cancel(self.channel_search_after_id)
            self.channel_search_after_id = self.root.after(2000, self._apply_channel_search)

        # Inputs: delta.
        # Returns: str.
        # Purpose: Move the list selection by delta rows, clamped to the first/last row.
        def move(delta: int) -> str:
            # Nothing to select while the filter matches no channel.
            if not self.channel_list_indices:
                return "break"
            selection = listbox.curselection()
            # Without a selection start just outside the list so the first step lands on the first/last row.
            current = selection[0] if selection else (-1 if delta > 0 else len(self.channel_list_indices))
            target = max(0, min(len(self.channel_list_indices) - 1, current + delta))
            listbox.selection_clear(0, "end")
            listbox.selection_set(target)
            listbox.activate(target)
            listbox.see(target)
            return "break"

        # Inputs: _event.
        # Returns: str.
        # Purpose: Arrow up on the first row moves the focus back into the search entry.
        def move_up_from_first(_event: object = None) -> str:
            selection = listbox.curselection()
            if selection and selection[0] == 0:
                listbox.selection_clear(0, "end")
                search.focus_set()
                return "break"
            return move(-1)

        # Inputs: _event.
        # Returns: str.
        # Purpose: Arrow down in the search entry jumps to the first row of the list.
        def move_down_from_search(_event: object = None) -> str:
            if self.channel_list_indices:
                listbox.focus_set()
                listbox.selection_clear(0, "end")
                listbox.selection_set(0)
                listbox.activate(0)
                listbox.see(0)
            else:
                listbox.focus_set()
            return "break"

        # Inputs: _event.
        # Returns: str.
        # Purpose: Watch or record the channel of the selected list row.
        def choose(_event: object = None) -> str:
            selection = listbox.curselection()
            if selection:
                self.choose_list_channel(self.channel_list_indices[selection[0]])
            return "break"

        # Inputs: event.
        # Returns: str.
        # Purpose: Apply the item that the user clicked.
        def choose_clicked(event: tk.Event) -> str:
            row = listbox.nearest(event.y)
            if 0 <= row < len(self.channel_list_indices):
                self.choose_list_channel(self.channel_list_indices[row])
            return "break"

        # Inputs: _event.
        # Returns: str.
        # Purpose: Close the channel list (key handler that stops further event processing).
        def close(_event: object = None) -> str:
            self.close_channel_list()
            return "break"

        # Keyboard and mouse bindings of the list: navigate, choose, close.
        listbox.bind("<Up>", move_up_from_first)
        listbox.bind("<Down>", lambda _event: move(1))
        listbox.bind("<Return>", choose)
        listbox.bind("<KP_Enter>", choose)
        listbox.bind("<Double-Button-1>", choose_clicked)
        listbox.bind("<Escape>", close)
        listbox.bind("<Button-3>", close)
        # The configured channel-list shortcut also closes the list from inside it.
        key = self.config.get("key_channel_list").strip()
        if key:
            sequence = key if key.startswith("<") else f"<{key}>"
            listbox.bind(sequence, close)
            search.bind(sequence, close)
            # Also bind the Shift variant, since Tk distinguishes "l" from "L".
            if key.lower() == "control-l":
                listbox.bind("<Control-L>", close)
                search.bind("<Control-L>", close)
        self._sync_list_selection()
        # Search entry bindings: deferred filtering, choose, jump into the list, close.
        search.bind("<KeyRelease>", schedule_search)
        search.bind("<Return>", choose)
        search.bind("<Down>", move_down_from_search)
        search.bind("<Escape>", close)
        search.focus_set()

    # Inputs: none.
    # Returns: None.
    # Purpose: Refresh the visible channel rows using the current deferred search text.
    def _apply_channel_search(self) -> None:
        # Timer fired: forget its id; the list may have been closed meanwhile.
        self.channel_search_after_id = None
        if self.channel_listbox is None:
            return
        # Keep the original channel indices of all channels whose name contains the query.
        query = self.channel_search_var.get().casefold().strip()
        self.channel_list_indices = [
            index for index, channel in enumerate(self.channels)
            if not query or query in channel.name.casefold()
        ]
        self._render_channel_list()

    # Inputs: none.
    # Returns: None.
    # Purpose: Fill the listbox with the filtered channels, showing their 1-based channel numbers.
    def _render_channel_list(self) -> None:
        listbox = self.channel_listbox
        if listbox is None:
            return
        listbox.delete(0, "end")
        for index in self.channel_list_indices:
            listbox.insert("end", f" {index + 1}  {self.channels[index].name}")
        self._sync_list_selection()

    # Inputs: none.
    # Returns: None.
    # Purpose: Close the channel list.
    def close_channel_list(self) -> None:
        if self.list_frame is None:
            return
        # Drop a pending deferred search and reset the search and list purpose for the next opening.
        if self.channel_search_after_id is not None:
            self.root.after_cancel(self.channel_search_after_id)
            self.channel_search_after_id = None
        self.channel_search_var.set("")
        self.list_purpose = "watch"
        # Destroy the panel (may already be gone) and clear all references to its widgets.
        try:
            self.list_frame.destroy()
        except tk.TclError:
            pass
        self.list_frame = None
        self.channel_listbox = None
        self.channel_search_entry = None
        self.channel_list_indices = []
        self.root.focus_set()

    # Highlight the running channel in the open list.
    # Inputs: none.
    # Returns: None.
    # Purpose: Highlight the channel that is currently playing.
    def _sync_list_selection(self) -> None:
        listbox = self.channel_listbox
        if listbox is None:
            return
        listbox.selection_clear(0, "end")
        # The running channel may be filtered out by the search.
        try:
            row = self.channel_list_indices.index(self.channel_index)
        except ValueError:
            return
        listbox.selection_set(row)
        listbox.activate(row)
        listbox.see(row)

    # Inputs: index.
    # Returns: None.
    # Purpose: Tune the channel selected in the channel list.
    def choose_list_channel(self, index: int) -> None:
        if not (0 <= index < len(self.channels)):
            return
        # Opened via the record shortcut: record the chosen channel instead of switching to it.
        if self.list_purpose == "record":
            self.close_channel_list()
            self._start_recording(self.channels[index])
            return
        # Watching: optionally close the list, then tune; keep the highlight if the list stays open.
        autoclose = self.config.get("list_autoclose").lower() == "true"
        if autoclose:
            self.close_channel_list()
        self.start_channel(index)
        if not autoclose:
            self._sync_list_selection()
