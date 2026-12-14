"""
inp_exif.py
-----------
Input source: SAT>IP (Kathrein EXIP) via RTSP/RTP.

Part of MvT_TV.
"""

from __future__ import annotations

import re
import socket
import threading
from urllib.parse import urlsplit, urlunsplit

from fkt import mvt_common
from fkt.mvt_common import StreamReceiver, dprint, tr


class SatIpClient(StreamReceiver):
    """Minimal SAT>IP RTSP client for an unicast RTP/MPEG-TS session.

    A new local UDP port pair is allocated for every tune operation.
    RTSP SETUP negotiates RTP/RTCP ports and PLAY starts the selected
    transponder/service. The RTP payloads (MPEG-TS) go to the consumers.
    """

    # Inputs: exip_ip, rtsp_port, url.
    # Returns: None.
    # Purpose: Create the object and set up the values and resources it needs.
    def __init__(self, exip_ip: str, rtsp_port: int, url: str) -> None:
        super().__init__()
        self.exip_ip = exip_ip
        self.rtsp_port = rtsp_port
        self.url = url

        self.rtsp_sock: socket.socket | None = None
        self.rtsp_lock = threading.Lock()
        self.rtp_sock: socket.socket | None = None
        self.session: str | None = None
        self.rtsp_uri: str | None = None
        self.cseq = 1
        self.stop_event = threading.Event()
        self.receive_thread: threading.Thread | None = None
        self.keepalive_thread: threading.Thread | None = None
        self.last_url = ""
        self.rtp_packets = 0
        self.rtp_valid_packets = 0
        self.ts_payloads = 0
        self.trace_last = 0.0
        self.last_rtp_sequence: int | None = None
        self.rtp_sequence_gaps = 0
        self.rtp_bad_packets = 0

    # Inputs: none.
    # Returns: None.
    # Purpose: Tune the configured URL and start receiving.
    def start(self) -> None:
        self.tune(self.url)

    # Inputs: none.
    # Returns: str.
    # Purpose: Short receive statistics for error messages.
    def describe(self) -> str:
        return tr("Text0121", rtp=self.rtp_packets, ts=self.ts_payloads,
                  gaps=self.rtp_sequence_gaps, bytes=self.bytes_received)

    # Create the UDP sockets used for RTP reception and local forwarding.
    # Inputs: none.
    # Returns: int.
    # Purpose: Open a local UDP socket so the receiver can send RTP packets to this application.
    def _open_udp(self) -> int:
        self.rtp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rtp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # A large kernel buffer absorbs short pauses of the Python threads.
        # Linux silently limits this to net.core.rmem_max.
        try:
            self.rtp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        except OSError:
            pass
        self.rtp_sock.bind(("0.0.0.0", 0))
        self.rtp_sock.settimeout(1.0)
        try:
            actual = self.rtp_sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
            dprint(f"[RTP] Empfangspuffer: {actual} Bytes", flush=True)
        except OSError:
            pass
        return self.rtp_sock.getsockname()[1]

    # Open the RTSP TCP connection and reset the RTSP sequence counter.
    # Inputs: none.
    # Returns: None.
    # Purpose: Connect to the receiver using RTSP, the protocol used to start and control the stream.
    def _open_rtsp(self) -> None:
        self.rtsp_sock = socket.create_connection(
            (self.exip_ip, self.rtsp_port), timeout=5.0
        )
        self.rtsp_sock.settimeout(5.0)
        self.cseq = 1

    # Send one RTSP request and return the complete response header/body.
    # Inputs: method, uri, headers.
    # Returns: str.
    # Purpose: Send one RTSP command and return the receiver response.
    def _request(self, method: str, uri: str, headers: dict[str, str] | None = None) -> str:
        with self.rtsp_lock:
            if self.rtsp_sock is None:
                raise RuntimeError(tr("Text0122"))

            lines = [
                f"{method} {uri} RTSP/1.0",
                f"CSeq: {self.cseq}",
                f"User-Agent: {mvt_common.APP_NAME}/1.0",
            ]
            self.cseq += 1

            if headers:
                for key, value in headers.items():
                    lines.append(f"{key}: {value}")

            data = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
            self.rtsp_sock.sendall(data)

            response = self._recv_rtsp_response()
        status = response.split("\r\n", 1)[0]
        if not re.search(r"RTSP/1\.[0-9]\s+2\d\d", status):
            raise RuntimeError(tr("Text0123", status=status))
        return response

    # Keep the Kathrein RTSP session alive while RTP is playing.
    # Inputs: session_header.
    # Returns: None.
    # Purpose: Periodically contact the receiver so it keeps the current stream session open.
    def _start_keepalive(self, session_header: str) -> None:
        timeout_match = re.search(r"(?i)(?:^|;)\s*timeout\s*=\s*(\d+)", session_header)
        session_timeout = int(timeout_match.group(1)) if timeout_match else 60
        interval = max(5, min(20, session_timeout // 2))

        # Inputs: none.
        # Returns: None.
        # Purpose: Keep the receiver session open while the stream is playing.
        def keepalive_loop() -> None:
            while not self.stop_event.wait(interval):
                if not self.rtsp_uri or not self.session:
                    return
                try:
                    self._request(
                        "OPTIONS", self.rtsp_uri,
                        {"Session": self.session},
                    )
                except Exception as exc:
                    if not self.stop_event.is_set():
                        dprint(f"[SAT>IP] RTSP-Keepalive fehlgeschlagen: {exc}", flush=True)
                    return

        self.keepalive_thread = threading.Thread(
            target=keepalive_loop, name="SATIP-Keepalive", daemon=True
        )
        self.keepalive_thread.start()

    # Read an RTSP response including its optional message body.
    # Inputs: none.
    # Returns: str.
    # Purpose: Read one complete RTSP response, including its body if present.
    def _recv_rtsp_response(self) -> str:
        assert self.rtsp_sock is not None
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.rtsp_sock.recv(4096)
            if not chunk:
                raise ConnectionError(tr("Text0124"))
            data += chunk

        header, rest = data.split(b"\r\n\r\n", 1)
        header_text = header.decode("latin1")
        match = re.search(r"(?im)^Content-Length:\s*(\d+)\s*$", header_text)
        content_length = int(match.group(1)) if match else 0

        while len(rest) < content_length:
            chunk = self.rtsp_sock.recv(4096)
            if not chunk:
                break
            rest += chunk

        return (header + b"\r\n\r\n" + rest[:content_length]).decode("latin1")

    # Extract a named RTSP header from a response.
    # Inputs: response, name.
    # Returns: str | None.
    # Purpose: Find and return a named header from an RTSP response.
    @staticmethod
    def _header(response: str, name: str) -> str | None:
        match = re.search(rf"(?im)^{re.escape(name)}:\s*(.+?)\s*$", response)
        return match.group(1).strip() if match else None

    # Extract the RTP client port negotiated by SETUP.
    # Inputs: response.
    # Returns: int | None.
    # Purpose: Read the receiver RTP port from its RTSP transport response.
    @staticmethod
    def _transport_server_port(response: str) -> int | None:
        transport = SatIpClient._header(response, "Transport") or ""
        match = re.search(r"server_port=(\d+)", transport)
        return int(match.group(1)) if match else None

    # Start the RTP receive thread which hands the RTP payloads to the consumers.
    # Inputs: none.
    # Returns: None.
    # Purpose: Receive RTP packets and extract the MPEG-TS data.
    def _start_receiver(self) -> None:
        self.stop_event.clear()

        # Inputs: none.
        # Returns: None.
        # Purpose: Receive video packets from the receiver and pass them to the consumers.
        def receive_loop() -> None:
            assert self.rtp_sock is not None
            while not self.stop_event.is_set():
                try:
                    packet, _addr = self.rtp_sock.recvfrom(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break

                self.rtp_packets += 1

                # Trace only the first packet and every 1000th packet so printing
                # cannot overload the receive loop and cause UDP packet loss.
                if self.rtp_packets == 1 or self.rtp_packets % 1000 == 0:
                    dprint(
                        f"[RTP] packet={self.rtp_packets} bytes={len(packet)} "
                        f"from={_addr}",
                        flush=True,
                    )

                # RTP header is normally 12 bytes. CSRC and extension fields
                # are handled so the consumers receive a clean MPEG-TS payload.
                if len(packet) < 12:
                    self.rtp_bad_packets += 1
                    continue
                if (packet[0] >> 6) != 2:
                    self.rtp_bad_packets += 1
                    continue

                # Check the RTP sequence number for dropped UDP/RTP packets.
                sequence = int.from_bytes(packet[2:4], "big")
                if self.last_rtp_sequence is not None:
                    expected = (self.last_rtp_sequence + 1) & 0xFFFF
                    if sequence != expected:
                        gap = (sequence - expected) & 0xFFFF
                        if 0 < gap < 0x8000:
                            self.rtp_sequence_gaps += gap
                            dprint(
                                f"[RTP] SEQUENCE GAP: expected={expected} "
                                f"received={sequence} missing={gap}",
                                flush=True,
                            )
                self.last_rtp_sequence = sequence

                cc = packet[0] & 0x0F
                has_extension = bool(packet[0] & 0x10)
                offset = 12 + cc * 4
                if len(packet) < offset:
                    continue

                if has_extension:
                    if len(packet) < offset + 4:
                        continue
                    extension_length = int.from_bytes(
                        packet[offset + 2:offset + 4], "big"
                    )
                    offset += 4 + extension_length * 4

                if packet[0] & 0x20:
                    if not packet:
                        continue
                    padding = packet[-1]
                    if padding:
                        packet = packet[:-padding]

                payload = packet[offset:]
                if not payload:
                    continue

                self.rtp_valid_packets += 1
                if len(payload) >= 188 and payload[0] == 0x47:
                    good_ts = all(payload[i] == 0x47 for i in range(0, min(len(payload), 188 * 7), 188))
                    if good_ts:
                        self.ts_payloads += 1

                # Consumers only queue the data, so the time-critical receive
                # loop is never delayed by parsing or disk writes.
                self._dispatch(payload)

        self.receive_thread = threading.Thread(
            target=receive_loop, name="SATIP-RTP", daemon=True
        )
        self.receive_thread.start()

    # Tune the EXIP to one complete SAT>IP URL and start RTP delivery.
    # Inputs: url.
    # Returns: None.
    # Purpose: Ask the SAT>IP receiver to start sending the selected channel.
    def tune(self, url: str) -> None:
        self.stop()
        self.rtp_packets = 0
        self.rtp_valid_packets = 0
        self.ts_payloads = 0
        self.bytes_received = 0
        self.last_rtp_sequence = None
        self.rtp_sequence_gaps = 0
        self.rtp_bad_packets = 0
        self.last_url = url

        parts = urlsplit(url)
        if parts.scheme.lower() not in ("rtsp", "http", "https"):
            raise ValueError(tr("Text0125", url=url))

        # Kathrein playlists commonly contain an HTTP URL such as
        # http://192.168.0.36/?src=1&freq=... . The EXIP expects this query
        # as an RTSP request, so only the transport scheme/host are replaced.
        path = parts.path or "/"
        uri = urlunsplit(("rtsp", f"{self.exip_ip}:{self.rtsp_port}",
                          path, parts.query, ""))
        self.rtsp_uri = uri

        local_rtp_port = self._open_udp()
        self._open_rtsp()

        transport = (
            f"RTP/AVP;unicast;client_port={local_rtp_port}-"
            f"{local_rtp_port + 1}"
        )
        dprint("\n=== SAT>IP SETUP ===", flush=True)
        dprint(f"URL:       {url}", flush=True)
        dprint(f"RTSP URI:  {uri}", flush=True)
        dprint(f"Transport: {transport}", flush=True)

        response = self._request(
            "SETUP",
            uri,
            {"Transport": transport},
        )
        dprint("SETUP response:", response.replace("\r", "").strip(), flush=True)

        self.session = self._header(response, "Session")
        if self.session:
            self.session = self.session.split(";", 1)[0]

        dprint(f"Local RTP port: {local_rtp_port}", flush=True)
        dprint(f"Server port:    {self._transport_server_port(response)}", flush=True)
        dprint(f"Session:        {self.session}", flush=True)

        self._start_receiver()

        headers = {}
        if self.session:
            headers["Session"] = self.session

        play_response = self._request("PLAY", uri, headers)
        dprint("PLAY response:", play_response.replace("\r", "").strip(), flush=True)
        if self.session:
            self._start_keepalive(self._header(response, "Session") or self.session)
        dprint("RTP receiver started; waiting for packets...", flush=True)

    # Print a compact receive summary for diagnosing SAT>IP/RTP problems.
    # Inputs: prefix.
    # Returns: None.
    # Purpose: Print counts that help diagnose missing or invalid stream packets.
    def print_trace(self, prefix: str = "SAT>IP") -> None:
        dprint(
            f"[{prefix}] RTP packets={self.rtp_packets}, "
            f"valid RTP={self.rtp_valid_packets}, TS payloads={self.ts_payloads}, "
            f"received={self.bytes_received} bytes",
            flush=True,
        )

    # Stop the current RTSP session and close all associated sockets.
    # Inputs: none.
    # Returns: None.
    # Purpose: Stop the relevant player or service and release its resources.
    def stop(self) -> None:
        self.stop_event.set()
        receive_thread = self.receive_thread

        if self.keepalive_thread is not None and self.keepalive_thread is not threading.current_thread():
            self.keepalive_thread.join(timeout=6)
        self.keepalive_thread = None

        if self.rtsp_sock is not None and self.session:
            try:
                self._request(
                    "TEARDOWN",
                    self.rtsp_uri or "*",
                    {"Session": self.session},
                )
            except Exception:
                pass

        for sock in (self.rtp_sock, self.rtsp_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

        if receive_thread is not None and receive_thread is not threading.current_thread():
            receive_thread.join(timeout=2)

        self.rtp_sock = None
        self.rtsp_sock = None
        self.session = None
        self.rtsp_uri = None
        self.receive_thread = None
