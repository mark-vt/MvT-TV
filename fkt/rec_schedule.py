"""
rec_schedule.py
---------------
Recording schedule: up to 16 programmed recordings (once or every week),
global Pre-Rec/Post-Rec margins, the calculation of the due recordings and
the window in which the schedule is edited.

Part of MvT_TV.
"""

from __future__ import annotations

import calendar
import json
import re
import tkinter as tk
from dataclasses import asdict, dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable

from fkt.mvt_common import dprint, tr

# Maximum number of schedule rows and the allowed Pre-/Post-Rec range in minutes.
MAX_ENTRIES = 16
MARGIN_MIN, MARGIN_MAX = 0, 120


@dataclass
class ScheduleEntry:
    """One programmed recording as entered by the user."""

    date: str = ""
    start: str = ""
    end: str = ""
    title: str = ""
    channel: str = ""
    weekly: bool = False

    # Inputs: none.
    # Returns: bool.
    # Purpose: True if nothing was entered in this row.
    def is_empty(self) -> bool:
        return not any((self.date.strip(), self.start.strip(), self.end.strip(),
                        self.title.strip(), self.channel.strip()))


# Inputs: text.
# Returns: date | None.
# Purpose: Parse "31.12.2026", "31.12.26" or "2026-12-31".
def parse_date(text: str) -> date | None:
    text = text.strip()
    # Try the German long/short year forms, then ISO format.
    for pattern in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    return None


# Inputs: text.
# Returns: dtime | None.
# Purpose: Parse "20:15", "20.15" or "2015".
def parse_time(text: str) -> dtime | None:
    # Accept "." as separator and digits-only input such as "2015" or "915".
    text = text.strip().replace(".", ":")
    if text.isdigit() and len(text) in (3, 4):
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        return datetime.strptime(text, "%H:%M").time()
    except ValueError:
        return None


# Inputs: entry.
# Returns: tuple[datetime, datetime] | None.
# Purpose: Begin and end of the first occurrence; an end time at or before
#          the start time lies on the next day.
def entry_times(entry: ScheduleEntry) -> tuple[datetime, datetime] | None:
    # All three fields must parse; otherwise the row has no valid times.
    day, start, end = parse_date(entry.date), parse_time(entry.start), parse_time(entry.end)
    if day is None or start is None or end is None:
        return None
    begin = datetime.combine(day, start)
    finish = datetime.combine(day, end)
    # End at or before start: the programme runs past midnight.
    if finish <= begin:
        finish += timedelta(days=1)
    return begin, finish


# Inputs: entry, now.
# Returns: bool.
# Purpose: True if a one-time entry lies in the past (date before today or
#          end already reached); weekly entries repeat and are never past.
def entry_is_past(entry: ScheduleEntry, now: datetime) -> bool:
    if entry.weekly or entry.is_empty():
        return False
    # A past date counts even if the times are still incomplete.
    day = parse_date(entry.date)
    if day is not None and day < now.date():
        return True
    times = entry_times(entry)
    return times is not None and times[1] <= now


# Colour of the text of entries that lie in the past.
PAST_FOREGROUND = "#d06060"


# Inputs: entry, channels.
# Returns: str | None.
# Purpose: Error text for an incomplete or invalid row (None = valid or empty).
def entry_problem(entry: ScheduleEntry, channels: list[str]) -> str | None:
    # Empty rows are allowed; check date, times and channel in this order.
    if entry.is_empty():
        return None
    if parse_date(entry.date) is None:
        return tr("Text0614")
    if parse_time(entry.start) is None or parse_time(entry.end) is None:
        return tr("Text0615")
    if entry.channel not in channels:
        return tr("Text0616")
    return None


# Inputs: entries, now, pre, post.
# Returns: list[tuple[str, ScheduleEntry, datetime, datetime]].
# Purpose: Recordings whose window [begin - pre, end + post] contains now:
#          (key of the occurrence, entry, recording start, recording end).
def due_recordings(entries: list[ScheduleEntry], now: datetime,
                   pre: timedelta, post: timedelta) -> list[tuple[str, ScheduleEntry, datetime, datetime]]:
    due = []
    # Each entry yields at most one due occurrence; incomplete rows are ignored.
    for number, entry in enumerate(entries):
        times = entry_times(entry)
        if times is None or entry.is_empty():
            continue
        begin, end = times
        if entry.weekly and now > begin - pre:
            # Latest weekly occurrence whose window has started.
            weeks = (now - (begin - pre)) // timedelta(weeks=1)
            begin += timedelta(weeks=weeks)
            end += timedelta(weeks=weeks)
        # Due while now lies inside the window extended by the Pre-/Post-Rec margins.
        if begin - pre <= now < end + post:
            # The key identifies this occurrence so it is recorded only once.
            key = f"{number}|{entry.channel}|{begin:%Y-%m-%d %H:%M}|{end:%H:%M}"
            due.append((key, entry, begin - pre, end + post))
    return due


