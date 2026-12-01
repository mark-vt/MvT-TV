"""Tests of the timeshift core of MvT_TV (HybridStorage, TSFilter, FUSE file).

Run: python3 -m unittest discover -s tests
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ts_filter as tsf  # noqa: E402
import ts_fuse  # noqa: E402
import ts_storage  # noqa: E402

PKT = tsf.TS_PACKET_SIZE


def packets(start: int, count: int, pid: int = 0x100) -> bytes:
    """TS packets whose payload carries their sequence number."""
    out = bytearray()
    for number in range(start, start + count):
        out += bytes((0x47, pid >> 8, pid & 0xFF, 0x10 | (number & 0x0F)))
        out += number.to_bytes(8, "big") + b"\x00" * (PKT - 12)
    return bytes(out)


def sequence_numbers(data: bytes) -> list[int]:
    return [int.from_bytes(data[i + 4:i + 12], "big") for i in range(0, len(data), PKT)]


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class HybridStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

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

    def write(self, storage: ts_storage.HybridStorage, start: int, count: int, chunk: int = 70) -> None:
        for first in range(start, start + count, chunk):
            self.assertTrue(storage.put(packets(first, min(chunk, start + count - first))))
        end = (start + count) * PKT
        self.assertTrue(wait_for(lambda: storage.snapshot().published_position >= end))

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

    def test_reads_during_copy_use_ram_and_disk(self) -> None:
        storage = self.make(ram_packets=1000, disk_packets=100_000, block_packets=10)
        gate = threading.Event()
        original = storage._pwrite_all

        def slow_pwrite(fd, data, offset):
            if threading.current_thread() is storage.copier_thread:
                gate.wait(5)
            original(fd, data, offset)

        storage._pwrite_all = slow_pwrite
        self.write(storage, 0, 1500)
        self.assertIs(storage.snapshot().mode, ts_storage.StorageMode.COPYING)
        self.assertEqual(sequence_numbers(storage.read(900 * PKT, 200 * PKT)), list(range(900, 1100)))
        gate.set()
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
        self.assertEqual(sequence_numbers(storage.read(0, 1500 * PKT)), list(range(1500)))

    def test_ring_overwrites_from_the_beginning(self) -> None:
        storage = self.make(ram_packets=500, disk_packets=2000)
        self.write(storage, 0, 5000)
        self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
        state = storage.snapshot()
        self.assertEqual(state.valid_start, 3000 * PKT)
        self.assertEqual(os.path.getsize(storage.config.disk_path), 2000 * PKT)
        self.assertEqual(sequence_numbers(storage.read(3000 * PKT, 2000 * PKT)), list(range(3000, 5000)))
        # Overwritten history is replaced by aligned null packets.
        old = storage.read(10 * PKT + 5, 3 * PKT)
        self.assertEqual(old, (ts_storage.TS_NULL_PACKET * 4)[5:5 + 3 * PKT])
        self.assertEqual(storage.used_bytes(), 2000 * PKT)

    def test_read_waits_at_live_end_and_returns_eof_after_close(self) -> None:
        storage = self.make(ram_packets=1000, disk_packets=10_000)
        self.write(storage, 0, 10)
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

    def test_close_deletes_disk_file(self) -> None:
        storage = self.make(ram_packets=100, disk_packets=10_000)
        self.write(storage, 0, 300)
        path = storage.config.disk_path
        self.assertTrue(path.exists())
        storage.close()
        self.assertFalse(path.exists())

    def test_disk_only_when_ram_phase_disabled(self) -> None:
        storage = self.make(ram_packets=0, disk_packets=10_000)
        self.assertIs(storage.snapshot().mode, ts_storage.StorageMode.DISK)
        self.write(storage, 0, 100)
        self.assertEqual(sequence_numbers(storage.read(0, 100 * PKT)), list(range(100)))


def psi_packet(pid: int, section_body: bytes, cc: int = 0) -> bytes:
    section = section_body + tsf.crc32_mpeg(section_body).to_bytes(4, "big")
    packet = bytes((0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10 | cc, 0)) + section
    return packet + b"\xff" * (PKT - len(packet))


def pat(programs: list[tuple[int, int]]) -> bytes:
    body = b"".join(bytes((n >> 8, n & 0xFF, 0xE0 | (p >> 8), p & 0xFF)) for n, p in programs)
    length = 5 + len(body) + 4
    return psi_packet(0, bytes((0x00, 0xB0, length, 0x00, 0x01, 0xC1, 0, 0)) + body)


def pmt(pmt_pid: int, number: int, pcr_pid: int, streams: list[tuple[int, int]]) -> bytes:
    body = b"".join(bytes((t, 0xE0 | (p >> 8), p & 0xFF, 0xF0, 0)) for t, p in streams)
    length = 9 + len(body) + 4
    head = bytes((0x02, 0xB0, length, number >> 8, number & 0xFF, 0xC1, 0, 0,
                  0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0))
    return psi_packet(pmt_pid, head + body)


def pids_of(data: bytes) -> list[int]:
    return [((data[i + 1] & 0x1F) << 8) | data[i + 2] for i in range(0, len(data), PKT)]


class TSFilterTest(unittest.TestCase):
    def run_filter(self, info: tsf.ProgramInfo, stream: bytes, chunk: int = 1000):
        output = bytearray()
        found = []
        ts_filter = tsf.TSFilter(output.extend, on_pids=found.append)
        ts_filter.configure(info)
        for i in range(0, len(stream), chunk):
            ts_filter.feed(stream[i:i + chunk])
        ts_filter.stop()
        return ts_filter, bytes(output), found

    def multiplex(self) -> bytes:
        return (pat([(101, 0x1000), (202, 0x1100)])
                + pmt(0x1000, 101, 0x101, [(0x1B, 0x101), (0x03, 0x102)])
                + pmt(0x1100, 202, 0x201, [(0x1B, 0x201), (0x03, 0x202)])
                + packets(0, 3, 0x101) + packets(0, 3, 0x201) + packets(0, 2, 0x202)
                + packets(0, 1, 0x12) + packets(0, 1, 0x1FFF))

    def test_selects_programme_from_pmt_and_rewrites_pat(self) -> None:
        ts_filter, out, found = self.run_filter(tsf.ProgramInfo(service_id=202), b"garbage" + self.multiplex())
        self.assertEqual(sorted(set(pids_of(out))), [0x000, 0x201, 0x202, 0x1100])
        self.assertTrue(ts_filter.pat_seen and ts_filter.pmt_seen)
        self.assertEqual(ts_filter.sync_losses, 1)
        new_pat = out[:PKT]
        section_length = ((new_pat[6] & 0x0F) << 8) | new_pat[7]
        section = new_pat[5:8 + section_length]
        self.assertEqual(tsf.crc32_mpeg(section), 0)
        self.assertEqual(section[8:12], bytes((0, 202, 0xE0 | 0x11, 0x00)))
        self.assertIn({0x201, 0x202}, found)

    def test_playlist_pids_select_programme_and_drop_si(self) -> None:
        info = tsf.ProgramInfo(pids={0, 17, 18, 0x1000, 0x101, 0x102})
        _f, out, _found = self.run_filter(info, self.multiplex())
        self.assertEqual(sorted(set(pids_of(out))), [0x000, 0x101, 0x1000])

    def test_counts_continuity_errors(self) -> None:
        stream = packets(0, 3, 0x101) + packets(5, 1, 0x101)
        ts_filter, _out, _found = self.run_filter(tsf.ProgramInfo(pids={0x101}), stream)
        self.assertEqual(ts_filter.cc_errors, 1)

    def test_index_records_keyframes_with_pts_and_position(self) -> None:
        def video_pes(pts: int, keyframe: bool, cc: int) -> bytes:
            adaptation = bytes((1, 0x40 if keyframe else 0x00))
            pts_bytes = bytes((0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1,
                               (pts >> 7) & 0xFF, ((pts << 1) & 0xFE) | 1))
            payload = bytes((0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5)) + pts_bytes
            packet = bytes((0x47, 0x41, 0x01, 0x30 | cc)) + adaptation + payload
            return packet + b"\xff" * (PKT - len(packet))

        wrap = 1 << 33
        frames = [(wrap - 90_000, True), (wrap - 45_000, False), (45_000, True), (90_000, False)]
        stream = packets(0, 2, 0x101) + b"".join(
            video_pes(pts, key, cc + 2) for cc, (pts, key) in enumerate(frames))
        index = tsf.TSIndex()
        ts_filter = tsf.TSFilter(lambda _block: None, index=index)
        ts_filter.configure(tsf.ProgramInfo(pids={0x101}))
        ts_filter.feed(stream)
        ts_filter.stop()
        first = (wrap - 90_000) / 90_000
        second = (wrap + 45_000) / 90_000
        self.assertEqual(index.keyframe_pts, [first, second])
        self.assertEqual(index.keyframe_positions, [2 * PKT, 4 * PKT])
        self.assertEqual(index.keyframe_near(second - 0.1), first)
        self.assertEqual(index.keyframe_near(first + 0.1, after=True), second)
        self.assertIsNone(index.keyframe_near(first - 0.1))
        index.prune(3 * PKT)
        self.assertEqual(index.keyframe_pts, [second])


@unittest.skipUnless(os.path.exists("/dev/fuse"), "FUSE not available")
class VirtualTSFileTest(unittest.TestCase):
    def test_growing_file_with_blocking_read(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = ts_storage.TimeShiftConfig(ram_limit=300 * PKT, disk_limit=10_000 * PKT,
                                    disk_path=Path(tmp.name) / "ts.ts", disk_sync_interval=0)
        storage = ts_storage.HybridStorage(config)
        storage.start()
        self.addCleanup(storage.close)
        vfile = ts_fuse.VirtualTSFile(Path(tmp.name) / "mnt")
        vfile.mount()
        self.addCleanup(vfile.unmount)
        vfile.attach(storage)
        storage.put(packets(0, 200))
        self.assertTrue(wait_for(lambda: os.path.getsize(vfile.path) == 200 * PKT))
        with open(vfile.path, "rb", buffering=0) as handle:
            self.assertEqual(sequence_numbers(handle.read(200 * PKT)), list(range(200)))
            result = {}
            reader = threading.Thread(target=lambda: result.setdefault("data", handle.read(PKT * 400)))
            reader.start()
            time.sleep(0.3)
            self.assertTrue(reader.is_alive(), "read at the end must wait instead of EOF")
            storage.put(packets(200, 400))  # crosses the RAM limit
            reader.join(3)
            self.assertEqual(sequence_numbers(result["data"])[0], 200)
            self.assertTrue(wait_for(lambda: storage.snapshot().mode is ts_storage.StorageMode.DISK))
            handle.seek(250 * PKT)
            self.assertEqual(sequence_numbers(handle.read(100 * PKT)), list(range(250, 350)))
            vfile.attach(None)
            storage.close()
            handle.seek(600 * PKT)
            self.assertEqual(handle.read(PKT), b"")


if __name__ == "__main__":
    unittest.main()
