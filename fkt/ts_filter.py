"""
ts_filter.py
------------
TimeShift: programme filter for MPEG-TS (PAT rewrite, PMT, continuity
check) and the PCR/PTS time index (spec chapters 4 and 12).

Part of MvT_TV.
"""

from __future__ import annotations

import bisect
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from fkt.mvt_common import dprint


TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
PCR_HZ = 27_000_000
PCR_WRAP = (1 << 33) * 300
PTS_HZ = 90_000
PTS_WRAP = 1 << 33


# Inputs: value, packet_size.
# Returns: int.
# Purpose: Round a byte count down to a whole number of TS packets.
def align_to_packets(value: int, packet_size: int = TS_PACKET_SIZE) -> int:
    return max(0, int(value) // packet_size * packet_size)


# Inputs: none.
# Returns: list[int].
# Purpose: Precompute the 256-entry lookup table for the MPEG-2 CRC-32.
def _build_crc32_mpeg_table() -> list[int]:
    table = []
    # MSB-first polynomial 0x04C11DB7, no reflection (as required by MPEG PSI).
    for byte in range(256):
        crc = byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
        table.append(crc & 0xFFFFFFFF)
    return table


_CRC32_MPEG_TABLE = _build_crc32_mpeg_table()


# Inputs: data.
# Returns: int.
# Purpose: CRC-32/MPEG-2 checksum used by PSI sections.
def crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC32_MPEG_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


@dataclass
class TSIndexEntry:
    position: int
    pcr: int | None
    pts: int | None
    keyframe: bool
    # Seconds since the first PCR of the session (PCR wrap removed).
    time: float = 0.0
    # Arrival time (time.time()) of the packet.
    wall: float = 0.0


class TSIndex:
    """Time index of the stored TS (spec 12.4): one entry about every
    index_interval_ms of PCR time, kept in RAM for the whole session."""

    # Inputs: interval_ms.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, interval_ms: int = 500) -> None:
        self.interval = max(1, interval_ms) * PCR_HZ // 1000
        self.lock = threading.Lock()
        self.entries: list[TSIndexEntry] = []
        self.first_pcr: int | None = None
        self.last_pcr: int | None = None
        self.wrap_offset = 0
        self.keyframe_pending = False
        # Random access points of the video (spec 12.4): PTS in seconds
        # (33 bit wrap removed) and byte position, used to align seeks.
        self.keyframe_pts: list[float] = []
        self.keyframe_positions: list[int] = []
        self.last_keyframe_pts: int | None = None
        self.pts_wrap_offset = 0

    # Inputs: position, pts.
    # Returns: None.
    # Purpose: Record a video random access point (start of an I-frame).
    def add_keyframe(self, position: int, pts: int) -> None:
        # A large backwards PTS step is the 33-bit wrap: extend the time line.
        if self.last_keyframe_pts is not None and pts < self.last_keyframe_pts - PTS_WRAP // 2:
            self.pts_wrap_offset += PTS_WRAP
        self.last_keyframe_pts = pts
        seconds = (pts + self.pts_wrap_offset) / PTS_HZ
        with self.lock:
            if self.keyframe_pts and seconds <= self.keyframe_pts[-1]:
                # A clear PTS jump backwards (splice) starts a new time line;
                # older keyframes cannot be ordered against it any more. A
                # slightly older PTS (e.g. a flagged B-frame) is only skipped so
                # that the seekable history is kept.
                if self.keyframe_pts[-1] - seconds <= 10.0:
                    return
                self.keyframe_pts.clear()
                self.keyframe_positions.clear()
            self.keyframe_pts.append(seconds)
            self.keyframe_positions.append(position)

    # Inputs: pts_seconds, after.
    # Returns: float | None.
    # Purpose: PTS (seconds) of the last keyframe at or before the given PTS,
    #          or with after=True of the first keyframe at or after it.
    def keyframe_near(self, pts_seconds: float, after: bool = False) -> float | None:
        entry = self.keyframe_entry(pts_seconds, after)
        return None if entry is None else entry[0]

    # Inputs: pts_seconds, after.
    # Returns: tuple[float, int] | None.
    # Purpose: Keyframe (PTS seconds, byte position) at/before or, with after=True, at/after a PTS.
    def keyframe_entry(self, pts_seconds: float,
                       after: bool = False) -> tuple[float, int] | None:
        """Return the PTS and byte position of a keyframe near a PTS value."""
        with self.lock:
            # Binary search the sorted keyframe list; None if no keyframe lies on that side.
            if after:
                pos = bisect.bisect_left(self.keyframe_pts, pts_seconds)
                if pos >= len(self.keyframe_pts):
                    return None
            else:
                pos = bisect.bisect_right(self.keyframe_pts, pts_seconds) - 1
                if pos < 0:
                    return None
            return self.keyframe_pts[pos], self.keyframe_positions[pos]

    # Inputs: none.
    # Returns: tuple[float, int] | None.
    # Purpose: Return the oldest known keyframe (PTS seconds, byte position).
    def first_keyframe(self) -> tuple[float, int] | None:
        with self.lock:
            if not self.keyframe_pts:
                return None
            return self.keyframe_pts[0], self.keyframe_positions[0]

    # Inputs: none.
    # Returns: tuple[float, int] | None.
    # Purpose: Return the newest known keyframe (PTS seconds, byte position).
    def last_keyframe(self) -> tuple[float, int] | None:
        with self.lock:
            if not self.keyframe_pts:
                return None
            return self.keyframe_pts[-1], self.keyframe_positions[-1]

    # Inputs: position, pcr, pts, keyframe.
    # Returns: None.
    # Purpose: Record a PCR; adds an index entry when the interval has elapsed.
    def add_pcr(self, position: int, pcr: int, pts: int | None, keyframe: bool) -> None:
        # Remember a keyframe seen since the last entry so the next entry is flagged.
        self.keyframe_pending = self.keyframe_pending or keyframe
        # Undo the PCR wrap-around so time keeps increasing monotonically.
        if self.last_pcr is not None and pcr < self.last_pcr - PCR_WRAP // 2:
            self.wrap_offset += PCR_WRAP
        unwrapped = pcr + self.wrap_offset
        if self.first_pcr is None:
            self.first_pcr = unwrapped
        previous = self.last_pcr
        self.last_pcr = pcr
        with self.lock:
            # Rate-limit entries to one per interval, handling PCR discontinuities.
            if self.entries and previous is not None:
                last = self.entries[-1]
                elapsed = unwrapped - (last.pcr or 0)
                # A jump backwards or by more than 10 s is a PCR discontinuity:
                # continue the time base so that the index time keeps increasing.
                if elapsed < 0 or elapsed > 10 * PCR_HZ:
                    self.first_pcr = unwrapped - int(last.time * PCR_HZ) - self.interval
                elif elapsed < self.interval:
                    return
            # Store the entry with its session-relative time and arrival wall clock.
            self.entries.append(TSIndexEntry(
                position=position, pcr=unwrapped, pts=pts,
                keyframe=self.keyframe_pending,
                time=(unwrapped - self.first_pcr) / PCR_HZ, wall=time.time(),
            ))
        self.keyframe_pending = False

    # Inputs: min_position.
    # Returns: None.
    # Purpose: Drop entries whose data was overwritten by the disk ring.
    def prune(self, min_position: int) -> None:
        with self.lock:
            # Entries are ordered by position: count and remove the overwritten prefix.
            drop = 0
            while drop < len(self.entries) and self.entries[drop].position < min_position:
                drop += 1
            if drop:
                del self.entries[:drop]
            # Drop keyframes that point into overwritten data as well.
            drop = bisect.bisect_left(self.keyframe_positions, min_position)
            if drop:
                del self.keyframe_pts[:drop]
                del self.keyframe_positions[:drop]

    # Inputs: none.
    # Returns: TSIndexEntry | None.
    # Purpose: Return the newest entry (live position).
    def last(self) -> TSIndexEntry | None:
        with self.lock:
            return self.entries[-1] if self.entries else None

    # Inputs: none.
    # Returns: TSIndexEntry | None.
    # Purpose: Return the oldest entry still available.
    def first(self) -> TSIndexEntry | None:
        with self.lock:
            return self.entries[0] if self.entries else None

    # Inputs: stream_time.
    # Returns: TSIndexEntry | None.
    # Purpose: Return the last entry at or before the given stream time.
    def entry_at(self, stream_time: float) -> TSIndexEntry | None:
        with self.lock:
            if not self.entries:
                return None
            times = [entry.time for entry in self.entries]
            pos = bisect.bisect_right(times, stream_time) - 1
            return self.entries[max(0, pos)]

    # Inputs: position.
    # Returns: TSIndexEntry | None.
    # Purpose: Return the first entry at or after a byte position.
    def entry_from_position(self, position: int) -> TSIndexEntry | None:
        with self.lock:
            pos = bisect.bisect_left(self.entries, position, key=lambda entry: entry.position)
            return self.entries[pos] if pos < len(self.entries) else None

    # Inputs: position.
    # Returns: tuple[float, int] | None.
    # Purpose: First keyframe (PTS seconds, byte position) at or after a byte position.
    def keyframe_from_position(self, position: int) -> tuple[float, int] | None:
        with self.lock:
            pos = bisect.bisect_left(self.keyframe_positions, position)
            if pos >= len(self.keyframe_positions):
                return None
            return self.keyframe_pts[pos], self.keyframe_positions[pos]


@dataclass
class ProgramInfo:
    """PIDs of one programme. Empty pids: take them from PAT/PMT."""

    pids: set[int] = field(default_factory=set)
    service_id: int | None = None


class TSFilter:
    """Turn a received (multi programme) TS into a stand-alone programme TS.

    Only whole 188 byte packets of the selected PIDs pass. The PAT is
    rewritten so that it lists only the selected programme; the PMT is parsed
    to learn PCR and elementary stream PIDs. Continuity counters are checked,
    PCR/PTS/random-access information feeds the optional time index. Output
    is delivered in blocks (spec 4.2) through the ``output`` callback.
    """

    # Inputs: output, index, keep_si, on_pids, flush_bytes, flush_interval.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, output: Callable[[bytes], None], index: TSIndex | None = None,
                 keep_si: bool = False, on_pids: Callable[[set[int]], None] | None = None,
                 flush_bytes: int = 256 * 1024, flush_interval: float = 0.1) -> None:
        self.output = output
        self.index = index
        self.keep_si = keep_si
        self.on_pids = on_pids
        # Output block size (whole packets) and max delay before a partial block is sent.
        self.flush_bytes = align_to_packets(flush_bytes)
        self.flush_interval = flush_interval
        self.pending = bytearray()
        self.out = bytearray()
        self.out_position = 0
        self.last_flush = time.monotonic()
        self.lock = threading.Lock()
        self.configure(ProgramInfo())

    # Inputs: program_info.
    # Returns: None.
    # Purpose: Select the programme whose packets shall pass the filter.
    def configure(self, program_info: ProgramInfo) -> None:
        with self.lock:
            self.program = program_info
            self.wanted: set[int] = set(program_info.pids)
            # Without known PIDs nothing passes until the PAT names the
            # programme; only if it cannot be determined, everything passes.
            self.pass_all = False
            self.pmt_pid: int | None = None
            self.pcr_pid: int | None = None
            self.service_id = program_info.service_id
            # Reset section buffers, PSI/continuity state and packet statistics.
            self.sections: dict[int, bytearray] = {}
            self.last_cc: dict[int, int] = {}
            self.pat_cc = 0
            self.pat_packet: bytes | None = None
            self.pat_seen = False
            self.pmt_seen = False
            self.video_pid: int | None = None
            self.last_pts: int | None = None
            self.packets_in = 0
            self.packets_out = 0
            self.cc_errors = 0
            self.sync_losses = 0

    # Inputs: data.
    # Returns: None.
    # Purpose: Process received TS data block by block.
    def feed(self, data: bytes) -> None:
        with self.lock:
            buf = self.pending
            buf += data
            length = len(buf)
            i = 0
            out = self.out
            # Process every complete packet; a trailing partial packet stays pending.
            while i + TS_PACKET_SIZE <= length:
                # Sync lost: search the next 0x47 that is followed by another sync
                # byte one packet later (or lies too close to the end to verify).
                if buf[i] != TS_SYNC_BYTE:
                    self.sync_losses += 1
                    j = buf.find(b"\x47", i + 1)
                    while j != -1 and j + TS_PACKET_SIZE < length and buf[j + TS_PACKET_SIZE] != TS_SYNC_BYTE:
                        j = buf.find(b"\x47", j + 1)
                    if j == -1:
                        i = length
                        break
                    i = j
                    continue
                self.packets_in += 1
                # Route by PID: PAT is rewritten, null packets and (unless keep_si)
                # other SI PIDs are dropped, selected PIDs are checked and copied.
                pid = ((buf[i + 1] & 0x1F) << 8) | buf[i + 2]
                if pid == 0:
                    self._handle_pat(buf, i, out)
                elif pid == 0x1FFF or (pid <= 0x1F and not self.keep_si):
                    pass
                elif self.pass_all or pid in self.wanted:
                    self._check_packet(buf, i, pid, out)
                    out += buf[i:i + TS_PACKET_SIZE]
                    self.packets_out += 1
                i += TS_PACKET_SIZE
            del buf[:i]
            # Deliver a block once it is large enough or the flush interval has passed.
            if len(out) >= self.flush_bytes or (
                    out and time.monotonic() - self.last_flush >= self.flush_interval):
                self._flush_locked()

    # Inputs: none.
    # Returns: None.
    # Purpose: Deliver all filtered packets collected so far.
    def flush(self) -> None:
        with self.lock:
            self._flush_locked()

    # Inputs: none.
    # Returns: None.
    # Purpose: Hand the collected output block to the callback; caller holds the lock.
    def _flush_locked(self) -> None:
        self.last_flush = time.monotonic()
        if not self.out:
            return
        block = bytes(self.out)
        self.out.clear()
        self.out_position += len(block)
        self.output(block)

    # Inputs: none.
    # Returns: None.
    # Purpose: Deliver the rest of the data; the filter is not used afterwards.
    def stop(self) -> None:
        self.flush()

    # Inputs: buf, i, pid, out.
    # Returns: None.
    # Purpose: Continuity check, PMT parsing and time index for one packet.
    def _check_packet(self, buf: bytearray, i: int, pid: int, out: bytearray) -> None:
        # Decode the header: adaptation field control, its length and flags byte.
        b3 = buf[i + 3]
        afc = (b3 >> 4) & 0x03
        has_adaptation = afc & 0x02
        adaptation_len = buf[i + 4] if has_adaptation else 0
        flags = buf[i + 5] if has_adaptation and adaptation_len > 0 else 0
        # Count continuity errors on payload packets, ignoring signalled
        # discontinuities (flag 0x80) and allowed duplicate packets.
        if afc & 0x01:
            cc = b3 & 0x0F
            last = self.last_cc.get(pid)
            if last is not None and not (flags & 0x80) and cc != (last + 1) & 0x0F and cc != last:
                self.cc_errors += 1
            self.last_cc[pid] = cc
        # Feed PMT packets into the section assembler to learn the programme PIDs.
        payload_start = bool(buf[i + 1] & 0x40)
        payload_offset = i + 4 + (1 + adaptation_len if has_adaptation else 0)
        if pid == self.pmt_pid and afc & 0x01:
            self._collect_section(pid, buf, i, payload_offset, payload_start)
        if self.index is None:
            return
        # Start of a video PES (stream ID 0xE0-0xEF) carrying a PTS: decode the
        # 33-bit PTS and, if the random-access flag is set, record a keyframe.
        if (payload_start and afc & 0x01 and payload_offset + 14 <= i + TS_PACKET_SIZE
                and (self.video_pid is None or pid == self.video_pid)
                and buf[payload_offset] == 0 and buf[payload_offset + 1] == 0
                and buf[payload_offset + 2] == 1 and 0xE0 <= buf[payload_offset + 3] <= 0xEF
                and buf[payload_offset + 7] & 0x80):
            p = payload_offset + 9
            self.video_pid = pid
            self.last_pts = (((buf[p] >> 1) & 0x07) << 30 | buf[p + 1] << 22
                             | (buf[p + 2] >> 1) << 15 | buf[p + 3] << 7 | buf[p + 4] >> 1)
            if flags & 0x40:
                self.index.add_keyframe(self.out_position + len(out), self.last_pts)
        # Packet carries a PCR: decode base*300+extension and add it to the index
        # (the first PID seen with a PCR is used if the PMT has not named one yet).
        if flags & 0x10 and adaptation_len >= 7:
            if self.pcr_pid is None:
                self.pcr_pid = pid
            if pid == self.pcr_pid:
                p = i + 6
                base = buf[p] << 25 | buf[p + 1] << 17 | buf[p + 2] << 9 | buf[p + 3] << 1 | buf[p + 4] >> 7
                ext = (buf[p + 4] & 0x01) << 8 | buf[p + 5]
                self.index.add_pcr(self.out_position + len(out), base * 300 + ext,
                                   self.last_pts, bool(flags & 0x40))
        # Random access on the video PID without PCR: flag the next index entry.
        elif flags & 0x40 and pid == self.video_pid:
            self.index.keyframe_pending = True

    # Inputs: pid, buf, i, payload_offset, payload_start.
    # Returns: bytes | None.
    # Purpose: Assemble a PSI section; returns it when it is complete.
    def _collect_section(self, pid: int, buf: bytearray, i: int, payload_offset: int,
                         payload_start: bool) -> bytes | None:
        end = i + TS_PACKET_SIZE
        if payload_offset >= end:
            return None
        section = self.sections.get(pid)
        # A section start skips the pointer field and begins a new buffer;
        # continuation packets are appended only if a section is in progress.
        if payload_start:
            pointer = buf[payload_offset]
            section = bytearray(buf[payload_offset + 1 + pointer:end])
            self.sections[pid] = section
        elif section is not None:
            section += buf[payload_offset:end]
        # Wait until the section_length header and the whole section are present.
        if section is None or len(section) < 3:
            return None
        total = 3 + (((section[1] & 0x0F) << 8) | section[2])
        if len(section) < total:
            return None
        complete = bytes(section[:total])
        self.sections.pop(pid, None)
        # Reject too short or corrupt sections (CRC over data+CRC must be 0).
        if total < 12 or crc32_mpeg(complete) != 0:
            return None
        if pid == self.pmt_pid and complete[0] == 0x02:
            self._parse_pmt(complete)
        return complete

    # Inputs: buf, i, out.
    # Returns: None.
    # Purpose: Parse the source PAT and emit a PAT listing only our programme.
    def _handle_pat(self, buf: bytearray, i: int, out: bytearray) -> None:
        # Assemble the PAT section from payload-carrying packets only.
        b3 = buf[i + 3]
        afc = (b3 >> 4) & 0x03
        if not afc & 0x01:
            return
        payload_offset = i + 4 + (1 + buf[i + 4] if afc & 0x02 else 0)
        section = self._collect_section(0, buf, i, payload_offset, bool(buf[i + 1] & 0x40))
        if section is None or section[0] != 0x00:
            return
        programs: list[tuple[int, int]] = []
        # Collect (programme number, PMT PID) pairs, skipping the NIT entry (0).
        for pos in range(8, len(section) - 4, 4):
            number = (section[pos] << 8) | section[pos + 1]
            pmt = ((section[pos + 2] & 0x1F) << 8) | section[pos + 3]
            if number != 0:
                programs.append((number, pmt))
        chosen = None
        # Choose our programme: by service ID, else by a wanted PMT PID,
        # else the only programme in the multiplex.
        if self.service_id is not None:
            chosen = next((p for p in programs if p[0] == self.service_id), None)
        if chosen is None and self.wanted:
            matches = [p for p in programs if p[1] in self.wanted]
            chosen = matches[0] if len(matches) >= 1 else None
        if chosen is None and len(programs) == 1:
            chosen = programs[0]
        self.pat_seen = True
        if chosen is None:
            # Programme unknown: keep the original PAT unchanged.
            self.pass_all = not self.wanted
            out += buf[i:i + TS_PACKET_SIZE]
            self.packets_out += 1
            return
        self.pass_all = False
        number, pmt_pid = chosen
        # New PMT PID: remember it and add it to the passed PIDs.
        if self.pmt_pid != pmt_pid:
            self.pmt_pid = pmt_pid
            self.service_id = number
            self._add_pids({pmt_pid})
        # Build a one-programme PAT section (same TSID and version) with fresh CRC.
        tsid = section[3:5]
        version_byte = 0xC1 | (section[5] & 0x3E)
        body = bytes((0x00, 0xB0, 13)) + tsid + bytes((version_byte, 0, 0)) + bytes((
            number >> 8, number & 0xFF, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF))
        body += crc32_mpeg(body).to_bytes(4, "big")
        # Wrap it in a PID 0 packet with its own continuity counter, padded with 0xFF.
        packet = bytes((0x47, 0x40, 0x00, 0x10 | self.pat_cc, 0x00)) + body
        self.pat_cc = (self.pat_cc + 1) & 0x0F
        out += packet + b"\xff" * (TS_PACKET_SIZE - len(packet))
        self.packets_out += 1

    # Inputs: section.
    # Returns: None.
    # Purpose: Learn PCR and elementary stream PIDs of the programme.
    def _parse_pmt(self, section: bytes) -> None:
        self.pmt_seen = True
        # Header: PCR PID and programme_info length; ES loop follows the descriptors.
        pcr_pid = ((section[8] & 0x1F) << 8) | section[9]
        info_len = ((section[10] & 0x0F) << 8) | section[11]
        pos = 12 + info_len
        pids = {pcr_pid} if pcr_pid != 0x1FFF else set()
        # Collect every elementary stream PID; the first video stream type
        # (MPEG-1/2, H.264, HEVC, ...) becomes the PID used for keyframes.
        while pos + 5 <= len(section) - 4:
            stream_type = section[pos]
            es_pid = ((section[pos + 1] & 0x1F) << 8) | section[pos + 2]
            es_len = ((section[pos + 3] & 0x0F) << 8) | section[pos + 4]
            pids.add(es_pid)
            if self.video_pid is None and stream_type in (0x01, 0x02, 0x1B, 0x24, 0x10):
                self.video_pid = es_pid
            pos += 5 + es_len
        if pcr_pid != 0x1FFF:
            self.pcr_pid = pcr_pid
        self._add_pids(pids)

    # Inputs: pids.
    # Returns: None.
    # Purpose: Add PIDs to the selection and tell the receiver about new ones.
    def _add_pids(self, pids: set[int]) -> None:
        new = pids - self.wanted
        if not new:
            return
        self.wanted |= new
        # Let the receiver subscribe to the new PIDs; failures must not stop filtering.
        if self.on_pids is not None:
            try:
                self.on_pids(set(new))
            except Exception as exc:
                dprint(f"[TS-Filter] PID-Erweiterung fehlgeschlagen: {exc}", flush=True)
