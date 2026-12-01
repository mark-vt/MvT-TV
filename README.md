# MvT-TV
TV-Player for TVHeadend, Kathrein EXIP 418 (SAT>IP) or a local DVB-S/S2 adapter (Linux DVB API) in Python with TimeShift and Recording

## Requirements
- Python 3 with Tk (`python3-tk`)
- mpv (VLC optional, see `disp_vlc.py`)
- FUSE 3 (`fusermount3`) and `pyfuse3` with `trio` (`pip install pyfuse3` or the distribution package `python3-pyfuse3`)

## TimeShift
- Only the selected programme is stored (PAT rewritten, PMT/PCR/ES PIDs), never the whole multiplex.
- The first *Timeshift-RAM-Phase (GB)* of a session (default 2 GB, at most half of the available memory) stay in RAM (memfd); nothing is written to disk during this phase.
- When the RAM phase is full, the RAM content is copied once to a file in the *Timeshift-Verzeichnis*, new data goes directly to that file, and the RAM is released.
- The file is a ring of *Timeshift-Ringpuffer auf Datenträger (GB)*: when it is full, writing restarts at its beginning and the oldest history is overwritten.
- The player reads one virtual, growing file (`$XDG_RUNTIME_DIR/MvT_TV/fuse-<pid>/timeshift.ts`) for the whole session, so the RAM-to-disk switch does not interrupt playback.
- With mpv, every jump (seek, back to live) lands exactly on an I-frame: the time index records the PTS of each video random access point, so decoding never starts from a P/B-frame.
- A channel change starts a new session; closing the program deletes the whole timeshift.
- RAM pages may be swapped out. If the first gigabytes must never reach the SSD, disable swap or configure it accordingly; the program does not change the swap settings.

## Recording
- `r` records the current channel, `Shift-R` opens the channel list to record another channel.
- Pressing `r` during a recording asks when it shall end: now, after 5 min … 12 h, or a user-defined duration (`75`, `1:30`, `2h`, `1h15m`). A scheduled end can be cancelled the same way.
- A recording is independent of the timeshift and continues during channel changes. SAT>IP and TVHeadend use a second stream for another channel; with the DVB API a channel of the same transponder shares the tuner, another transponder needs a second adapter.

## DVB API
- Source *DVB-API* uses `/dev/dvb/adapterN` and the tuning data of the SAT>IP M3U URLs (`freq`, `pol`, `sr`, `msys`, `mtype`, `fec`, `ro`, `plts`, `src`, `pids`).
- Universal LNB (LOF/switch frequencies in the settings), DiSEqC 1.0 port from `src`.

## Files
- `MvT_TV.py`: main program (start, main window, playback/live/seek control, recording control)
- `inp_exif.py`, `inp_tvh.py`, `inp_loc.py`: input sources SAT>IP (EXIP), TVHeadend, local DVB adapter
- `inp_tuner.py`: receiver management (shared receivers, free DVB adapters)
- `ts_filter.py`, `ts_storage.py`, `ts_fuse.py`, `ts_session.py`: timeshift (programme filter and time index, RAM/disk storage, virtual FUSE file, session management)
- `rec_recorder.py`: recorder and the dialog for ending a recording
- `epg_parser.py`: DVB-SI parser (PAT/SDT/EIT)
- `disp_mpv.py`, `disp_vlc.py`: players with identical interface
- `win_settings.py`, `win_info.py`, `win_chlist.py`, `win_geometry.py`: settings dialog, Now & Next/programme information, channel list, window position/modes and tooltips
- `mvt_common.py`: shared helpers (debug output, receiver base class, byte queue)
- `language.json`: all user-visible texts as `"TextNNNN": ["Deutsch", "English", "Español", "Français"]`, grouped by area (keys starting with `#` are section headers); the language is selected in the settings (1 = Deutsch, 2 = English, 3 = Español, 4 = Français)

## Tests
`python3 -m unittest discover -s tests`