# Inputs: path.
# Returns: list[ScheduleEntry].
# Purpose: Load the programmed recordings (missing or broken file: none).
def load_schedule(path: Path) -> list[ScheduleEntry]:
    # Unreadable or invalid JSON simply means no programmed recordings.
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = []
    # Take at most MAX_ENTRIES dict items and ignore unknown keys from other versions.
    for item in data.get("entries", [])[:MAX_ENTRIES]:
        if isinstance(item, dict):
            entries.append(ScheduleEntry(**{key: item[key] for key in ScheduleEntry.__dataclass_fields__
                                            if key in item}))
    return entries


# Inputs: path, entries.
# Returns: None.
# Purpose: Save the programmed recordings.
def save_schedule(path: Path, entries: list[ScheduleEntry]) -> None:
    # Only non-empty rows are stored.
    data = {"entries": [asdict(entry) for entry in entries if not entry.is_empty()]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# Inputs: text.
# Returns: int | None.
# Purpose: Pre-/Post-Rec minutes in the allowed range, otherwise None.
def parse_margin(text: str) -> int | None:
    # Non-numeric or out-of-range input is rejected.
    try:
        value = int(text.strip())
    except ValueError:
        return None
    return value if MARGIN_MIN <= value <= MARGIN_MAX else None


# Inputs: geometry, screen_width, screen_height, min_width, min_height.
# Returns: str.
# Purpose: Limit a "WxH+X+Y" geometry so that the window lies completely on
#          the screen ("" if the geometry cannot be parsed).
def fit_geometry(geometry: str, screen_width: int, screen_height: int,
                 min_width: int = 1, min_height: int = 1) -> str:
    # Width, height and signed X/Y offsets; anything else is rejected.
    match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", geometry.strip())
    if match is None:
        return ""
    # Clamp the size to the screen (but not below the minimum) and keep the origin on screen.
    width = max(min_width, min(int(match.group(1)), screen_width))
    height = max(min_height, min(int(match.group(2)), screen_height))
    # Tk may write a negative offset as "+-N": normalise it before parsing.
    x = max(0, min(int(match.group(3).replace("+-", "-").lstrip("+")), screen_width - width))
    y = max(0, min(int(match.group(4).replace("+-", "-").lstrip("+")), screen_height - height))
    return f"{width}x{height}+{x}+{y}"


# Colours of the picker cells.
CELL_BG, CELL_HOVER, CELL_SELECTED, CELL_TODAY, CELL_OTHER = (
    "#f4f6f8", "#dbe7f5", "#2f6fb5", "#2f6fb5", "#a0a0a0")


class _Picker(tk.Toplevel):
    """Base of the small selection popups shown next to an entry field."""

    # Inputs: parent, anchor, title.
    # Returns: None.
    # Purpose: Create the popup; it is placed below the anchor widget.
    def __init__(self, parent: tk.Misc, anchor: tk.Misc, title: str) -> None:
        # Build hidden first so show() can measure the size before placing it.
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self.resizable(False, False)
        self.configure(background="white")
        self.anchor = anchor
        self.body = tk.Frame(self, background="white", padx=10, pady=10)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda _event: self.destroy())

    # Inputs: none.
    # Returns: None.
    # Purpose: Show the popup below its entry field, always fully on screen.
    def show(self) -> None:
        self.update_idletasks()
        # Place directly below the anchor; if that would leave the screen, flip above it.
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        x = self.anchor.winfo_rootx()
        y = self.anchor.winfo_rooty() + self.anchor.winfo_height() + 2
        if y + height > self.winfo_screenheight():
            y = self.anchor.winfo_rooty() - height - 30
        self.geometry(fit_geometry(f"{width}x{height}+{x}+{y}",
                                   self.winfo_screenwidth(), self.winfo_screenheight()))
        # Show as a modal popup with keyboard focus.
        self.deiconify()
        self.transient(self.master)
        self.wait_visibility()
        self.grab_set()
        self.focus_set()

    # Inputs: parent, text, command, selected, bold, colour, width.
    # Returns: tk.Label.
    # Purpose: A flat clickable cell with hover and selection colours.
    @staticmethod
    def cell(parent: tk.Misc, text: str, command: Callable[[], None] | None, selected: bool = False,
             bold: bool = False, colour: str = "black", width: int = 3) -> tk.Label:
        # Selected cells are highlighted; only clickable cells get a hand cursor.
        background = CELL_SELECTED if selected else CELL_BG
        label = tk.Label(parent, text=text, width=width, padx=4, pady=4, background=background,
                         foreground="white" if selected else colour, cursor="hand2" if command else "",
                         font=("TkDefaultFont", 10, "bold" if bold or selected else "normal"))
        # Clickable cells react to clicks and, unless selected, show a hover colour.
        if command is not None:
            label.bind("<Button-1>", lambda _event: command())
            if not selected:
                label.bind("<Enter>", lambda _event: label.configure(background=CELL_HOVER))
                label.bind("<Leave>", lambda _event: label.configure(background=CELL_BG))
        return label


