"""Tests of the timeshift core of MvT_TV (HybridStorage, TSFilter, local stream).

Run: python3 -m unittest discover -s fkt -p "test_*.py"
"""

import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fkt import ts_filter as tsf  # noqa: E402
from fkt import ts_storage  # noqa: E402
from fkt import ts_stream  # noqa: E402
from fkt import rec_recorder  # noqa: E402
from fkt import rec_schedule  # noqa: E402

# Size of one MPEG-TS packet in bytes.
PKT = tsf.TS_PACKET_SIZE


# Inputs: start, count, pid.
# Returns: bytes.
# Purpose: Build numbered dummy TS packets so tests can verify order and completeness.
def packets(start: int, count: int, pid: int = 0x100) -> bytes:
    """TS packets whose payload carries their sequence number."""
    # Header with sync byte, PID and a running continuity counter; payload starts with the number.
    out = bytearray()
    for number in range(start, start + count):
        out += bytes((0x47, pid >> 8, pid & 0xFF, 0x10 | (number & 0x0F)))
        out += number.to_bytes(8, "big") + b"\x00" * (PKT - 12)
    return bytes(out)


# Inputs: data.
# Returns: list[int].
# Purpose: Extract the sequence numbers written by packets() from a TS byte string.
def sequence_numbers(data: bytes) -> list[int]:
    return [int.from_bytes(data[i + 4:i + 12], "big") for i in range(0, len(data), PKT)]


