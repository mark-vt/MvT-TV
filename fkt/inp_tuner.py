"""
inp_tuner.py
------------
Receiver management: hands out receivers for the input sources (SAT>IP,
TVHeadend, DVB API); users of the same source share one receiver.

Part of MvT_TV.
"""

from __future__ import annotations

import collections
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from fkt.inp_exif import SatIpClient
from fkt.inp_loc import DvbReceiver, DvbTuning, LnbConfig
from fkt.inp_tvh import TvheadendClient
from fkt.mvt_common import ByteQueue, StreamReceiver, dprint, tr

if TYPE_CHECKING:
    from MvT_TV import Channel, Config


class ReceiverLease:
    """Use of a (possibly shared) receiver by one consumer group."""

    # Inputs: manager, key, receiver, consumers, pids.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, manager: TunerManager, key: tuple, receiver: StreamReceiver,
                 consumers: list[Callable[[bytes], None]], pids: set[int]) -> None:
        self.manager = manager
        self.key = key
        self.receiver = receiver
        self.consumers = list(consumers)
        self.pids = set(pids)
        self.released = False

    # Inputs: pids.
    # Returns: None.
    # Purpose: Request PIDs learnt later (e.g. from the PMT).
    def add_pids(self, pids: set[int]) -> None:
        self.manager._add_pids(self, pids)

    # Inputs: consumer.
    # Returns: None.
    # Purpose: Attach another consumer to the running receiver.
    def add_consumer(self, consumer: Callable[[bytes], None]) -> None:
        with self.manager.lock:
            if self.released or consumer in self.consumers:
                return
            self.consumers.append(consumer)
            self.receiver.add_consumer(consumer)

    # Inputs: consumer.
    # Returns: None.
    # Purpose: Detach a consumer; the receiver keeps running for the others.
    def remove_consumer(self, consumer: Callable[[bytes], None]) -> None:
        with self.manager.lock:
            if consumer not in self.consumers:
                return
            self.consumers.remove(consumer)
            self.receiver.remove_consumer(consumer)

    # Inputs: none.
    # Returns: None.
    # Purpose: Give the receiver back; it stops when nobody uses it any more.
    def release(self) -> None:
        self.manager._release(self)


class TunerManager:
    """Hand out receivers. Users of the same source share one receiver.

    SAT>IP and TVHeadend: one stream per channel URL (a second programme gets
    its own stream). DVB API: one receiver per transponder; a programme on
    another transponder needs another free adapter.
    """

    # Inputs: config.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, config: Config) -> None:
        self.config = config
        self.lock = threading.RLock()
        self.active: dict[tuple, dict] = {}

    # Inputs: none.
    # Returns: list[int].
    # Purpose: DVB adapters that may be used.
    def dvb_adapters(self) -> list[int]:
        setting = self.config.get("dvb_adapters").strip().lower()
        if setting and setting != "auto":
            return [int(part) for part in re.split(r"[,\s]+", setting) if part.isdigit()]
        found = []
        for path in Path("/dev/dvb").glob("adapter*"):
            match = re.fullmatch(r"adapter(\d+)", path.name)
            if match and (path / "frontend0").exists():
                found.append(int(match.group(1)))
        return sorted(found)

    # Inputs: channel, consumers.
    # Returns: ReceiverLease.
    # Purpose: Start (or share) a receiver for the channel and attach the consumers.
    def acquire(self, channel: Channel, consumers: list[Callable[[bytes], None]]) -> ReceiverLease:
        mode = self.config.get("source_mode").lower()
        pids: set[int] = set()
        with self.lock:
            if mode == "dvbapi":
                tuning = DvbTuning.from_url(channel.url)
                key = ("dvb", *tuning.key())
                pids = set(channel.pids) | {0x00, 0x11, 0x12} if channel.pids else set()
            else:
                key = (mode, channel.url)
            entry = self.active.get(key)
            if entry is None:
                if mode == "dvbapi":
                    used = {e["receiver"].adapter for e in self.active.values()
                            if isinstance(e["receiver"], DvbReceiver)}
                    free = [a for a in self.dvb_adapters() if a not in used]
                    if not free:
                        raise RuntimeError(tr("Text0133"))
                    lnb = LnbConfig(*(float(self.config.get(k).replace(",", "."))
                                      for k in ("lnb_lof_low", "lnb_lof_high", "lnb_switch")))
                    receiver: StreamReceiver = DvbReceiver(free[0], tuning, lnb, pids)
                elif mode == "tvheadend":
                    receiver = TvheadendClient(
                        channel.url, self.config.get("tvh_username"),
                        self.config.get("tvh_password"), self.config.get("tvh_login_mode"))
                else:
                    receiver = SatIpClient(self.config.get("exip_ip"),
                                           int(self.config.get("rtsp_port")), channel.url)
                for consumer in consumers:
                    receiver.add_consumer(consumer)
                try:
                    receiver.start()
                except Exception:
                    receiver.stop()
                    raise
                entry = {"receiver": receiver, "users": 0, "pids": collections.Counter()}
                self.active[key] = entry
            else:
                receiver = entry["receiver"]
                receiver.add_pids(pids)
                for consumer in consumers:
                    receiver.add_consumer(consumer)
            entry["users"] += 1
            entry["pids"].update(pids)
            return ReceiverLease(self, key, receiver, consumers, pids)

    def _add_pids(self, lease: ReceiverLease, pids: set[int]) -> None:
        with self.lock:
            entry = self.active.get(lease.key)
            new = set(pids) - lease.pids
            if entry is None or lease.released or not new:
                return
            lease.pids |= new
            entry["pids"].update(new)
            lease.receiver.add_pids(new)

    def _release(self, lease: ReceiverLease) -> None:
        with self.lock:
            if lease.released:
                return
            lease.released = True
            for consumer in lease.consumers:
                lease.receiver.remove_consumer(consumer)
            entry = self.active.get(lease.key)
            if entry is None:
                return
            entry["users"] -= 1
            entry["pids"].subtract(lease.pids)
            if entry["users"] <= 0:
                del self.active[lease.key]
                receiver = entry["receiver"]
            else:
                unused = {pid for pid in lease.pids if entry["pids"][pid] <= 0}
                lease.receiver.remove_pids(unused)
                return
        receiver.stop()

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop all receivers (program end).
    def shutdown(self) -> None:
        with self.lock:
            entries = list(self.active.values())
            self.active.clear()
        for entry in entries:
            entry["receiver"].stop()


class ThreadedConsumer:
    """Run a slow consumer (e.g. the DVB-SI parser) in its own thread so the
    receive thread never waits for it."""

    # Inputs: callback, name, max_bytes.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, callback: Callable[[bytes], None], name: str,
                 max_bytes: int = 8 * 1024 * 1024) -> None:
        self.callback = callback
        self.queue = ByteQueue(max_bytes)
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    # Inputs: data.
    # Returns: None.
    # Purpose: Queue data without blocking (dropped if the consumer lags behind).
    def feed(self, data: bytes) -> None:
        self.queue.put(data)

    def _run(self) -> None:
        while True:
            data = self.queue.get(timeout=1.0)
            if data is None:
                if self.queue.closed:
                    return
                continue
            try:
                self.callback(data)
            except Exception as exc:
                dprint(f"[{self.thread.name}] {exc}", flush=True)

    # Inputs: none.
    # Returns: None.
    # Purpose: Stop the consumer thread; queued data is discarded.
    def stop(self) -> None:
        with self.queue.cond:
            self.queue.items.clear()
            self.queue.size = 0
        self.queue.close()
        if self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