class DatePicker(_Picker):
    """Month calendar; a click on a day writes it as DD.MM.YYYY."""

    # Inputs: parent, anchor, variable.
    # Returns: None.
    # Purpose: Open the calendar at the entered date (or today).
    def __init__(self, parent: tk.Misc, anchor: tk.Misc, variable: tk.StringVar) -> None:
        super().__init__(parent, anchor, tr("Text0621"))
        # Start with the entered date or today and load the localised month and weekday names.
        self.variable = variable
        self.selected = parse_date(variable.get())
        shown = self.selected or date.today()
        self.year, self.month = shown.year, shown.month
        self.months = tr("Text0627").split(",")
        self.weekdays = tr("Text0613").split(",")
        # Page Up/Down switch to the previous/next month.
        self.bind("<Prior>", lambda _event: self._move(-1))
        self.bind("<Next>", lambda _event: self._move(1))
        self._draw()
        self.show()

    # Inputs: months.
    # Returns: None.
    # Purpose: Show an earlier or later month.
    def _move(self, months: int) -> None:
        # Calculate in absolute months so year boundaries are handled.
        index = self.year * 12 + self.month - 1 + months
        self.year, self.month = divmod(index, 12)
        self.month += 1
        self._draw()

    # Inputs: none.
    # Returns: None.
    # Purpose: (Re)build the month view.
    def _draw(self) -> None:
        # Remove the previous month view before redrawing.
        for child in self.body.winfo_children():
            child.destroy()
        # Header: previous month, month and year, next month.
        head = tk.Frame(self.body, background="white")
        head.grid(row=0, column=0, columnspan=7, sticky="ew", pady=(0, 6))
        head.columnconfigure(1, weight=1)
        self.cell(head, "◀", lambda: self._move(-1), width=2).grid(row=0, column=0)
        tk.Label(head, text=f"{self.months[self.month - 1]} {self.year}", background="white",
                 font=("TkDefaultFont", 11, "bold")).grid(row=0, column=1)
        self.cell(head, "▶", lambda: self._move(1), width=2).grid(row=0, column=2)
        # Weekday names row (calendar weeks start on Monday).
        for column, name in enumerate(self.weekdays):
            tk.Label(self.body, text=name, background="white", foreground="#606060",
                     font=("TkDefaultFont", 9, "bold")).grid(row=1, column=column, padx=1)
        # Day grid: days of other months greyed out, weekends red, today bold and framed.
        today = date.today()
        weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(self.year, self.month)
        for row, week in enumerate(weeks, start=2):
            for column, day in enumerate(week):
                colour = CELL_OTHER if day.month != self.month else (
                    "#b03030" if column >= 5 else "black")
                cell = self.cell(self.body, str(day.day), lambda d=day: self._choose(d),
                                 selected=day == self.selected, bold=day == today, colour=colour)
                if day == today and day != self.selected:
                    cell.configure(highlightthickness=1, highlightbackground=CELL_TODAY)
                cell.grid(row=row, column=column, padx=1, pady=1)
        # Footer below the at most six week rows: "today" and cancel buttons.
        foot = tk.Frame(self.body, background="white")
        foot.grid(row=8, column=0, columnspan=7, pady=(8, 0))
        ttk.Button(foot, text=tr("Text0622"), command=lambda: self._choose(today)).pack(side="left", padx=4)
        ttk.Button(foot, text=tr("Text0219"), command=self.destroy).pack(side="left", padx=4)

    # Inputs: day.
    # Returns: None.
    # Purpose: Take the clicked day and close.
    def _choose(self, day: date) -> None:
        self.variable.set(f"{day:%d.%m.%Y}")
        self.destroy()