# Inputs: predicate, timeout.
# Returns: bool.
# Purpose: Poll a condition until it is true or the timeout expires (for background threads).
def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class HybridStorageTest(unittest.TestCase):
    # Inputs: none.
    # Returns: None.
    # Purpose: Provide a temporary directory for the timeshift files of each test.
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    # Inputs: ram_packets, disk_packets, block_packets.
    # Returns: ts_storage.HybridStorage.
    # Purpose: Create and start a storage with limits given in packets; it is closed after the test.
    def make(self, ram_packets: int, disk_packets: int, block_packets: int = 50) -> ts_storage.HybridStorage:
        config = ts_storage.TimeShiftConfig(
            ram_limit=ram_packets * PKT, disk_limit=disk_packets * PKT,
            disk_path=Path(self.tmp.name) / "ts.ts", block_size=block_packets * PKT,
            transition_queue_size=10_000, disk_sync_interval=0,
        )
        storage = ts_storage.HybridStorage(config)
        storage.start()
        self.addCleanup(storage.close)
        return storage

    # Inputs: storage, start, count, chunk.
    # Returns: None.
    # Purpose: Write numbered packets in chunks and wait until all of them are published to readers.
    def write(self, storage: ts_storage.HybridStorage, start: int, count: int, chunk: int = 70) -> None:
        for first in range(start, start + count, chunk):
            self.assertTrue(storage.put(packets(first, min(chunk, start + count - first))))
        end = (start + count) * PKT
        self.assertTrue(wait_for(lambda: storage.snapshot().published_position >= end))

    # Proves the RAM-to-disk transition copies the RAM phase and keeps all packets in order.
    def test_transition_keeps_every_packet_in_order(self) -> None:
        storage = self.make(ram_packets=1000, disk_packets=100_000)
        self.write(storage, 0, 3000)
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
        state = storage.snapshot()
        self.assertEqual(state.transition_position, 1000 * PKT)
        self.assertEqual(state.copied_position, 1000 * PKT)
        self.assertIsNone(storage.ram_fd, "RAM must be released after the copy")
        data = storage.read(0, 3000 * PKT)
        self.assertEqual(sequence_numbers(data), list(range(3000)))
        self.assertEqual(os.path.getsize(storage.config.disk_path), 3000 * PKT)
        # A read across the former RAM/disk boundary.
        self.assertEqual(sequence_numbers(storage.read(990 * PKT, 20 * PKT)), list(range(990, 1010)))

    # Proves reads during the RAM-to-disk copy are served correctly from RAM and disk.
    def test_reads_during_copy_use_ram_and_disk(self) -> None:
        storage = self.make(ram_packets=1000, disk_packets=100_000, block_packets=10)
        # Block the copier thread's disk writes so the storage stays in the COPYING state.
        gate = threading.Event()
        original = storage._pwrite_all

        # Inputs: fd, data, offset.
        # Returns: None.
        # Purpose: Delay the copier thread's writes until the gate opens; other writes pass through.
        def slow_pwrite(fd, data, offset):
            if threading.current_thread() is storage.copier_thread:
                gate.wait(5)
            original(fd, data, offset)

        storage._pwrite_all = slow_pwrite
        self.write(storage, 0, 1500)
        self.assertIs(storage.snapshot().mode, ts_storage.StorageMode.COPYING)
        # With the copy stalled, a read across the transition point must still be complete.
        self.assertEqual(sequence_numbers(storage.read(900 * PKT, 200 * PKT)), list(range(900, 1100)))
        # After releasing the copy the whole history is readable from disk.
        gate.set()
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
        self.assertEqual(sequence_numbers(storage.read(0, 1500 * PKT)), list(range(1500)))

    # Proves history beyond the disk limit is released, reads as null packets and frees disk blocks.
    def test_old_history_is_released_and_reads_as_null_packets(self) -> None:
        # Punch holes immediately instead of in larger steps.
        self.patch_punch_step(0)
        storage = self.make(ram_packets=500, disk_packets=2000)
        self.write(storage, 0, 5000)
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
        state = storage.snapshot()
        self.assertEqual(state.valid_start, 3000 * PKT)
        self.assertEqual(sequence_numbers(storage.read(3000 * PKT, 2000 * PKT)), list(range(3000, 5000)))
        # Released history is replaced by aligned null packets.
        old = storage.read(10 * PKT + 5, 3 * PKT)
        self.assertEqual(old, (ts_storage.TS_NULL_PACKET * 4)[5:5 + 3 * PKT])
        self.assertEqual(storage.used_bytes(), 2000 * PKT)
        # The released range no longer occupies disk blocks.
        self.assertTrue(wait_for(lambda: os.stat(storage.config.disk_path).st_blocks * 512
                                 <= 2100 * PKT))

    # Proves disabled retention keeps everything and a pin protects the range being exported.
    def test_retention_and_pin_keep_recorded_history(self) -> None:
        storage = self.make(ram_packets=500, disk_packets=2000)
        self.write(storage, 0, 1500)
        # Retention None (recording) keeps all history beyond the disk limit.
        storage.set_retention(None)
        self.write(storage, 1500, 4000)
        self.assertEqual(storage.snapshot().valid_start, 0)
        self.assertEqual(sequence_numbers(storage.read(0, 5500 * PKT)), list(range(5500)))
        # Back to timeshift while the recorded range is still being exported.
        storage.set_pin(1000 * PKT)
        storage.set_retention(2000 * PKT)
        self.assertEqual(storage.snapshot().valid_start, 1000 * PKT)
        self.write(storage, 5500, 100)
        self.assertEqual(storage.snapshot().valid_start, 1000 * PKT)
        # Without the pin, the normal limit drops the oldest history again (5600 - 2000 packets).
        storage.set_pin(None)
        self.assertEqual(storage.snapshot().valid_start, 3600 * PKT)

    # Proves RAM-only mode never creates a disk file and acts as a ring buffer of the disk limit.
    def test_ram_only_storage_never_uses_the_disk(self) -> None:
        config = ts_storage.TimeShiftConfig(
            disk_limit=1024 * PKT, disk_path=Path(self.tmp.name) / "ram.ts",
            block_size=50 * PKT, transition_queue_size=10_000, ram_only=True)
        storage = ts_storage.HybridStorage(config)
        storage.start()
        self.addCleanup(storage.close)
        self.write(storage, 0, 3000)
        self.assertIs(storage.snapshot().mode, ts_storage.StorageMode.RAM)
        self.assertFalse(config.disk_path.exists())
        self.assertEqual(storage.snapshot().valid_start, (3000 - 1024) * PKT)
        self.assertEqual(sequence_numbers(storage.read(2000 * PKT, 1000 * PKT)), list(range(2000, 3000)))

    # Inputs: value.
    # Returns: None.
    # Purpose: Temporarily override ts_storage.PUNCH_STEP for one test.
    def patch_punch_step(self, value: int) -> None:
        original = ts_storage.PUNCH_STEP
        ts_storage.PUNCH_STEP = value
        self.addCleanup(setattr, ts_storage, "PUNCH_STEP", original)

    # Proves a read at the live end blocks until new data arrives and returns EOF after close.
    def test_read_waits_at_live_end_and_returns_eof_after_close(self) -> None:
        storage = self.make(ram_packets=1000, disk_packets=10_000)
        self.write(storage, 0, 10)
        # Read one packet beyond the written end in a background thread.
        result = {}
        reader = threading.Thread(target=lambda: result.setdefault("data", storage.read(10 * PKT, PKT)))
        reader.start()
        time.sleep(0.2)
        self.assertTrue(reader.is_alive(), "read at the live end must wait for new data")
        storage.put(packets(10, 1))
        reader.join(2)
        self.assertEqual(sequence_numbers(result["data"]), [10])
        storage.close()
        self.assertEqual(storage.read(11 * PKT, PKT), b"")

    # Proves closing the storage removes its timeshift file.
    def test_close_deletes_disk_file(self) -> None:
        storage = self.make(ram_packets=100, disk_packets=10_000)
        self.write(storage, 0, 300)
        path = storage.config.disk_path
        self.assertTrue(path.exists())
        storage.close()
        self.assertFalse(path.exists())

    # Proves a zero RAM limit starts directly in disk mode.
    def test_disk_only_when_ram_phase_disabled(self) -> None:
        storage = self.make(ram_packets=0, disk_packets=10_000)
        self.assertIs(storage.snapshot().mode, ts_storage.StorageMode.DISK)
        self.write(storage, 0, 100)
        self.assertEqual(sequence_numbers(storage.read(0, 100 * PKT)), list(range(100)))


