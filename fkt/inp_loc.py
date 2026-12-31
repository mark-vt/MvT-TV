"""
inp_loc.py
----------
Input source: local DVB-S/S2 adapter through the Linux DVB API.

Part of MvT_TV.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import select
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fkt.mvt_common import StreamReceiver, dprint, tr

TS_PACKET_SIZE = 188


# ----- Linux DVB API (DVB-S/S2) ----------------------------------------------

# Inputs: direction, nr, size.
# Returns: int.
# Purpose: Linux _IOC() request number for the DVB ioctl type 'o'.
def _dvb_ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("o") << 8) | nr


class _DtvPropertyBuffer(ctypes.Structure):
    # Mirror of the buffer member of the kernel's dtv_property union.
    _fields_ = [("data", ctypes.c_uint8 * 32), ("len", ctypes.c_uint32),
                ("reserved1", ctypes.c_uint32 * 3), ("reserved2", ctypes.c_void_p)]


class _DtvPropertyUnion(ctypes.Union):
    # Value of a property: a single integer or a data buffer.
    _fields_ = [("data", ctypes.c_uint32), ("buffer", _DtvPropertyBuffer)]


class _DtvProperty(ctypes.Structure):
    # struct dtv_property is declared __attribute__((packed)) (76 bytes).
    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("cmd", ctypes.c_uint32), ("reserved", ctypes.c_uint32 * 3),
                ("u", _DtvPropertyUnion), ("result", ctypes.c_int)]


class _DtvProperties(ctypes.Structure):
    # Argument of FE_SET_PROPERTY: count and pointer to the property array.
    _fields_ = [("num", ctypes.c_uint32), ("props", ctypes.POINTER(_DtvProperty))]


# ioctl request numbers of the frontend (FE_*) and demux (DMX_*) devices.
FE_SET_TONE = _dvb_ioc(0, 66, 0)
FE_SET_VOLTAGE = _dvb_ioc(0, 67, 0)
FE_DISEQC_SEND_MASTER_CMD = _dvb_ioc(1, 63, 7)
FE_READ_STATUS = _dvb_ioc(2, 69, 4)
FE_SET_PROPERTY = _dvb_ioc(1, 82, ctypes.sizeof(_DtvProperties))
DMX_STOP = _dvb_ioc(0, 42, 0)
DMX_SET_PES_FILTER = _dvb_ioc(1, 44, 20)
DMX_SET_BUFFER_SIZE = _dvb_ioc(0, 45, 0)
DMX_ADD_PID = _dvb_ioc(1, 51, 2)
DMX_REMOVE_PID = _dvb_ioc(1, 52, 2)
# DVBv5 property commands and enum values from linux/dvb/frontend.h and dmx.h.
DTV_TUNE, DTV_CLEAR, DTV_FREQUENCY, DTV_MODULATION = 1, 2, 3, 4
DTV_INVERSION, DTV_SYMBOL_RATE, DTV_INNER_FEC = 6, 8, 9
DTV_PILOT, DTV_ROLLOFF, DTV_DELIVERY_SYSTEM = 12, 13, 17
SYS_DVBS, SYS_DVBS2 = 5, 6
SEC_VOLTAGE_13, SEC_VOLTAGE_18 = 0, 1
SEC_TONE_ON, SEC_TONE_OFF = 0, 1
FE_HAS_LOCK = 0x10
DMX_IN_FRONTEND, DMX_OUT_TS_TAP, DMX_PES_OTHER, DMX_IMMEDIATE_START = 0, 2, 20, 4
INVERSION_AUTO, FEC_AUTO, ROLLOFF_AUTO, PILOT_AUTO = 2, 9, 3, 2
# Map the SAT>IP URL parameter values (fec, mtype, ro, plts) to kernel enum values.
_DVB_FEC = {"12": 1, "23": 2, "34": 3, "45": 4, "56": 5, "67": 6, "78": 7,
            "89": 8, "35": 10, "910": 11, "25": 12}
_DVB_MODULATION = {"qpsk": 0, "8psk": 9, "16apsk": 10, "32apsk": 11}
_DVB_ROLLOFF = {"0.35": 0, "0.20": 1, "0.25": 2}
_DVB_PILOT = {"on": 0, "off": 1}


@dataclass
class DvbTuning:
    """DVB-S/S2 tuning data taken from a SAT>IP style M3U URL."""

    frequency_mhz: float
    polarization: str
    symbol_rate: int
    system: str = "dvbs"
    modulation: str | None = None
    fec: str | None = None
    rolloff: str | None = None
    pilot: str | None = None
    source: int = 1

    # Inputs: url.
    # Returns: DvbTuning.
    # Purpose: Read freq, pol, sr, msys, mtype, fec, ro, plts and src from the URL.
    @classmethod
    def from_url(cls, url: str) -> DvbTuning:
        # Lower-cased parameter names and values; the last occurrence wins.
        query = {key.lower(): values[-1].strip().lower()
                 for key, values in parse_qs(urlsplit(url).query).items() if values}
        # freq and sr are mandatory; missing or malformed values make the URL invalid.
        try:
            return cls(
                frequency_mhz=float(query["freq"]),
                polarization=query.get("pol", "h")[:1],
                symbol_rate=int(float(query["sr"])),
                system=query.get("msys", "dvbs"),
                modulation=query.get("mtype"),
                fec=query.get("fec"),
                rolloff=query.get("ro"),
                pilot=query.get("plts"),
                source=max(1, int(query.get("src", "1"))),
            )
        except (KeyError, ValueError) as exc:
            raise ValueError(tr("Text0129", url=url)) from exc

    # Inputs: none.
    # Returns: tuple.
    # Purpose: Identity of the transponder; channels with the same key share a tuner.
    def key(self) -> tuple:
        return (self.source, round(self.frequency_mhz), "h" if self.polarization in "hl" else "v")


@dataclass
class LnbConfig:
    """Universal LNB parameters in MHz."""

    lof_low: float = 9750.0
    lof_high: float = 10600.0
    switch: float = 11700.0


class DvbReceiver(StreamReceiver):
    """Receive a DVB-S/S2 transponder through the Linux DVB API.

    The frontend is tuned (universal LNB, DiSEqC 1.0 port from 'src'),
    the demux passes all requested PIDs to the dvr device and a receive
    thread hands the TS data to the consumers. Several programmes of the
    same transponder share one receiver by adding their PIDs.
    """

    # Inputs: adapter, tuning, lnb, pids.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, adapter: int, tuning: DvbTuning, lnb: LnbConfig, pids: set[int]) -> None:
        super().__init__()
        self.adapter = adapter
        self.tuning = tuning
        self.lnb = lnb
        # PID 0x2000 is the kernel's wildcard for "pass the whole transport stream".
        self.pids: set[int] = set(pids) or {0x2000}
        # Device nodes of the adapter: frontend (tuner), demux and dvr (TS output).
        self.base = Path(f"/dev/dvb/adapter{adapter}")
        self.fe_fd: int | None = None
        self.dmx_fd: int | None = None
        self.dvr_fd: int | None = None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.pid_lock = threading.Lock()
        self.overflows = 0

    # Inputs: none.
    # Returns: None.
    # Purpose: Tune, wait for the signal lock and start the receive thread.
    def start(self) -> None:
        try:
            # Tune the frontend and give up if no signal lock is reached within 5 s.
            self.fe_fd = os.open(self.base / "frontend0", os.O_RDWR | os.O_NONBLOCK)
            self._tune()
            if not self._wait_lock(5.0):
                raise RuntimeError(tr("Text0130", adapter=self.adapter,
                                      frequency=f"{self.tuning.frequency_mhz:g}",
                                      polarization=self.tuning.polarization.upper()))
            # Open the dvr output with a large kernel buffer (best effort) to avoid overflows.
            self.dvr_fd = os.open(self.base / "dvr0", os.O_RDONLY | os.O_NONBLOCK)
            try:
                fcntl.ioctl(self.dvr_fd, DMX_SET_BUFFER_SIZE, 8 * 1024 * 1024)
            except OSError:
                pass
            # Route the first PID to dvr via a TS-tap PES filter (dmx_pes_filter_params),
            # then add the remaining PIDs to the same filter.
            self.dmx_fd = os.open(self.base / "demux0", os.O_RDWR | os.O_NONBLOCK)
            pids = sorted(self.pids)
            fcntl.ioctl(self.dmx_fd, DMX_SET_PES_FILTER, struct.pack(
                "=HxxIIII", pids[0], DMX_IN_FRONTEND, DMX_OUT_TS_TAP, DMX_PES_OTHER,
                DMX_IMMEDIATE_START))
            for pid in pids[1:]:
                fcntl.ioctl(self.dmx_fd, DMX_ADD_PID, struct.pack("=H", pid))
        # On any failure release the opened devices before reporting the error.
        except OSError as exc:
            self.stop()
            raise RuntimeError(tr("Text0131", adapter=self.adapter, error=exc.strerror or exc)) from exc
        except Exception:
            self.stop()
            raise
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._receive, name=f"DVB-adapter{self.adapter}", daemon=True)
        self.thread.start()

    # Inputs: none.
    # Returns: None.
    # Purpose: Set LNB voltage/tone, send DiSEqC and tune the transponder.
    def _tune(self) -> None:
        t = self.tuning
        # Universal LNB: choose band and local oscillator, compute the IF frequency
        # the tuner must use; horizontal (or left) polarisation needs 18 V.
        high_band = t.frequency_mhz >= self.lnb.switch
        lof = self.lnb.lof_high if high_band else self.lnb.lof_low
        intermediate_khz = int(round(abs(t.frequency_mhz - lof) * 1000))
        horizontal = t.polarization in "hl"
        # 22 kHz tone must be off while DiSEqC is sent; set the polarisation voltage first.
        fcntl.ioctl(self.fe_fd, FE_SET_TONE, SEC_TONE_OFF)
        fcntl.ioctl(self.fe_fd, FE_SET_VOLTAGE, SEC_VOLTAGE_18 if horizontal else SEC_VOLTAGE_13)
        time.sleep(0.015)
        # DiSEqC 1.0 committed switch: port, polarisation and band.
        bits = ((t.source - 1) & 0x03) << 2 | (0x02 if horizontal else 0) | (0x01 if high_band else 0)
        fcntl.ioctl(self.fe_fd, FE_DISEQC_SEND_MASTER_CMD,
                    struct.pack("=6sB", bytes((0xE0, 0x10, 0x38, 0xF0 | bits, 0, 0)), 4))
        time.sleep(0.015)
        # Now enable the 22 kHz tone for the high band (selects the LNB oscillator).
        fcntl.ioctl(self.fe_fd, FE_SET_TONE, SEC_TONE_ON if high_band else SEC_TONE_OFF)
        time.sleep(0.015)
        # DVBv5 property list: clear, set the tuning parameters, then DTV_TUNE last.
        dvbs2 = t.system == "dvbs2"
        properties = [
            (DTV_CLEAR, 0),
            (DTV_DELIVERY_SYSTEM, SYS_DVBS2 if dvbs2 else SYS_DVBS),
            (DTV_FREQUENCY, intermediate_khz),
            (DTV_SYMBOL_RATE, t.symbol_rate * 1000),
            (DTV_INNER_FEC, _DVB_FEC.get(t.fec or "", FEC_AUTO)),
            (DTV_INVERSION, INVERSION_AUTO),
        ]
        # Use the given modulation; DVB-S without one is always QPSK, DVB-S2 auto-detects.
        if t.modulation in _DVB_MODULATION:
            properties.append((DTV_MODULATION, _DVB_MODULATION[t.modulation]))
        elif not dvbs2:
            properties.append((DTV_MODULATION, _DVB_MODULATION["qpsk"]))
        # Roll-off and pilots only exist for DVB-S2.
        if dvbs2:
            properties.append((DTV_ROLLOFF, _DVB_ROLLOFF.get(t.rolloff or "", ROLLOFF_AUTO)))
            properties.append((DTV_PILOT, _DVB_PILOT.get(t.pilot or "", PILOT_AUTO)))
        properties.append((DTV_TUNE, 0))
        # Pack the list into a C array of dtv_property and submit it in one ioctl.
        array = (_DtvProperty * len(properties))()
        for item, (command, value) in zip(array, properties):
            item.cmd = command
            item.u.data = value
        request = _DtvProperties(len(properties), ctypes.cast(array, ctypes.POINTER(_DtvProperty)))
        fcntl.ioctl(self.fe_fd, FE_SET_PROPERTY, request)
        dprint(f"[DVB] Adapter {self.adapter}: {t.frequency_mhz:g} MHz {t.polarization.upper()} "
               f"SR {t.symbol_rate} {t.system} (ZF {intermediate_khz} kHz, "
               f"{'High' if high_band else 'Low'}-Band, DiSEqC {t.source})", flush=True)

    # Inputs: timeout.
    # Returns: bool.
    # Purpose: Wait until the frontend reports FE_HAS_LOCK.
    def _wait_lock(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        status = bytearray(4)
        # Poll the frontend status every 100 ms until it reports lock or time runs out.
        while time.monotonic() < deadline:
            try:
                fcntl.ioctl(self.fe_fd, FE_READ_STATUS, status, True)
                if int.from_bytes(status, sys.byteorder) & FE_HAS_LOCK:
                    return True
            except OSError:
                pass
            time.sleep(0.1)
        return False

    # Inputs: none.
    # Returns: None.
    # Purpose: Read the dvr device and pass the data to the consumers.
    def _receive(self) -> None:
        fd = self.dvr_fd
        # Wait up to 0.5 s for data so the stop flag is re-checked regularly.
        while not self.stop_event.is_set() and fd is not None:
            try:
                readable, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            # Read up to 1024 TS packets at once.
            try:
                data = os.read(fd, TS_PACKET_SIZE * 1024)
            except BlockingIOError:
                continue
            except OSError as exc:
                if exc.errno == errno.EOVERFLOW:
                    # The kernel buffer overflowed: data was lost.
                    self.overflows += 1
                    dprint(f"[DVB] Adapter {self.adapter}: Pufferüberlauf, Daten verloren", flush=True)
                    continue
                # Other read errors are fatal; record them unless we are shutting down.
                if not self.stop_event.is_set():
                    self.error = exc
                break
            if data:
                self._dispatch(data)

    # Inputs: pids.
    # Returns: None.
    # Purpose: Pass additional PIDs through the demux.
    def add_pids(self, pids: set[int]) -> None:
        with self.pid_lock:
            # Add each new PID to the running filter; nothing to do while the
            # whole TS (0x2000) is passed. Failed PIDs are not recorded.
            for pid in sorted(set(pids) - self.pids):
                if 0x2000 in self.pids:
                    break
                if self.dmx_fd is not None:
                    try:
                        fcntl.ioctl(self.dmx_fd, DMX_ADD_PID, struct.pack("=H", pid))
                    except OSError as exc:
                        dprint(f"[DVB] PID {pid} nicht hinzugefügt: {exc}", flush=True)
                        continue
                self.pids.add(pid)

    # Inputs: pids.
    # Returns: None.
    # Purpose: Stop passing PIDs that no consumer needs any more.
    def remove_pids(self, pids: set[int]) -> None:
        with self.pid_lock:
            # Remove PIDs from the filter but keep at least one so the filter never
            # becomes empty; PIDs whose removal fails stay recorded.
            for pid in sorted(set(pids) & self.pids):
                if len(self.pids) <= 1:
                    break
                if self.dmx_fd is not None:
                    try:
                        fcntl.ioctl(self.dmx_fd, DMX_REMOVE_PID, struct.pack("=H", pid))
                    except OSError:
                        continue
                self.pids.discard(pid)

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop receiving and close the DVB devices.
    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
        self.thread = None
        # Stop the demux filter, then close demux, dvr and frontend.
        if self.dmx_fd is not None:
            try:
                fcntl.ioctl(self.dmx_fd, DMX_STOP)
            except OSError:
                pass
        for name in ("dmx_fd", "dvr_fd", "fe_fd"):
            fd = getattr(self, name)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, name, None)

    # Inputs: none.
    # Returns: str.
    # Purpose: Short receive statistics for error messages.
    def describe(self) -> str:
        return tr("Text0132", adapter=self.adapter, bytes=self.bytes_received, overflows=self.overflows)
