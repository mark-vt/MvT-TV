"""
epg_parser.py
-------------
DVB-SI parser: service names (SDT), PAT and Now/Next/EPG events (EIT).

Part of MvT_TV.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta, timezone

from fkt.mvt_common import tr


class DvbSiParser:
    """Parse PAT/SDT/EIT data from MPEG-TS packets.

    The parser deliberately only inspects DVB-SI packets. Video and audio
    packets are never modified. SDT supplies the service name and service ID;
    EIT supplies current/next programme title and start/end times.
    """

    # Inputs: update_callback.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, update_callback: callable) -> None:
        self.update_callback = update_callback
        self.buffers: dict[int, bytearray] = {}
        self.service_names: dict[int, str] = {}
        self.events: dict[int, list[dict[str, object]]] = {}
        self.last_emit: float = 0.0
        # PAT: program (= service) number -> PMT PID.
        self.pat_programs: dict[int, int] = {}
        self.lock = threading.RLock()

    # Discard partial tables and cached service data before tuning another stream.
    # Inputs: none.
    # Returns: None.
    # Purpose: Clear programme-guide data before changing channels.
    def reset(self) -> None:
        with self.lock:
            self.buffers.clear()
            self.service_names.clear()
            self.events.clear()
            self.pat_programs.clear()
            self.last_emit = 0.0

    # Feed a block of MPEG-TS data and inspect only packets carrying DVB-SI.
    # Inputs: data.
    # Returns: None.
    # Purpose: Pass received video data to the programme-guide parser.
    def feed(self, data: bytes) -> None:
        with self.lock:
            self._feed(data)

    # Inputs: data.
    # Returns: None.
    # Purpose: Pass received video data to the programme-guide parser.
    def _feed(self, data: bytes) -> None:
        # Walk whole 188-byte TS packets only; a trailing partial packet is ignored.
        usable = len(data) - (len(data) % 188)
        for pos in range(0, usable, 188):
            packet = data[pos:pos + 188]
            # Skip packets without the 0x47 sync byte (misaligned or corrupt data).
            if packet[0] != 0x47:
                continue
            # Only PAT (0x00), SDT (0x11) and EIT (0x12) are of interest here.
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            if pid not in (0x00, 0x11, 0x12):
                continue
            # Skip the adaptation field so that offset points at the payload.
            payload_start = bool(packet[1] & 0x40)
            adaptation = (packet[3] >> 4) & 0x03
            offset = 4
            if adaptation in (2, 3):
                if offset >= 188:
                    continue
                offset += 1 + packet[offset]
            # Adaptation-only packets or oversized adaptation fields carry no payload.
            if adaptation == 2 or offset >= 188:
                continue
            payload = packet[offset:]
            if not payload:
                continue
            buf = self.buffers.setdefault(pid, bytearray())
            # A new section starts here: the pointer field says how many bytes
            # still belong to the previous section before the new one begins.
            if payload_start:
                pointer = payload[0]
                payload = payload[1:]
                if pointer <= len(payload):
                    # Finish the pending section with its tail bytes, then start fresh.
                    if pointer and buf:
                        buf.extend(payload[:pointer])
                        self._consume_sections(pid, buf)
                        del buf[:]
                    payload = payload[pointer:]
                else:
                    # Invalid pointer field: drop the buffered data to resynchronise.
                    buf.clear()
            # Append the payload and parse every section that is now complete.
            buf.extend(payload)
            self._consume_sections(pid, buf)

    # Extract complete PSI/SI sections from a per-PID byte buffer.
    # Inputs: pid, buf.
    # Returns: None.
    # Purpose: Read complete programme-guide messages and update the channel information.
    def _consume_sections(self, pid: int, buf: bytearray) -> None:
        # Each section needs at least table_id plus the 2-byte section length header.
        while len(buf) >= 3:
            # 0xFF is stuffing after the last section; skip it byte by byte.
            if buf[0] == 0xFF:
                del buf[:1]
                continue
            # Implausible section length: drop one byte and try to resynchronise.
            length = ((buf[1] & 0x0F) << 8) | buf[2]
            total = 3 + length
            if length < 4 or total > 4096:
                del buf[:1]
                continue
            # Section not complete yet; wait for more packets.
            if len(buf) < total:
                return
            section = bytes(buf[:total])
            del buf[:total]
            # Dispatch the complete section to the parser for its table type.
            if pid == 0x00:
                self._parse_pat(section)
            elif pid == 0x11:
                self._parse_sdt(section)
            elif pid == 0x12:
                self._parse_eit(section)

    # PAT: which PMT PID belongs to which service number.
    # Inputs: sec.
    # Returns: None.
    # Purpose: Read service identifiers from the programme association table.
    def _parse_pat(self, sec: bytes) -> None:
        if len(sec) < 12 or sec[0] != 0x00:
            return
        # Iterate the 4-byte program entries between header and CRC; program 0 is the NIT.
        for pos in range(8, len(sec) - 4 - 3, 4):
            program = (sec[pos] << 8) | sec[pos + 1]
            pmt_pid = ((sec[pos + 2] & 0x1F) << 8) | sec[pos + 3]
            if program != 0:
                self.pat_programs[program] = pmt_pid

    # Decode DVB SDT service descriptors and map service IDs to names.
    # Inputs: sec.
    # Returns: None.
    # Purpose: Read channel names from the service description table.
    def _parse_sdt(self, sec: bytes) -> None:
        # Accept SDT actual (0x42) and SDT other (0x46) only.
        if len(sec) < 12 or sec[0] not in (0x42, 0x46):
            return
        loop_end = len(sec) - 4
        pos = 11
        # Walk the service loop up to the CRC; each entry has a 5-byte header.
        while pos + 5 <= loop_end:
            service_id = (sec[pos] << 8) | sec[pos + 1]
            descriptors_len = ((sec[pos + 3] & 0x0F) << 8) | sec[pos + 4]
            dpos = pos + 5
            dend = min(loop_end, dpos + descriptors_len)
            # Scan this service's descriptors for the service descriptor (tag 0x48).
            while dpos + 2 <= dend:
                tag = sec[dpos]
                length = sec[dpos + 1]
                body = sec[dpos + 2:dpos + 2 + length]
                # Skip the provider name to reach the service name field.
                if tag == 0x48 and len(body) >= 2:
                    provider_len = body[1]
                    name_pos = 2 + provider_len
                    if name_pos < len(body):
                        name_len = body[name_pos]
                        raw = body[name_pos + 1:name_pos + 1 + name_len]
                        self.service_names[service_id] = self._decode_dvb_text(raw)
                dpos += 2 + length
            pos = dend
            # EPG data arrived before the name: re-emit so the UI shows the name too.
            if service_id in self.events:
                self._emit(service_id)

    # Decode EIT present/following events and update the application callback.
    # Inputs: sec.
    # Returns: None.
    # Purpose: Read current and upcoming programme details from the stream.
    def _parse_eit(self, sec: bytes) -> None:
        # Accept only EIT present/following tables (actual 0x4E, other 0x4F).
        if len(sec) < 18 or sec[0] not in (0x4E, 0x4F):
            return
        service_id = (sec[3] << 8) | sec[4]
        version = (sec[5] >> 1) & 0x1F
        pos = 14
        end = len(sec) - 4
        events: list[dict[str, object]] = []
        # Walk the event loop up to the CRC; each event has a 12-byte header.
        while pos + 12 <= end:
            # Decode the event header: ID, start time, duration and descriptor length.
            event_id = (sec[pos] << 8) | sec[pos + 1]
            start = self._decode_dvb_datetime(sec[pos + 2:pos + 7])
            duration = self._decode_duration(sec[pos + 7:pos + 10])
            descriptors_len = ((sec[pos + 10] & 0x0F) << 8) | sec[pos + 11]
            dpos = pos + 12
            dend = min(end, dpos + descriptors_len)
            title = ""
            short_description = ""
            extended_descriptions: dict[int, str] = {}
            # Collect title and descriptions from the event's descriptors.
            while dpos + 2 <= dend:
                tag = sec[dpos]
                length = sec[dpos + 1]
                body = sec[dpos + 2:dpos + 2 + length]
                # Short event descriptor: language code, event title, short text.
                if tag == 0x4D and len(body) >= 5:
                    name_len = body[3]
                    name_end = min(len(body), 4 + name_len)
                    title = self._decode_dvb_text(body[4:name_end])
                    text_len_pos = name_end
                    if text_len_pos < len(body):
                        text_len = body[text_len_pos]
                        short_description = self._decode_dvb_text(
                            body[text_len_pos + 1:text_len_pos + 1 + text_len]
                        )
                # Extended event descriptor: optional key/value items plus free text.
                elif tag == 0x4E and len(body) >= 6:
                    descriptor_number = body[0] >> 4
                    items_length = body[4]
                    text_length_pos = 5 + items_length
                    if text_length_pos < len(body):
                        text_length = body[text_length_pos]
                        description = self._decode_dvb_text(
                            body[text_length_pos + 1:text_length_pos + 1 + text_length]
                        )
                        items: list[str] = []
                        item_pos = 5
                        items_end = min(len(body), text_length_pos)
                        # Read length-prefixed (description, value) item pairs as "key: value".
                        while item_pos < items_end:
                            item_description_length = body[item_pos]
                            item_pos += 1
                            item_description = self._decode_dvb_text(
                                body[item_pos:item_pos + item_description_length]
                            )
                            item_pos += item_description_length
                            if item_pos >= items_end:
                                break
                            item_length = body[item_pos]
                            item_pos += 1
                            item_value = self._decode_dvb_text(body[item_pos:item_pos + item_length])
                            item_pos += item_length
                            if item_description and item_value:
                                items.append(f"{item_description}: {item_value}")
                        parts = items + ([description] if description else [])
                        if parts:
                            # Extended-event text is split across numbered DVB
                            # descriptors at arbitrary character boundaries.
                            extended_descriptions[descriptor_number] = " ".join(parts)
                dpos += 2 + length
            # Events without a valid start time are dropped; otherwise build the event
            # with extended-descriptor fragments joined in descriptor-number order.
            if start is not None:
                extended_text = "".join(
                    extended_descriptions[number]
                    for number in sorted(extended_descriptions)
                )
                description = short_description.strip()
                if description and extended_text:
                    description += " "
                description += extended_text
                events.append({
                    "id": event_id,
                    "start": start,
                    "end": start + duration,
                    "title": title or tr("Text0104"),
                    "short_description": short_description.strip(),
                    "description": extended_text,
                    "version": version,
                })
            pos = dend
        if events:
            # EIT present/following can arrive as separate table sections.
            # Merge by event ID so an update containing only "Now" does not
            # erase the previously received "Next" event (or vice versa).
            merged = {event["id"]: event for event in self.events.get(service_id, [])}
            merged.update({event["id"]: event for event in events})
            # Drop events that ended more than an hour ago and keep the rest sorted.
            cutoff = datetime.now().astimezone() - timedelta(hours=1)
            self.events[service_id] = sorted(
                (event for event in merged.values() if event["end"] >= cutoff),
                key=lambda event: event["start"],
            )
            self._emit(service_id)

    # Notify the UI when a current/next pair can be determined.
    # Inputs: service_id.
    # Returns: None.
    # Purpose: Send the current and next programme details to the user interface.
    def _emit(self, service_id: int) -> None:
        now = datetime.now().astimezone()
        candidates = sorted(self.events.get(service_id, []), key=lambda e: e["start"])
        current = None
        following = None
        # Pick the event running now and the earliest event starting later.
        for event in candidates:
            start = event["start"]
            end = event["end"]
            if start <= now < end:
                current = event
            elif start > now and following is None:
                following = event
        if current or following:
            self.update_callback(service_id, self.service_names.get(service_id, ""), current, following)

    # Decode a DVB character field with common German DVB encodings.
    # Inputs: data.
    # Returns: str.
    # Purpose: Convert DVB encoded text into readable text.
    @staticmethod
    def _decode_dvb_text(data: bytes) -> str:
        if not data:
            return ""
        try:
            # Single-byte selectors 0x01-0x0B pick an ISO 8859 table (EN 300 468 Annex A).
            selectors = {
                0x01: "iso8859_5", 0x02: "iso8859_6", 0x03: "iso8859_7",
                0x04: "iso8859_8", 0x05: "iso8859_9", 0x06: "iso8859_10",
                0x07: "iso8859_11", 0x09: "iso8859_13", 0x0A: "iso8859_14",
                0x0B: "iso8859_15",
            }
            # The first byte selects the character table; without a selector
            # (first byte >= 0x20) the default table is treated as Latin-1.
            selector = data[0]
            if selector in selectors:
                text = data[1:].decode(selectors[selector], errors="replace")
            # 0x10 is followed by a 16-bit ISO 8859 part number.
            elif selector == 0x10 and len(data) >= 3 and data[1] == 0:
                table = data[2]
                codec = {
                    1: "iso8859_1", 2: "iso8859_2", 3: "iso8859_3",
                    4: "iso8859_4", 5: "iso8859_5", 6: "iso8859_6",
                    7: "iso8859_7", 8: "iso8859_8", 9: "iso8859_9",
                    10: "iso8859_10", 11: "iso8859_11", 13: "iso8859_13",
                    14: "iso8859_14", 15: "iso8859_15",
                }.get(table, "latin-1")
                text = data[3:].decode(codec, errors="replace")
            elif selector == 0x11:
                text = data[1:].decode("utf-16-be", errors="replace")
            elif selector == 0x12:
                text = data[1:].decode("euc-kr", errors="replace")
            elif selector == 0x13:
                text = data[1:].decode("gb2312", errors="replace")
            elif selector == 0x14:
                text = data[1:].decode("big5", errors="replace")
            elif selector == 0x15:
                text = data[1:].decode("utf-8", errors="replace")
            else:
                text = data.decode("latin-1", errors="replace")
            # Strip remaining control codes (e.g. DVB emphasis markers) but keep tabs/newlines.
            return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).strip()
        except Exception:
            return data.decode("latin-1", errors="replace").strip()

    # Decode the five-byte DVB UTC/MJD date-time representation.
    # Inputs: data.
    # Returns: datetime | None.
    # Purpose: Convert a DVB date and time value into the computer local time.
    @staticmethod
    def _decode_dvb_datetime(data: bytes) -> datetime | None:
        if len(data) != 5 or data == b"\xff\xff\xff\xff\xff":
            return None
        # Convert the Modified Julian Date to year/month/day (EN 300 468 Annex C).
        mjd = (data[0] << 8) | data[1]
        y = int((mjd - 15078.2) / 365.25)
        m = int((mjd - 14956.1 - int(y * 365.25)) / 30.6001)
        d = mjd - 14956 - int(y * 365.25) - int(m * 30.6001)
        k = 1 if m in (14, 15) else 0
        year = y + k + 1900
        month = m - 1 - k * 12
        # Time is BCD-coded UTC; non-decimal nibbles or invalid dates yield None.
        try:
            hour = int(f"{data[2] >> 4}{data[2] & 0x0F}")
            minute = int(f"{data[3] >> 4}{data[3] & 0x0F}")
            second = int(f"{data[4] >> 4}{data[4] & 0x0F}")
            return datetime(year, month, d, hour, minute, second, tzinfo=timezone.utc).astimezone()
        except (ValueError, OverflowError):
            return None

    # Decode a DVB three-byte BCD duration into a timedelta.
    # Inputs: data.
    # Returns: timedelta.
    # Purpose: Convert a DVB duration value into a time interval.
    @staticmethod
    def _decode_duration(data: bytes) -> timedelta:
        if len(data) != 3:
            return timedelta(0)
        try:
            h = int(f"{data[0] >> 4}{data[0] & 0x0F}")
            m = int(f"{data[1] >> 4}{data[1] & 0x0F}")
            s = int(f"{data[2] >> 4}{data[2] & 0x0F}")
            return timedelta(hours=h, minutes=m, seconds=s)
        except ValueError:
            return timedelta(0)