# Inputs: pid, section_body, cc.
# Returns: bytes.
# Purpose: Wrap a PSI section with CRC into one TS packet (payload start, pointer field 0, 0xFF stuffing).
def psi_packet(pid: int, section_body: bytes, cc: int = 0) -> bytes:
    section = section_body + tsf.crc32_mpeg(section_body).to_bytes(4, "big")
    packet = bytes((0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10 | cc, 0)) + section
    return packet + b"\xff" * (PKT - len(packet))


# Inputs: programs.
# Returns: bytes.
# Purpose: Build a PAT packet for the given (programme number, PMT PID) pairs.
def pat(programs: list[tuple[int, int]]) -> bytes:
    body = b"".join(bytes((n >> 8, n & 0xFF, 0xE0 | (p >> 8), p & 0xFF)) for n, p in programs)
    length = 5 + len(body) + 4
    return psi_packet(0, bytes((0x00, 0xB0, length, 0x00, 0x01, 0xC1, 0, 0)) + body)


# Inputs: pmt_pid, number, pcr_pid, streams.
# Returns: bytes.
# Purpose: Build a PMT packet for one programme with the given (stream type, PID) pairs.
def pmt(pmt_pid: int, number: int, pcr_pid: int, streams: list[tuple[int, int]]) -> bytes:
    body = b"".join(bytes((t, 0xE0 | (p >> 8), p & 0xFF, 0xF0, 0)) for t, p in streams)
    length = 9 + len(body) + 4
    head = bytes((0x02, 0xB0, length, number >> 8, number & 0xFF, 0xC1, 0, 0,
                  0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0))
    return psi_packet(pmt_pid, head + body)


