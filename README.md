# MvT-TV
TV-Player for TVHeadend, Kathrein EXIP 418 (SAT>IP) or a local DVB-S/S2 adapter (Linux DVB API) in Python with TimeShift and Recording

## Requirements
- Python 3 with Tk (`python3-tk`)
- mpv (VLC optional, see `disp_vlc.py`)
- ffmpeg for saving recordings as MP4 (without it a `.ts` file is saved)

## TimeShift
- Only the selected programme is stored (PAT rewritten, PMT/PCR/ES PIDs), never the whole multiplex.
- The first *Timeshift-RAM-Phase (GB)* of a session (default 2 GB, at most half of the available memory) stay in RAM (memfd); nothing is written to disk during this phase.
- When the RAM phase is full, the RAM content is copied once to a file in the *Timeshift-Verzeichnis*, new data goes directly to that file, and the RAM is released.
- The file keeps the newest *Timeshift-Speicher auf Datenträger (GB)* of history; older data is released by punching holes into the file (`fallocate`), so the occupied space stays bounded while stream positions never move.
- A local HTTP server streams the selected buffer position directly from the application-managed RAM/disk buffer to the player. Seeking and channel changes are handled by the application; the player process can stay running while its input stream is replaced.
- Every jump (seek, back to live) lands on an indexed I-frame: the time index records the PTS and buffer position of each video random access point.
- A channel change starts a new session (unless the channel is being recorded, see below); closing the program deletes the whole timeshift. Re-selecting the current channel, Play, Pause and all jumps keep the session and its buffer.
- Keys: *Play* continues a paused playback at the paused point, jumps to live while behind live and does nothing at the live edge; *Stop* ends a running recording (after confirmation) and continues at live, otherwise returns to live while behind live (or paused) and stops reception (deleting the buffer) at the live edge; *Pause* toggles pause; every jump continues playback at once.
- RAM pages may be swapped out. If the first gigabytes must never reach the SSD, disable swap or configure it accordingly; the program does not change the swap settings.

## Recording
- A recording is the timeshift of the channel that is kept instead of released: `r` records the current channel and prepends the timeshift history held at that moment. Playback goes on at the current point; all jumps and Pause keep working during the recording.
- *Max. Aufnahmegröße (GB)* limits a recording (0 = unlimited); beyond it the oldest recorded part is dropped.
- Pressing `r` during a recording asks how much longer it shall run (5 min … 12 h or a user-defined duration such as `75`, `1:30`, `2h`, `1h15m`), measured in real time. A scheduled end can be cancelled the same way. After the end the channel continues with a normal timeshift.
- *Stop* during a recording asks "Aufnahme wirklich beenden?"; everything recorded up to the live edge is saved as `YYYY-MM-DD_HH_MM_SS_Sendername_Sendungsname.mp4` (time of the first saved picture, programme title from the EPG; blanks and non-ASCII characters become `_`). MP4 holds video and all audio tracks; DVB subtitles and teletext are not stored.
- Changing the channel during a recording opens a further stream and the recording continues in the background; if no further stream can be opened, the channel stays and a message asks to stop the recording first. Returning to the recorded channel continues at the live edge with its full timeshift.
- `Shift-R` opens the channel list to record another channel in the background.
- *TimeShift und weitere Aufnahme auf einem anderen Sender während einer Aufnahme*: on (default) another channel has a normal timeshift and can be recorded too; off: it is only played live with a short RAM buffer (no timeshift, no recording) to save system load.
- Closing the program ends running recordings and waits until they are saved.

## Programmed recordings
- The button ⏲ or the key `A` opens the schedule window (scrollable horizontally and vertically). Its position and size are remembered; it is always placed completely on the screen.
- A click on a date field opens a calendar, a click on a time field opens a time selection (hours, minutes in 5-minute steps, −/+ or arrow keys for single minutes). Values can also be typed.
- *Pre-Rec* / *Post-Rec* (default 5 / 17 min, 0…120 min) apply to all entries: a recording starts that much earlier and ends that much later than entered, to absorb programme delays.
- Up to 16 entries with start date, start time, end time, channel and title; weekday and length are shown automatically (an end time before the start time lies on the next day). *jede Woche* repeats the entry every week from its start date.
- A due recording opens a further stream (or records the played channel from now on). If no stream is free, the running recording wins and the programmed one starts as soon as a stream becomes free. The title of the entry is used in the file name.
- The schedule is stored in `MvT_TV_schedule.json` next to `MvT_TV.cfg`.
- SAT>IP and TVHeadend use a second stream for another channel; with the DVB API a channel of the same transponder shares the tuner, another transponder needs a second adapter.

## DVB API
- Source *DVB-API* uses `/dev/dvb/adapterN` and the tuning data of the SAT>IP M3U URLs (`freq`, `pol`, `sr`, `msys`, `mtype`, `fec`, `ro`, `plts`, `src`, `pids`).
- Universal LNB (LOF/switch frequencies in the settings), DiSEqC 1.0 port from `src`.

## Files
- `MvT_TV.py`: main program (start, main window, playback/live/seek control, recording control)
- `inp_exif.py`, `inp_tvh.py`, `inp_loc.py`: input sources SAT>IP (EXIP), TVHeadend, local DVB adapter
- `inp_tuner.py`: receiver management (shared receivers, free DVB adapters)
- `ts_filter.py`, `ts_storage.py`, `ts_stream.py`, `ts_session.py`: timeshift (programme filter and time index, RAM/disk storage, local HTTP stream, session management)
- `rec_recorder.py`: recording state, MP4 export and the recording duration dialog
- `rec_schedule.py`: programmed recordings (schedule window, Pre-/Post-Rec, due recordings)
- `epg_parser.py`: DVB-SI parser (PAT/SDT/EIT)
- `disp_mpv.py`, `disp_vlc.py`: players with identical interface
- `win_settings.py`, `win_info.py`, `win_chlist.py`, `win_geometry.py`: settings dialog, Now & Next/programme information, channel list, window position/modes and tooltips
- `mvt_common.py`: shared helpers (debug output, receiver base class, byte queue)
- `language.json`: all user-visible texts as `"TextNNNN": ["Deutsch", "English", "Español", "Français"]`, grouped by area (keys starting with `#` are section headers); the language is selected in the settings (1 = Deutsch, 2 = English, 3 = Español, 4 = Français)

## Tests
`python3 -m unittest discover -s fkt -p "test_*.py"`