class TimePicker(_Picker):
    """Hour and minute selection with a large preview of the chosen time."""

    MINUTES = tuple(range(0, 60, 5))

    # Inputs: parent, anchor, variable.
    # Returns: None.
    # Purpose: Open the selection at the entered time (or the next full hour).
    def __init__(self, parent: tk.Misc, anchor: tk.Misc, variable: tk.StringVar) -> None:
        super().__init__(parent, anchor, tr("Text0623"))
        # Preset with the entered time or, if none, the next full hour.
        self.variable = variable
        current = parse_time(variable.get())
        if current is None:
            current = dtime((datetime.now().hour + 1) % 24, 0)
        self.hour, self.minute = current.hour, current.minute
        # Enter accepts; Up/Down change the time by one minute.
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Up>", lambda _event: self._step(1))
        self.bind("<Down>", lambda _event: self._step(-1))
        self._draw()
        self.show()

    # Inputs: minutes.
    # Returns: None.
    # Purpose: Fine adjustment by whole minutes.
    def _step(self, minutes: int) -> None:
        # Wrap around midnight in both directions.
        total = (self.hour * 60 + self.minute + minutes) % (24 * 60)
        self.hour, self.minute = divmod(total, 60)
        self._draw()

    # Inputs: hour, minute.
    # Returns: None.
    # Purpose: Select an hour or a minute.
    def _set(self, hour: int | None = None, minute: int | None = None) -> None:
        if hour is not None:
            self.hour = hour
        if minute is not None:
            self.minute = minute
        self._draw()

    # Inputs: none.
    # Returns: None.
    # Purpose: (Re)build the selection.
    def _draw(self) -> None:
        # Remove the previous widgets before redrawing.
        for child in self.body.winfo_children():
            child.destroy()
        # Top: large time preview between minus and plus buttons.
        top = tk.Frame(self.body, background="white")
        top.grid(row=0, column=0, columnspan=2, pady=(0, 8))
        self.cell(top, "−", lambda: self._step(-1), width=2).pack(side="left", padx=6)
        tk.Label(top, text=f"{self.hour:02d}:{self.minute:02d}", background="white",
                 foreground=CELL_SELECTED, font=("TkDefaultFont", 26, "bold")).pack(side="left")
        self.cell(top, "+", lambda: self._step(1), width=2).pack(side="left", padx=6)

        # Hour grid (4x6) and minute grid in 5-minute steps (3x4).
        hours = tk.LabelFrame(self.body, text=tr("Text0624"), background="white", padx=6, pady=4)
        hours.grid(row=1, column=0, sticky="n", padx=(0, 8))
        for hour in range(24):
            row, column = divmod(hour, 6)
            self.cell(hours, f"{hour:02d}", lambda h=hour: self._set(hour=h),
                      selected=hour == self.hour).grid(row=row, column=column, padx=1, pady=1)
        minutes = tk.LabelFrame(self.body, text=tr("Text0625"), background="white", padx=6, pady=4)
        minutes.grid(row=1, column=1, sticky="n")
        for number, minute in enumerate(self.MINUTES):
            row, column = divmod(number, 4)
            self.cell(minutes, f"{minute:02d}", lambda m=minute: self._set(minute=m),
                      selected=minute == self.minute).grid(row=row, column=column, padx=1, pady=1)

        # Footer: accept and cancel buttons.
        foot = tk.Frame(self.body, background="white")
        foot.grid(row=2, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(foot, text=tr("Text0626"), command=self._accept).pack(side="left", padx=4)
        ttk.Button(foot, text=tr("Text0219"), command=self.destroy).pack(side="left", padx=4)

    # Inputs: none.
    # Returns: None.
    # Purpose: Take the selected time and close.
    def _accept(self) -> None:
        self.variable.set(f"{self.hour:02d}:{self.minute:02d}")
        self.destroy()


class ScheduleWindow(tk.Toplevel):
    """Edit the global margins and up to 16 programmed recordings."""

    MIN_SIZE = (300, 200)

    # Inputs: parent, entries, pre, post, channels, on_save, geometry, on_geometry.
    # Returns: None.
    # Purpose: Build the window; on_save(entries, pre, post) receives the
    #          result, on_geometry(geometry) the last position and size.
    def __init__(self, parent: tk.Misc, entries: list[ScheduleEntry], pre: int, post: int,
                 channels: list[str],
                 on_save: Callable[[list[ScheduleEntry], int, int], None],
                 geometry: str = "",
                 on_geometry: Callable[[str], None] | None = None) -> None:
        # Restore the saved geometry if it fits the screen, otherwise open near the parent.
        super().__init__(parent)
        self.title(tr("Text0600"))
        self.minsize(*self.MIN_SIZE)
        fitted = fit_geometry(geometry, self.winfo_screenwidth(), self.winfo_screenheight(),
                              *self.MIN_SIZE)
        if not fitted:
            fitted = fit_geometry(f"1000x560+{parent.winfo_rootx() + 40}+{parent.winfo_rooty() + 40}",
                                  self.winfo_screenwidth(), self.winfo_screenheight(), *self.MIN_SIZE)
        self.geometry(fitted)
        # Keep the inputs and callbacks; closing via the window manager also reports the geometry.
        self.channels = channels
        self.on_save = on_save
        self.on_geometry = on_geometry
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.weekdays = tr("Text0613").split(",")

        # Scrollable area: a canvas with both scrollbars hosts the frame with all rows.
        container = ttk.Frame(self)
        container.pack(side="top", fill="both", expand=True)
        container.rowconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)
        canvas = tk.Canvas(container, highlightthickness=0)
        vertical = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        horizontal = ttk.Scrollbar(container, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame = ttk.Frame(canvas, padding=10)
        canvas.create_window((0, 0), window=frame, anchor="nw")
        frame.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        self.canvas = canvas
        # Mouse wheel on X11 arrives as Button-4/5, elsewhere as MouseWheel.
        self.bind("<MouseWheel>", self._on_wheel)
        self.bind("<Button-4>", self._on_wheel)
        self.bind("<Button-5>", self._on_wheel)

        # Top section: Pre-Rec and Post-Rec spinboxes plus an explanatory note.
        margins = ttk.Frame(frame)
        margins.grid(row=0, column=0, columnspan=11, sticky="w", pady=(0, 10))
        self.pre_var = tk.StringVar(value=str(pre))
        self.post_var = tk.StringVar(value=str(post))
        # Label and spin box of each margin sit directly side by side; the long
        # hint below has its own row so it does not widen these columns.
        fields = ttk.Frame(margins)
        fields.pack(anchor="w")
        for number, (text, var) in enumerate(((tr("Text0601"), self.pre_var),
                                              (tr("Text0602"), self.post_var))):
            ttk.Label(fields, text=text).pack(side="left", padx=(0 if number == 0 else 24, 4))
            ttk.Spinbox(fields, from_=MARGIN_MIN, to=MARGIN_MAX, increment=1,
                        textvariable=var, width=5).pack(side="left")
        ttk.Label(margins, text=tr("Text0603")).pack(anchor="w", pady=(4, 0))

        # Column headers of the schedule table (localised text keys).
        headers = ("#", "Text0604", "Text0605", "Text0606", "Text0607", "Text0608",
                   "Text0609", "Text0610", "Text0611", "")
        for column, key in enumerate(headers):
            ttk.Label(frame, text=tr(key) if key.startswith("Text") else key,
                      font=("TkDefaultFont", 9, "bold")).grid(row=1, column=column, sticky="w", padx=3)

        # Always show MAX_ENTRIES rows; missing entries are filled with empty rows.
        # Light red text for entries in the past (one style per widget class).
        style = ttk.Style(self)
        for name in ("Past.TEntry", "Past.TLabel", "Past.TCombobox"):
            style.configure(name, foreground=PAST_FOREGROUND)
        style.map("Past.TCombobox", foreground=[("readonly", PAST_FOREGROUND)])
        self.rows: list[dict[str, tk.Variable]] = []
        # Widgets of each row whose text turns red: (widget, normal style).
        self.row_widgets: list[list[tuple[ttk.Widget, str]]] = []
        self.past_after_id: str | None = None
        padded = list(entries[:MAX_ENTRIES]) + [ScheduleEntry()] * (MAX_ENTRIES - len(entries[:MAX_ENTRIES]))
        for number, entry in enumerate(padded):
            self._add_row(frame, number, entry)
        self.past_after_id = self.after(30_000, self._refresh_past)

        # Bottom bar with cancel and save buttons.
        buttons = ttk.Frame(self, padding=(0, 8))
        buttons.pack(side="bottom", fill="x")
        group = ttk.Frame(buttons)
        group.pack(anchor="center")
        ttk.Button(group, text=tr("Text0219"), command=self.destroy).pack(side="left", padx=4)
        ttk.Button(group, text=tr("Text0220"), command=self._save).pack(side="left", padx=4)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.transient(parent)

    # Inputs: frame, number, entry.
    # Returns: None.
    # Purpose: Create the widgets of one schedule row.
    def _add_row(self, frame: ttk.Frame, number: int, entry: ScheduleEntry) -> None:
        # Rows 0 and 1 hold margins and headers; the row's input variables are kept in self.rows.
        row = number + 2
        values = {
            "date": tk.StringVar(value=entry.date), "start": tk.StringVar(value=entry.start),
            "end": tk.StringVar(value=entry.end), "title": tk.StringVar(value=entry.title),
            "channel": tk.StringVar(value=entry.channel), "weekly": tk.BooleanVar(value=entry.weekly),
            "weekday": tk.StringVar(), "length": tk.StringVar(),
        }
        self.rows.append(values)
        # Row number, date with weekday display, start and end time.
        number_label = ttk.Label(frame, text=str(number + 1))
        number_label.grid(row=row, column=0, sticky="e", padx=3)
        date_entry = ttk.Entry(frame, textvariable=values["date"], width=11)
        date_entry.grid(row=row, column=1, padx=3, pady=2)
        weekday_label = ttk.Label(frame, textvariable=values["weekday"], width=4)
        weekday_label.grid(row=row, column=2, padx=3)
        start_entry = ttk.Entry(frame, textvariable=values["start"], width=6)
        start_entry.grid(row=row, column=3, padx=3)
        end_entry = ttk.Entry(frame, textvariable=values["end"], width=6)
        end_entry.grid(row=row, column=4, padx=3)
        # A click opens the calendar / time selection; typing stays possible.
        date_entry.bind("<Button-1>", lambda _event, w=date_entry, v=values["date"]:
                        self.after_idle(lambda: DatePicker(self, w, v)))
        for widget, key in ((start_entry, "start"), (end_entry, "end")):
            widget.bind("<Button-1>", lambda _event, w=widget, v=values[key]:
                        self.after_idle(lambda: TimePicker(self, w, v)))
        # Length display, channel selection, title, weekly flag and clear button.
        length_label = ttk.Label(frame, textvariable=values["length"], width=7)
        length_label.grid(row=row, column=5, padx=3)
        channel_box = ttk.Combobox(frame, textvariable=values["channel"], values=self.channels,
                                   state="readonly", width=22)
        channel_box.grid(row=row, column=6, padx=3)
        title_entry = ttk.Entry(frame, textvariable=values["title"], width=34)
        title_entry.grid(row=row, column=7, padx=3)
        self.row_widgets.append([
            (number_label, "TLabel"), (date_entry, "TEntry"), (weekday_label, "TLabel"),
            (start_entry, "TEntry"), (end_entry, "TEntry"), (length_label, "TLabel"),
            (channel_box, "TCombobox"), (title_entry, "TEntry"),
        ])
        ttk.Checkbutton(frame, variable=values["weekly"]).grid(row=row, column=8, padx=3)
        ttk.Button(frame, text="✕", width=2,
                   command=lambda v=values: self._clear_row(v)).grid(row=row, column=9, padx=3)
        # Recompute weekday, length and colour whenever date, times or the weekly flag change.
        for key in ("date", "start", "end", "weekly"):
            values[key].trace_add("write", lambda *_args, v=values: self._update_row(v))
        self._update_row(values)

    # Inputs: values.
    # Returns: None.
    # Purpose: Show the weekday and the length of the recording of a row.
    def _update_row(self, values: dict[str, tk.Variable]) -> None:
        # Weekday of the entered date; the length needs date, start and end.
        day = parse_date(values["date"].get())
        values["weekday"].set(self.weekdays[day.weekday()] if day is not None else "")
        self._colour_row(values)
        times = entry_times(self._entry(values))
        if times is None:
            values["length"].set("")
            return
        minutes = int((times[1] - times[0]).total_seconds() // 60)
        values["length"].set(f"{minutes // 60}:{minutes % 60:02d} h")

    # Inputs: values.
    # Returns: None.
    # Purpose: Show the text of a row in light red if the entry lies in the past.
    def _colour_row(self, values: dict[str, tk.Variable]) -> None:
        index = self.rows.index(values)
        if index >= len(self.row_widgets):
            return
        past = entry_is_past(self._entry(values), datetime.now())
        for widget, normal in self.row_widgets[index]:
            widget.configure(style=("Past." + normal) if past else normal)

    # Inputs: none.
    # Returns: None.
    # Purpose: Re-colour all rows regularly, as entries pass while the window is open.
    def _refresh_past(self) -> None:
        for values in self.rows:
            self._colour_row(values)
        self.past_after_id = self.after(30_000, self._refresh_past)

    # Inputs: values.
    # Returns: None.
    # Purpose: Empty one row.
    def _clear_row(self, values: dict[str, tk.Variable]) -> None:
        for key in ("date", "start", "end", "title", "channel"):
            values[key].set("")
        values["weekly"].set(False)

    # Inputs: values.
    # Returns: ScheduleEntry.
    # Purpose: Build a ScheduleEntry from the trimmed values of one row.
    @staticmethod
    def _entry(values: dict[str, tk.Variable]) -> ScheduleEntry:
        return ScheduleEntry(
            date=values["date"].get().strip(), start=values["start"].get().strip(),
            end=values["end"].get().strip(), title=values["title"].get().strip(),
            channel=values["channel"].get().strip(), weekly=bool(values["weekly"].get()),
        )

    # Inputs: none.
    # Returns: None.
    # Purpose: Report position and size before the window closes.
    def destroy(self) -> None:
        # Stop the periodic re-colouring of past entries.
        if getattr(self, "past_after_id", None) is not None:
            try:
                self.after_cancel(self.past_after_id)
            except tk.TclError:
                pass
            self.past_after_id = None
        # Report the geometry only once and only if it has the expected "WxH+X+Y" form.
        if self.on_geometry is not None:
            try:
                geometry = self.geometry()
            except tk.TclError:
                geometry = ""
            callback, self.on_geometry = self.on_geometry, None
            if re.fullmatch(r"\d+x\d+[+-]-?\d+[+-]-?\d+", geometry):
                callback(geometry)
        super().destroy()

    # Inputs: event.
    # Returns: None.
    # Purpose: Scroll vertically (with Shift: horizontally) with the mouse wheel.
    def _on_wheel(self, event: tk.Event) -> None:
        # Wheel up (Button-4 or positive delta) scrolls back; Shift selects the horizontal axis.
        step = -1 if getattr(event, "num", 0) == 4 or getattr(event, "delta", 0) > 0 else 1
        if event.state & 0x0001:
            self.canvas.xview_scroll(step, "units")
        else:
            self.canvas.yview_scroll(step, "units")

    # Inputs: none.
    # Returns: None.
    # Purpose: Validate all rows and hand the schedule to the application.
    def _save(self) -> None:
        # Reject invalid margins before checking the rows.
        pre, post = parse_margin(self.pre_var.get()), parse_margin(self.post_var.get())
        if pre is None or post is None:
            messagebox.showerror(tr("Text0600"), tr("Text0612", low=MARGIN_MIN, high=MARGIN_MAX),
                                 parent=self)
            return
        # Stop at the first invalid row and name its number in the error message.
        entries = [self._entry(values) for values in self.rows]
        for number, entry in enumerate(entries, start=1):
            problem = entry_problem(entry, self.channels)
            if problem is not None:
                messagebox.showerror(tr("Text0600"), tr("Text0617", row=number, problem=problem),
                                     parent=self)
                return
        # All valid: pass the non-empty rows to the application and close.
        dprint(f"[Planung] {sum(not e.is_empty() for e in entries)} Aufnahmen, "
               f"Pre-Rec {pre} min, Post-Rec {post} min", flush=True)
        self.on_save([entry for entry in entries if not entry.is_empty()], pre, post)
        self.destroy()