# Inputs: data.
# Returns: list[int].
# Purpose: List the PID of every TS packet in data.
def pids_of(data: bytes) -> list[int]:
    return [((data[i + 1] & 0x1F) << 8) | data[i + 2] for i in range(0, len(data), PKT)]


class TSFilterTest(unittest.TestCase):
    # Inputs: info, stream, chunk.
    # Returns: tuple of (TSFilter, filtered output bytes, reported PID sets).
    # Purpose: Feed a stream through a TSFilter in chunks and collect its output.
    def run_filter(self, info: tsf.ProgramInfo, stream: bytes, chunk: int = 1000):
        output = bytearray()
        found = []
        ts_filter = tsf.TSFilter(output.extend, on_pids=found.append)
        ts_filter.configure(info)
        for i in range(0, len(stream), chunk):
            ts_filter.feed(stream[i:i + chunk])
        ts_filter.stop()
        return ts_filter, bytes(output), found

    # Inputs: none.
    # Returns: bytes.
    # Purpose: Build a two-programme multiplex (PAT, two PMTs, A/V packets, EIT and null packets).
    def multiplex(self) -> bytes:
        return (pat([(101, 0x1000), (202, 0x1100)])
                + pmt(0x1000, 101, 0x101, [(0x1B, 0x101), (0x03, 0x102)])
                + pmt(0x1100, 202, 0x201, [(0x1B, 0x201), (0x03, 0x202)])
                + packets(0, 3, 0x101) + packets(0, 3, 0x201) + packets(0, 2, 0x202)
                + packets(0, 1, 0x12) + packets(0, 1, 0x1FFF))

    # Proves the filter picks the service's PIDs from the PMT, skips garbage and rewrites the PAT.
    def test_selects_programme_from_pmt_and_rewrites_pat(self) -> None:
        ts_filter, out, found = self.run_filter(tsf.ProgramInfo(service_id=202), b"garbage" + self.multiplex())
        self.assertEqual(sorted(set(pids_of(out))), [0x000, 0x201, 0x202, 0x1100])
        self.assertTrue(ts_filter.pat_seen and ts_filter.pmt_seen)
        self.assertEqual(ts_filter.sync_losses, 1)
        # The rewritten PAT must have a valid CRC and list only the selected programme.
        new_pat = out[:PKT]
        section_length = ((new_pat[6] & 0x0F) << 8) | new_pat[7]
        section = new_pat[5:8 + section_length]
        self.assertEqual(tsf.crc32_mpeg(section), 0)
        self.assertEqual(section[8:12], bytes((0, 202, 0xE0 | 0x11, 0x00)))
        self.assertIn({0x201, 0x202}, found)

    # Proves a PID list from the playlist selects the programme and drops SI/other PIDs.
    def test_playlist_pids_select_programme_and_drop_si(self) -> None:
        info = tsf.ProgramInfo(pids={0, 17, 18, 0x1000, 0x101, 0x102})
        _f, out, _found = self.run_filter(info, self.multiplex())
        self.assertEqual(sorted(set(pids_of(out))), [0x000, 0x101, 0x1000])

    # Proves a gap in the continuity counter is counted as one error.
    def test_counts_continuity_errors(self) -> None:
        stream = packets(0, 3, 0x101) + packets(5, 1, 0x101)
        ts_filter, _out, _found = self.run_filter(tsf.ProgramInfo(pids={0x101}), stream)
        self.assertEqual(ts_filter.cc_errors, 1)

    # Proves keyframes are indexed with PTS and byte position across the 33-bit PTS wrap.
    def test_index_records_keyframes_with_pts_and_position(self) -> None:
        # Inputs: pts, keyframe, cc.
        # Returns: bytes.
        # Purpose: Build a video PES start packet with PTS, flagging a keyframe via random_access_indicator.
        def video_pes(pts: int, keyframe: bool, cc: int) -> bytes:
            adaptation = bytes((1, 0x40 if keyframe else 0x00))
            pts_bytes = bytes((0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1,
                               (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1))
            payload = bytes((0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5)) + pts_bytes
            packet = bytes((0x47, 0x41, 0x01, 0x30 | cc)) + adaptation + payload
            return packet + b"\xff" * (PKT - len(packet))

        # Two keyframes and two non-keyframes, with the PTS wrapping around 2^33 in between.
        wrap = 1 << 33
        frames = [(wrap - 90_000, True), (wrap - 45_000, False), (45_000, True), (90_000, False)]
        stream = packets(0, 2, 0x101) + b"".join(
            video_pes(pts, key, cc + 2) for cc, (pts, key) in enumerate(frames))
        index = tsf.TSIndex()
        ts_filter = tsf.TSFilter(lambda _block: None, index=index)
        ts_filter.configure(tsf.ProgramInfo(pids={0x101}))
        ts_filter.feed(stream)
        ts_filter.stop()
        # The wrapped PTS must be unwrapped into a continuous time line.
        first = (wrap - 90_000) / 90_000
        second = (wrap + 45_000) / 90_000
        self.assertEqual(index.keyframe_pts, [first, second])
        self.assertEqual(index.keyframe_positions, [2 * PKT, 4 * PKT])
        self.assertEqual(index.keyframe_near(second - 0.1), first)
        self.assertEqual(index.keyframe_near(first + 0.1, after=True), second)
        self.assertEqual(index.keyframe_entry(first), (first, 2 * PKT))
        self.assertEqual(index.first_keyframe(), (first, 2 * PKT))
        self.assertEqual(index.last_keyframe(), (second, 4 * PKT))
        self.assertIsNone(index.keyframe_near(first - 0.1))
        # Pruning before the second keyframe drops the first one.
        index.prune(3 * PKT)
        self.assertEqual(index.keyframe_pts, [second])

    # Proves a small PTS step back is ignored while a large jump back restarts the index.
    def test_index_keeps_keyframe_history_on_small_pts_step_back(self) -> None:
        index = tsf.TSIndex()
        for position, seconds in enumerate((100.0, 101.0, 100.5, 102.0)):
            index.add_keyframe(position * PKT, int(seconds * 90_000))
        self.assertEqual(index.keyframe_pts, [100.0, 101.0, 102.0])
        # A clear jump backwards (splice) starts a new time line.
        index.add_keyframe(4 * PKT, 50 * 90_000)
        self.assertEqual(index.keyframe_pts, [50.0])


class RecordingTest(unittest.TestCase):
    # Proves recording file names are sanitised and existing names get a numeric suffix.
    def test_filename_replaces_blanks_and_non_ascii(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            start = datetime(2026, 12, 31, 20, 15, 5)
            path = rec_recorder.recording_filename(Path(directory), start, "Das Erste HD", "Tatort: Müll")
            self.assertEqual(path.name, "2026-12-31_20_15_05_Das_Erste_HD_Tatort__M_ll.mp4")
            path.touch()
            again = rec_recorder.recording_filename(Path(directory), start, "Das Erste HD", "Tatort: Müll")
            self.assertEqual(again.name, "2026-12-31_20_15_05_Das_Erste_HD_Tatort__M_ll_2.mp4")

    # Proves the title of the event running at a time is found and the event end is exclusive.
    def test_title_at_selects_running_event(self) -> None:
        zone = datetime.now().astimezone().tzinfo
        events = [{"start": datetime(2026, 1, 1, 20, 0, tzinfo=zone),
                   "end": datetime(2026, 1, 1, 20, 15, tzinfo=zone), "title": "Tagesschau"}]
        self.assertEqual(rec_recorder.title_at(events, datetime(2026, 1, 1, 20, 5)), "Tagesschau")
        self.assertIsNone(rec_recorder.title_at(events, datetime(2026, 1, 1, 20, 15)))

    # Proves the export falls back to a plain TS file with exactly the requested range when ffmpeg is missing.
    def test_export_without_ffmpeg_writes_the_ts_range(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ts_storage.TimeShiftConfig(
                ram_limit=1000 * PKT, disk_limit=10_000 * PKT, disk_path=Path(directory) / "ts.ts",
                block_size=50 * PKT, transition_queue_size=10_000)
            storage = ts_storage.HybridStorage(config)
            storage.start()
            self.addCleanup(storage.close)
            storage.put(packets(0, 300))
            self.assertTrue(wait_for(lambda: storage.snapshot().published_position >= 300 * PKT))
            job = rec_recorder.ExportJob(storage, 100 * PKT, 250 * PKT, Path(directory) / "rec" / "a.mp4",
                                         ffmpeg=str(Path(directory) / "missing-ffmpeg"))
            path = rec_recorder.export_recording(job)
            self.assertEqual(path.suffix, ".ts")
            self.assertEqual(sequence_numbers(path.read_bytes()), list(range(100, 250)))


class ScheduleTest(unittest.TestCase):
    # Pre-recording and post-recording margins used by all schedule tests.
    PRE, POST = timedelta(minutes=5), timedelta(minutes=17)

    # Inputs: entry, now.
    # Returns: list of (start, end) tuples.
    # Purpose: Recording windows of one schedule entry that are due at the given time.
    def due(self, entry, now):
        return [(start, end) for _key, _entry, start, end
                in rec_schedule.due_recordings([entry], now, self.PRE, self.POST)]

    # Proves a one-off recording is due exactly from start - 5 min to end + 17 min.
    def test_single_recording_window_includes_pre_and_post_rec(self) -> None:
        entry = rec_schedule.ScheduleEntry("31.12.2026", "20:15", "21:45", "Film", "ARD")
        self.assertEqual(self.due(entry, datetime(2026, 12, 31, 20, 9)), [])
        window = [(datetime(2026, 12, 31, 20, 10), datetime(2026, 12, 31, 22, 2))]
        self.assertEqual(self.due(entry, datetime(2026, 12, 31, 20, 10)), window)
        self.assertEqual(self.due(entry, datetime(2026, 12, 31, 22, 1)), window)
        self.assertEqual(self.due(entry, datetime(2026, 12, 31, 22, 2)), [])
        self.assertEqual(self.due(entry, datetime(2027, 1, 7, 20, 30)), [])

    # Proves an end time before the start time is placed on the following day.
    def test_end_before_start_lies_on_the_next_day(self) -> None:
        entry = rec_schedule.ScheduleEntry("31.12.2026", "23:30", "0:45", "", "ARD")
        self.assertEqual(rec_schedule.entry_times(entry),
                         (datetime(2026, 12, 31, 23, 30), datetime(2027, 1, 1, 0, 45)))

    # Proves a weekly recording repeats on the same weekday but not before its start date.
    def test_weekly_recording_repeats_from_its_start_date(self) -> None:
        entry = rec_schedule.ScheduleEntry("31.12.2026", "20:15", "21:45", "Serie", "ARD", weekly=True)
        self.assertEqual(self.due(entry, datetime(2026, 12, 24, 20, 30)), [])
        self.assertEqual(self.due(entry, datetime(2027, 1, 14, 20, 30)),
                         [(datetime(2027, 1, 14, 20, 10), datetime(2027, 1, 14, 22, 2))])
        self.assertEqual(self.due(entry, datetime(2027, 1, 15, 20, 30)), [])

    # One-time entries count as past by date or end time; weekly ones never do.
    def test_entry_is_past(self) -> None:
        now = datetime(2026, 12, 31, 19, 30)
        past = rec_schedule.entry_is_past
        self.assertTrue(past(rec_schedule.ScheduleEntry("30.12.2026", "", "", "", "ARD"), now))
        self.assertTrue(past(rec_schedule.ScheduleEntry("31.12.2026", "18:00", "19:30", "", "ARD"), now))
        self.assertFalse(past(rec_schedule.ScheduleEntry("31.12.2026", "18:00", "19:31", "", "ARD"), now))
        self.assertFalse(past(rec_schedule.ScheduleEntry("31.12.2026", "23:00", "1:00", "", "ARD"), now))
        self.assertFalse(past(rec_schedule.ScheduleEntry("1.12.2026", "18:00", "19:00", "", "ARD", True), now))

    # Proves saved window geometries are moved/shrunk to fit the screen and respect minimum sizes.
    def test_fit_geometry_keeps_the_window_on_screen(self) -> None:
        fit = rec_schedule.fit_geometry
        self.assertEqual(fit("800x600+100+50", 1920, 1080), "800x600+100+50")
        self.assertEqual(fit("800x600+1800+900", 1920, 1080), "800x600+1120+480")
        self.assertEqual(fit("800x600+-300+-20", 1920, 1080), "800x600+0+0")
        self.assertEqual(fit("3000x2000+10+10", 1920, 1080), "1920x1080+0+0")
        self.assertEqual(fit("100x50+10+10", 1920, 1080, 300, 200), "300x200+10+10")
        self.assertEqual(fit("", 1920, 1080), "")

    # Proves saving and loading the schedule round-trips entries and drops empty rows.
    def test_schedule_file_round_trip_skips_empty_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "s.json"
            entry = rec_schedule.ScheduleEntry("1.1.2027", "20:15", "21:00", "Tatort", "ARD", True)
            rec_schedule.save_schedule(path, [entry, rec_schedule.ScheduleEntry()])
            self.assertEqual(rec_schedule.load_schedule(path), [entry])


class LocalStreamServerTest(unittest.TestCase):
    # Proves the local HTTP stream serves from a byte offset and blocks at the live edge until data arrives.
    def test_stream_reads_at_offset_and_waits_for_new_data(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = ts_storage.TimeShiftConfig(ram_limit=300 * PKT, disk_limit=10_000 * PKT,
                                    disk_path=Path(tmp.name) / "ts.ts", disk_sync_interval=0)
        storage = ts_storage.HybridStorage(config)
        storage.start()
        self.addCleanup(storage.close)
        server = ts_stream.LocalStreamServer()
        self.addCleanup(server.close)
        session_id = "012345abcdef"
        server.attach(session_id, storage)
        # Fill the storage and read from packet 50 via the HTTP stream.
        storage.put(packets(0, 200))
        self.assertTrue(wait_for(lambda: storage.snapshot().published_position == 200 * PKT))
        response = urllib.request.urlopen(server.source_url(session_id, 50 * PKT), timeout=3)
        self.addCleanup(response.close)
        self.assertEqual(response.read(150 * PKT), packets(50, 150))
        # A read past the live edge must block until more packets are written.
        result: dict[str, bytes] = {}
        reader = threading.Thread(
            target=lambda: result.setdefault("data", response.read(400 * PKT)),
        )
        reader.start()
        time.sleep(0.3)
        self.assertTrue(reader.is_alive(), "stream read at the live edge must wait for data")
        storage.put(packets(200, 400))
        reader.join(3)
        self.assertFalse(reader.is_alive())
        self.assertEqual(sequence_numbers(result["data"]), list(range(200, 600)))
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))

    # Proves stream URLs reject unaligned positions and unknown sessions.
    def test_source_url_requires_packet_aligned_position(self) -> None:
        server = ts_stream.LocalStreamServer()
        self.addCleanup(server.close)
        # Dummy storage object; source_url only needs its packet size.
        storage = type("Storage", (), {"packet": PKT})()
        server.attach("012345abcdef", storage)
        with self.assertRaises(ValueError):
            server.source_url("012345abcdef", 1)
        with self.assertRaises(RuntimeError):
            server.source_url("000000000000", 0)


if __name__ == "__main__":
    unittest.main()
