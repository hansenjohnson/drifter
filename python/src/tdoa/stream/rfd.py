"""900 MHz link over a pair of RFD900x modems (SiK firmware): a UDP <-> serial bridge and modem settings.

    python3 -m tdoa.stream.rfd bridge --device /dev/rfd900 --listen 127.0.0.1:5610       # buoy (rfd.service)
    python3 -m tdoa.stream.rfd bridge --device /dev/rfd900 --forward 127.0.0.1:5610      # laptop (the GUI runs it itself)
    python3 -m tdoa.stream.rfd show [--remote]                                           # ATI, ATI5, ATI7
    python3 -m tdoa.stream.rfd set --preset drifter [--local]                            # recommended registers

The modems are a transparent serial pipe, so the bridge frames each UDP datagram (stream_tx's audio
and status packets, at most 1400 bytes) itself. With --framing mavlink (the default) each datagram is
split into fragments of up to FRAG_DATA bytes, each in a MAVLink 2 V2_EXTENSION message (checked by
its CRC). The modems then keep whole frames together on air, and, because they see MAVLink from their
host (the bridge sends a HEARTBEAT every second), each one reports its link once a second as a
RADIO_STATUS message: signal strength and noise at both ends, receive errors, error-corrected packets
and how full its transmit buffer is. That needs the modems' MAVLINK register at 2 (S6=2; `set --preset
drifter` does it). --framing raw is the fallback if a firmware won't report: the same fragments, COBS
framed with a CRC, and no RADIO_STATUS.

Audio is full of 0xFD and 0xFE bytes (small negative samples), the values that start MAVLink frames.
Sent as they are, they cut what the modems carry by up to a third (in SiK's MAVLink mode, measured
2026-11-09, hence the XOR): each fragment is XORed with a mask chosen so that it has none of them, and the mask goes first.

A link slower than the stream backs up: datagrams wait in the bridge's queue (bounded by --max-age),
then in the modem's buffer. A modem with a full buffer discards bytes, which ruins whole fragments, and
RTS/CTS (S13=1) doesn't prevent that through every USB adapter (a CH9102 on Linux's cdc_acm didn't). So
the bridge also paces itself from the free space the modem reports in RADIO_STATUS (Pacer; --no-pace
turns it off): when the buffer runs low it sends more slowly, and older datagrams are dropped whole and
counted, rather than letting the latency grow or the modem lose bytes.

Settings (`show`, `set`) use the modem's AT command mode, so the bridge must not be running on the same
port (on a buoy: sudo systemctl stop rfd). RT commands reach the other modem over the radio. Standard
library only (runs on the Pi as is).
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import select
import socket
import struct
import sys
import termios
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import protocol as P

# --- MAVLink 2 framing -------------------------------------------------------------

STX1, STX2 = 0xFE, 0xFD
MSG_HEARTBEAT, MSG_RADIO_STATUS, MSG_V2_EXTENSION = 0, 109, 248
CRC_EXTRA = {MSG_HEARTBEAT: 50, MSG_RADIO_STATUS: 185, MSG_V2_EXTENSION: 8}
MSG_LEN = {MSG_HEARTBEAT: 9, MSG_RADIO_STATUS: 9, MSG_V2_EXTENSION: 254}  # full payload lengths
EXT_TYPE = 0x4452        # V2_EXTENSION message_type marking our fragments ("RD")
SYSID_BUOY, SYSID_BOAT, COMPID = 42, 255, 1
SIK_SYSID = 51           # SiK sends RADIO_STATUS as system '3', component 'D'


def x25_crc(data: bytes, crc: int = 0xFFFF) -> int:
    """MAVLink's checksum (CRC-16/MCRF4XX)."""
    for b in data:
        t = (b ^ crc) & 0xFF
        t = (t ^ (t << 4)) & 0xFF
        crc = ((crc >> 8) ^ (t << 8) ^ (t << 3) ^ (t >> 4)) & 0xFFFF
    return crc


def mav_frame(msgid: int, payload: bytes, seq: int, sysid: int = SYSID_BUOY, compid: int = COMPID) -> bytes:
    """A MAVLink 2 frame (unsigned). Trailing zero bytes of the payload are dropped, as MAVLink 2 does."""
    payload = payload.rstrip(b"\0") or payload[:1]
    head = bytes([len(payload), 0, 0, seq & 0xFF, sysid, compid]) + msgid.to_bytes(3, "little")
    crc = x25_crc(bytes([CRC_EXTRA[msgid]]), x25_crc(head + payload))
    return bytes([STX2]) + head + payload + crc.to_bytes(2, "little")


def heartbeat(seq: int, sysid: int) -> bytes:
    # custom_mode 0, type 0 (generic), autopilot 8 (none), base_mode 0, system_status 0, mavlink_version 3
    return mav_frame(MSG_HEARTBEAT, struct.pack("<IBBBBB", 0, 0, 8, 0, 0, 3), seq, sysid)


def radio_status_payload(rssi: int, remrssi: int, txbuf: int, noise: int, remnoise: int, rxerrors: int,
                         fixed: int) -> bytes:
    return struct.pack("<HHBBBBB", rxerrors, fixed, rssi, remrssi, txbuf, noise, remnoise)


def parse_radio_status(payload: bytes) -> dict:
    p = payload.ljust(MSG_LEN[MSG_RADIO_STATUS], b"\0")
    rxerrors, fixed, rssi, remrssi, txbuf, noise, remnoise = struct.unpack_from("<HHBBBBB", p)
    return {"rssi": rssi, "remrssi": remrssi, "txbuf": txbuf, "noise": noise, "remnoise": remnoise,
            "rxerrors": rxerrors, "fixed": fixed}


def ext_payload(frag: bytes) -> bytes:
    # V2_EXTENSION, in wire order: message_type, target_network, target_system, target_component, payload
    return struct.pack("<HBBB", EXT_TYPE, 0, 0, 0) + frag


class MavParser:
    """Finds MAVLink 2 frames in a byte stream, checking each one's CRC; resynchronises after garbage."""

    def __init__(self):
        self.buf = bytearray()
        self.crc_errors = 0
        self.skipped = 0        # bytes that were not part of a frame
        self.unknown = 0        # frames of messages we don't check (unknown CRC_EXTRA)
        self.spliced = 0        # frames recovered from a RADIO_STATUS the modem wrote inside them

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        """[(msgid, sysid, payload)] of the complete frames now available (MAVLink 2, and MAVLink 1,
        which some firmware uses for RADIO_STATUS)."""
        self.buf += data
        out = []
        while True:
            i = next((j for j, b in enumerate(self.buf) if b in (STX1, STX2)), -1)
            if i < 0:
                self.skipped += len(self.buf)
                self.buf.clear()
                return out
            if i:
                self.skipped += i
                del self.buf[:i]
            v2 = self.buf[0] == STX2
            hlen = 10 if v2 else 6
            if len(self.buf) < hlen:
                return out
            n = self.buf[1]
            total = hlen + n + 2 + (13 if v2 and self.buf[2] & 1 else 0)
            if len(self.buf) < total:
                return out
            msgid = int.from_bytes(self.buf[7:10], "little") if v2 else self.buf[5]
            extra = CRC_EXTRA.get(msgid)
            if extra is None or not self._crc_ok(self.buf, hlen, n, extra):
                # SiK writes its RADIO_STATUS straight into the bytes going to the host, usually in the
                # middle of a frame of ours, sometimes in its header (then the length or message id read
                # above are the status's): take it out and check again
                found = self._unsplice()
                if found is None:
                    return out              # the rest of it hasn't arrived yet
                if found:
                    out += found
                    continue
                # can't be checked (unknown message: a real frame's bytes are then skipped one by one,
                # nothing in them passes a CRC by accident in practice), or corrupt
                if extra is None:
                    self.unknown += 1
                else:
                    self.crc_errors += 1
                self.skipped += 1
                del self.buf[:1]
                continue
            out.append((msgid, self.buf[5 if v2 else 3], bytes(self.buf[hlen:hlen + n])))
            del self.buf[:total]

    @staticmethod
    def _crc_ok(b, hlen: int, n: int, extra: int) -> bool:
        crc = int.from_bytes(b[hlen + n:hlen + n + 2], "little")
        return x25_crc(bytes([extra]), x25_crc(bytes(b[1:hlen + n]))) == crc

    def _status_at(self, j: int) -> tuple[int, int] | None:
        """(frame length, payload offset) of a valid RADIO_STATUS at buf[j], (0, 0) if there is none
        there, None if there are too few bytes yet to tell."""
        b = self.buf
        if b[j] not in (STX1, STX2):
            return 0, 0
        v2 = b[j] == STX2
        hlen = 10 if v2 else 6
        if len(b) < j + hlen:
            return None
        n = b[j + 1]
        msgid = int.from_bytes(b[j + 7:j + 10], "little") if v2 else b[j + 5]
        if msgid != MSG_RADIO_STATUS or n > MSG_LEN[MSG_RADIO_STATUS]:
            return 0, 0
        if len(b) < j + hlen + n + 2:
            return None
        ok = self._crc_ok(b[j:j + hlen + n + 2], hlen, n, CRC_EXTRA[MSG_RADIO_STATUS])
        return (hlen + n + 2, hlen) if ok else (0, 0)

    MAX_FRAME = 10 + 255 + 2   # the longest MAVLink 2 frame we take (unsigned)

    def _unsplice(self) -> list[tuple[int, int, bytes]] | None:
        """The frames at the start of buf if a RADIO_STATUS is spliced into the first one, anywhere
        from its second byte on, header included ([] if not, None if more bytes are needed to tell).
        The frame's header is read again once the status is taken out. Removes them from buf."""
        b = self.buf
        v2 = b[0] == STX2
        hlen = 10 if v2 else 6
        # a status spliced in from the third byte on leaves the length byte alone, so the frame's own
        # length bounds the search (one at the second byte replaces it: whole[1] below is then the real one)
        end = hlen + b[1] + 2 + (13 if v2 and b[2] & 1 else 0) if len(b) > 2 else self.MAX_FRAME
        for j in range(1, max(end, 2)):
            if j >= len(b):
                return None
            found = self._status_at(j)
            if found is None:
                return None
            size, off = found
            if not size:
                continue
            whole = b[:j] + b[j + size:j + size + self.MAX_FRAME]
            if len(whole) < hlen:
                return None
            n = whole[1]
            total = hlen + n + 2 + (13 if v2 and whole[2] & 1 else 0)
            if j >= total:
                return []                   # the status comes after this frame: it isn't spliced in
            if len(whole) < total:
                return None
            msgid = int.from_bytes(whole[7:10], "little") if v2 else whole[5]
            extra = CRC_EXTRA.get(msgid)
            if extra is None or not self._crc_ok(whole, hlen, n, extra):
                continue
            status = (MSG_RADIO_STATUS, b[j + (5 if b[j] == STX2 else 3)], bytes(b[j + off:j + size - 2]))
            frame = (msgid, whole[5 if v2 else 3], bytes(whole[hlen:hlen + n]))
            del b[:total + size]
            self.spliced += 1
            return [status, frame]
        return []


# --- raw framing (fallback): COBS with a CRC, 0x00 between frames ---------------------

def cobs_encode(data: bytes) -> bytes:
    out, block = bytearray(), bytearray()
    for b in data:
        if b == 0:
            out += bytes([len(block) + 1]) + block
            block.clear()
        else:
            block.append(b)
            if len(block) == 254:
                out += b"\xff" + block
                block.clear()
    out += bytes([len(block) + 1]) + block
    return bytes(out)


def cobs_decode(data: bytes) -> bytes | None:
    out, i = bytearray(), 0
    while i < len(data):
        code = data[i]
        if code == 0 or i + code > len(data):
            return None
        out += data[i + 1:i + code]
        i += code
        if code < 0xFF and i < len(data):
            out.append(0)
    return bytes(out)


def raw_frame(frag: bytes) -> bytes:
    return cobs_encode(frag + x25_crc(frag).to_bytes(2, "little")) + b"\0"


class RawParser:
    def __init__(self):
        self.buf = bytearray()
        self.crc_errors = 0
        self.skipped = 0
        self.unknown = 0

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        """Same shape as MavParser.feed: [(MSG_V2_EXTENSION, 0, ext payload)]."""
        self.buf += data
        out = []
        while (i := self.buf.find(0)) >= 0:
            chunk = bytes(self.buf[:i])
            del self.buf[:i + 1]
            if not chunk:
                continue
            d = cobs_decode(chunk)
            if d is None or len(d) < 3 or x25_crc(d[:-2]) != int.from_bytes(d[-2:], "little"):
                self.crc_errors += 1
                self.skipped += len(chunk)
                continue
            out.append((MSG_V2_EXTENSION, 0, ext_payload(d[:-2])))
        if len(self.buf) > 4096:  # no delimiter for far too long: not our framing
            self.skipped += len(self.buf)
            self.buf.clear()
        return out


# --- fragments -------------------------------------------------------------------------

FRAG_HEADER = struct.Struct("<HBBB")  # datagram id, fragment index, fragment count, data length
FRAG_DATA = 240


def split(datagram: bytes, dgram_id: int, size: int = FRAG_DATA) -> list[bytes]:
    parts = [datagram[i:i + size] for i in range(0, len(datagram), size)] or [b""]
    if len(parts) > 255:
        raise ValueError(f"datagram of {len(datagram)} bytes is too big to fragment")
    return [FRAG_HEADER.pack(dgram_id & 0xFFFF, k, len(parts), len(p)) + p for k, p in enumerate(parts)]


_XOR = [bytes(b ^ m for b in range(256)) for m in range(256)]


def best_mask(data: bytes) -> int:
    """The XOR mask leaving data with the fewest 0xFD/0xFE bytes (none, in any realistic fragment).
    Never 0xFD or 0xFE itself, as the mask is sent in the clear."""
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    best, best_cost = 0, len(data) + 1
    for m in range(256):
        if m in (STX1, STX2):
            continue
        cost = counts[m ^ STX1] + counts[m ^ STX2]
        if cost < best_cost:
            best, best_cost = m, cost
            if not cost:
                break
    return best


def mask_fragment(frag: bytes) -> bytes:
    """What goes on air for a fragment: its mask, then the fragment XORed with it."""
    m = best_mask(frag)
    return bytes([m]) + frag.translate(_XOR[m])


def unmask_fragment(body: bytes) -> bytes:
    """Undo mask_fragment. body may have lost trailing zero bytes (MAVLink 2 drops them)."""
    if not body:
        return b""
    m, rest = body[0], body[1:]
    head = rest[:FRAG_HEADER.size].ljust(FRAG_HEADER.size, b"\0").translate(_XOR[m])
    return rest.ljust(FRAG_HEADER.size + head[-1], b"\0").translate(_XOR[m])


class Reassembler:
    """Rebuilds datagrams from fragments. A datagram with a fragment missing is dropped (incomplete);
    ids that never show up at all are counted as missing."""

    def __init__(self, timeout: float = 3.0):
        self.timeout = timeout
        self.parts: dict[int, tuple[float, int, dict[int, bytes]]] = {}
        self.last_id: int | None = None
        self.incomplete = 0
        self.missing = 0

    def add(self, frag: bytes, now: float) -> bytes | None:
        if len(frag) < FRAG_HEADER.size:
            return None
        did, k, count, n = FRAG_HEADER.unpack_from(frag)
        # MAVLink 2 drops a message's trailing zero bytes (silence ends in them): put them back
        data = frag[FRAG_HEADER.size:FRAG_HEADER.size + n].ljust(n, b"\0")
        if k >= count:
            return None
        self._expire(now)
        if self.last_id is not None:
            gap = (did - self.last_id) & 0xFFFF
            if 1 < gap < 0x8000:
                # ids skipped entirely (still waiting ones were counted when they expired)
                self.missing += sum(1 for j in range(1, gap) if (self.last_id + j) & 0xFFFF not in self.parts)
            if gap < 0x8000:
                self.last_id = did
        else:
            self.last_id = did
        if count == 1:
            return data
        t0, c, got = self.parts.setdefault(did, (now, count, {}))
        got[k] = data
        if len(got) == c:
            del self.parts[did]
            return b"".join(got[j] for j in range(c))
        return None

    def _expire(self, now: float) -> None:
        for did in [d for d, (t0, _, _) in self.parts.items() if now - t0 > self.timeout]:
            del self.parts[did]
            self.incomplete += 1


# --- serial port --------------------------------------------------------------------------

BAUDS = {9600: termios.B9600, 19200: termios.B19200, 38400: termios.B38400, 57600: termios.B57600,
         115200: termios.B115200, 230400: termios.B230400, 460800: termios.B460800}
if hasattr(termios, "B1500000"):
    BAUDS[1500000] = termios.B1500000


def open_serial(path: str, baud: int, rtscts: bool = True) -> int:
    """Open a serial port raw (8N1, no echo), non-blocking, with RTS/CTS flow control if asked."""
    if baud not in BAUDS:
        raise ValueError(f"baud must be one of {sorted(BAUDS)}")
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        a = termios.tcgetattr(fd)
        a[0] = 0                                               # iflag: no input processing
        a[1] = 0                                               # oflag: no output processing
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL | (termios.CRTSCTS if rtscts else 0)
        a[3] = 0                                               # lflag: raw, no echo
        a[4] = a[5] = BAUDS[baud]
        a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        termios.tcflush(fd, termios.TCIOFLUSH)
    except (termios.error, OSError):
        os.close(fd)
        raise
    return fd


def write_all(fd: int, data: bytes, stop: threading.Event | None = None, timeout: float = 5.0) -> bool:
    """Write everything, waiting while the port (or the modem, through CTS) can't take more."""
    end = time.monotonic() + timeout
    view = memoryview(data)
    while view:
        if stop is not None and stop.is_set():
            return False
        try:
            n = os.write(fd, view)
            view = view[n:]
            continue
        except BlockingIOError:
            pass
        except OSError as e:
            if e.errno != errno.EAGAIN:
                raise
        if time.monotonic() > end:
            return False
        select.select([], [fd], [], 0.1)
    return True


# --- pacing --------------------------------------------------------------------------------

class Pacer:
    """Keeps the bridge's output below what the radio link carries, using the free space (%) of the
    modem's transmit buffer that each RADIO_STATUS reports. Unlimited until the buffer runs low; then a
    rate that drops quickly while it stays low and creeps back up once it has recovered, and unlimited
    again when the limit no longer matters. Not thread-safe: the caller locks."""
    LOW, HIGH = 40, 70        # % free
    DOWN, UP = 0.8, 1.05
    FLOOR = 1500.0            # bytes/s: never strangled below this, however bad the reports
    MAX_GAP = 5.0             # s between reports; longer and the rate estimate means nothing

    def __init__(self):
        self.rate: float | None = None       # bytes/s, None: no limit
        self.sent = 0
        self.last: float | None = None
        self._next = 0.0

    def wrote(self, n: int) -> None:
        self.sent += n

    def report(self, txbuf: int, now: float) -> None:
        """A RADIO_STATUS arrived at time `now` (s)."""
        sent, self.sent = self.sent, 0
        dt = None if self.last is None else now - self.last
        self.last = now
        if dt is None or not 0 < dt <= self.MAX_GAP:
            return
        out = sent / dt
        if txbuf < self.LOW:
            self.rate = max(self.FLOOR, min(self.rate or out, out or self.FLOOR) * self.DOWN)
        elif txbuf > self.HIGH and self.rate is not None:
            self.rate *= self.UP
            if self.rate > 1.5 * out:
                self.rate = None

    def delay(self, n: int, now: float) -> float:
        """How long (s) to wait before writing n bytes; books the time for them."""
        if self.rate is None:
            self._next = now
            return 0.0
        start = max(now, self._next)
        self._next = start + n / self.rate
        return start - now


# --- the bridge ----------------------------------------------------------------------------

@dataclass
class RfdSecond:
    """One second of the link, as seen from this end."""
    t: float = 0.0
    bytes_in: int = 0             # serial bytes received from the modem
    frames: int = 0               # good frames among them
    crc_err: int = 0              # frames that failed their check
    skipped: int = 0              # bytes that weren't part of a frame
    datagrams: int = 0            # datagrams rebuilt and forwarded
    incomplete: int = 0           # datagrams dropped for a missing fragment
    missing: int = 0              # datagram ids never seen
    tx_datagrams: int = 0         # datagrams sent to the modem
    tx_bytes: int = 0
    drops: int = 0                # datagrams dropped from the queue (too old: the link can't keep up)
    queue: int = 0                # datagrams waiting
    pace: float | None = None     # the pacer's limit, bytes/s (None: not limiting)
    radio: dict | None = None     # RADIO_STATUS from this end's modem, if one came this second
    radio_age: float | None = None  # seconds since the last RADIO_STATUS (None: never)


def rssi_dbm(v: int | None, in_dbm: bool = True) -> float | None:
    """A RADIO_STATUS signal or noise value in dBm. With S27 RSSI_IN_DBM=1 the modem sends -dBm;
    otherwise SiK's raw count (dBm ~ count / 1.9 - 127)."""
    if v is None:
        return None
    return -float(v) if in_dbm else round(v / 1.9 - 127, 1)


class Bridge:
    """UDP <-> RFD900x modem. Datagrams arriving on `listen` go out over the radio; datagrams from the
    radio are sent to `forward`. Runs three threads (serial reader, serial writer, UDP reader).

    Mirrors WfbReceiver for the field test GUI: start(), stop(), running, since(t), lines."""

    def __init__(self, device: str, baud: int = 230400, listen: tuple[str, int] | None = None,
                 forward: tuple[str, int] | None = None, framing: str = "mavlink", rtscts: bool = True,
                 max_age: float = 1.0, sysid: int | None = None, rssi_in_dbm: bool = True,
                 status_file: str | None = None, history: int = 3600, pace: bool = True,
                 discard_s: float = 1.0):
        if framing not in ("mavlink", "raw"):
            raise ValueError("framing must be mavlink or raw")
        self.device, self.baud, self.listen, self.forward = device, baud, listen, forward
        self.framing, self.rtscts, self.max_age = framing, rtscts, max_age
        # While the port is closed the modem holds what it hears (RTS/CTS) and hands it over on open:
        # ~12 stale datagrams (~2 s of the 900 MHz stream, however long the port was closed) within
        # ~0.4 s, then a jump to live ones that the receiver would count as a long loss. Drop it all.
        self.discard_s = discard_s
        self._opened = 0.0
        self.sysid = sysid if sysid is not None else (SYSID_BUOY if listen else SYSID_BOAT)
        self.rssi_in_dbm = rssi_in_dbm
        self.status_file = status_file
        self.seconds: deque[RfdSecond] = deque(maxlen=history)
        self.lines: deque[str] = deque(maxlen=50)
        self.radio: dict | None = None          # latest RADIO_STATUS
        self.radio_at: float | None = None
        self.fd: int | None = None
        self.sock: socket.socket | None = None
        self.out: socket.socket | None = None
        self.q: deque[tuple[float, bytes]] = deque()
        self.q_max = 2000
        self._qcv = threading.Condition()
        self._stop = threading.Event()
        self._pause = threading.Event()         # set while an AT command session owns the port
        self._idle = threading.Event()          # the writer is between frames
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._c = RfdSecond()
        self._sec_start = time.time()
        self._id = 0
        self._seq = 0
        self.parser = MavParser() if framing == "mavlink" else RawParser()
        self.reasm = Reassembler()
        self.pacer = Pacer() if pace and framing == "mavlink" else None

    # --- lifecycle
    @property
    def running(self) -> bool:
        return self.fd is not None and not self._stop.is_set()

    def start(self) -> None:
        if not os.path.exists(self.device):
            raise RuntimeError(f"no modem at {self.device} (is the RFD900x plugged in? src/install-rfd.sh "
                               f"names it /dev/rfd900)")
        try:
            self.fd = open_serial(self.device, self.baud, self.rtscts)
        except OSError as e:
            raise RuntimeError(f"can't open {self.device}: {e.strerror or e}"
                               + (" (add yourself to the dialout group)" if e.errno == errno.EACCES else "")) from e
        self._opened = time.monotonic()
        self._stop.clear()
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if self.listen:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(self.listen)
            self.sock.settimeout(0.2)
        self._sec_start = time.time()
        self._threads = [threading.Thread(target=f, daemon=True, name=f"rfd-{n}")
                         for n, f in (("read", self._read), ("write", self._write))]
        if self.sock:
            self._threads.append(threading.Thread(target=self._udp, daemon=True, name="rfd-udp"))
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop.set()
        with self._qcv:
            self._qcv.notify_all()
        for t in self._threads:
            t.join(2)
        self._threads = []
        for s in (self.sock, self.out):
            if s:
                s.close()
        self.sock = self.out = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def since(self, t: float) -> list[RfdSecond]:
        with self._lock:
            return [s for s in self.seconds if s.t > t]

    # --- sending
    def send(self, datagram: bytes, now: float | None = None) -> None:
        """Queue a datagram for the radio (what the UDP thread does with each one it receives)."""
        with self._qcv:
            if len(self.q) >= self.q_max:
                self.q.popleft()
                with self._lock:
                    self._c.drops += 1
            self.q.append((time.monotonic() if now is None else now, datagram))
            self._qcv.notify()

    def _frames(self, datagram: bytes) -> list[bytes]:
        frags = [mask_fragment(f) for f in split(datagram, self._id)]
        self._id = (self._id + 1) & 0xFFFF
        if self.framing == "raw":
            return [raw_frame(f) for f in frags]
        out = []
        for f in frags:
            out.append(mav_frame(MSG_V2_EXTENSION, ext_payload(f), self._take_seq(), self.sysid))
        return out

    def _take_seq(self) -> int:
        """The next MAVLink sequence number, which never has the value of a frame start either."""
        seq = self._seq
        self._seq = (seq + 1) & 0xFF
        if self._seq in (STX1, STX2):
            self._seq = 0
        return seq

    def _write(self) -> None:
        next_hb = 0.0
        while not self._stop.is_set():
            if self._pause.is_set():
                self._idle.set()
                time.sleep(0.05)
                continue
            if self.framing == "mavlink" and time.monotonic() >= next_hb:
                next_hb = time.monotonic() + 1.0
                self._safe_write(heartbeat(self._take_seq(), self.sysid))
            with self._qcv:
                if not self.q:
                    self._idle.set()
                    self._qcv.wait(0.2)
                    continue
                t, d = self.q.popleft()
            if time.monotonic() - t > self.max_age:
                with self._lock:
                    self._c.drops += 1
                continue
            self._idle.clear()
            frames = b"".join(self._frames(d))
            if self.pacer is not None:
                with self._lock:
                    wait = self.pacer.delay(len(frames), time.monotonic())
                if wait > 0 and self._stop.wait(wait):
                    return
            if self._safe_write(frames):
                with self._lock:
                    self._c.tx_datagrams += 1
                    self._c.tx_bytes += len(d)
                    if self.pacer is not None:
                        self.pacer.wrote(len(frames))

    def _safe_write(self, data: bytes) -> bool:
        try:
            if write_all(self.fd, data, self._stop):
                return True
            self._note("serial write timed out (modem not taking data: flow control? unplugged?)")
        except OSError as e:
            self._note(f"serial write failed: {e}")
            time.sleep(1)
        return False

    def _udp(self) -> None:
        while not self._stop.is_set():
            try:
                d = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(d) <= P.MAX_DATAGRAM + 100:
                self.send(d)

    # --- receiving
    def feed(self, data: bytes, now: float | None = None) -> list[bytes]:
        """Process bytes from the modem; returns the datagrams they complete (also forwarded)."""
        now = time.time() if now is None else now
        out = []
        p = self.parser
        before = (p.crc_errors, p.skipped)
        msgs = p.feed(data)
        with self._lock:
            c = self._c
            c.bytes_in += len(data)
            c.crc_err += p.crc_errors - before[0]
            c.skipped += p.skipped - before[1]
            for msgid, sysid, payload in msgs:
                c.frames += 1
                if msgid == MSG_RADIO_STATUS:
                    self.radio, self.radio_at = parse_radio_status(payload), now
                    c.radio = self.radio
                    if self.pacer is not None:
                        self.pacer.report(self.radio["txbuf"], now)
                elif msgid == MSG_V2_EXTENSION:
                    payload = payload.ljust(5 + 1, b"\0")  # (trailing zeros dropped on the wire)
                    if struct.unpack_from("<H", payload)[0] != EXT_TYPE:
                        continue
                    before_r = (self.reasm.incomplete, self.reasm.missing)
                    d = self.reasm.add(unmask_fragment(payload[5:]), now)
                    c.incomplete += self.reasm.incomplete - before_r[0]
                    c.missing += self.reasm.missing - before_r[1]
                    if d is not None:
                        c.datagrams += 1
                        out.append(d)
        if self.forward and self.out:
            for d in out:
                try:
                    self.out.sendto(d, self.forward)
                except OSError:
                    pass
        return out

    def _read(self) -> None:
        while not self._stop.is_set():
            if self._pause.is_set():
                time.sleep(0.05)
                self._roll(time.time())
                continue
            try:
                r, _, _ = select.select([self.fd], [], [], 0.2)
                if r:
                    data = os.read(self.fd, 4096)
                    if data and time.monotonic() - self._opened < self.discard_s:
                        pass  # the modem's stale buffer (see __init__); the parser resyncs after it
                    elif data:
                        self.feed(data)
                    else:  # USB serial unplugged
                        self._note("modem disconnected")
                        time.sleep(1)
            except (OSError, ValueError) as e:
                if self._stop.is_set():
                    return
                self._note(f"serial read failed: {e}")
                time.sleep(1)
            self._roll(time.time())

    def _roll(self, now: float) -> None:
        """Close the current second."""
        if now - self._sec_start < 1.0:
            return
        with self._lock:
            c = self._c
            c.t = now
            c.queue = len(self.q)
            c.pace = None if self.pacer is None or self.pacer.rate is None else round(self.pacer.rate)
            c.radio_age = None if self.radio_at is None else round(now - self.radio_at, 1)
            self.seconds.append(c)
            self._c = RfdSecond()
            self._sec_start = now
        if self.status_file:
            self._write_status(c)

    def _write_status(self, c: RfdSecond) -> None:
        """The latest numbers for status.py (stream_tx's status packets), replaced atomically."""
        recent = list(self.seconds)[-5:]
        d = {"t": round(c.t, 1), "framing": self.framing, "queue": c.queue,
             "drops": sum(s.drops for s in recent), "sent": sum(s.tx_datagrams for s in recent),
             "secs": len(recent), "pace": c.pace}
        if self.radio is not None and c.radio_age is not None and c.radio_age < 10:
            r = self.radio
            d.update(rssi=rssi_dbm(r["rssi"], self.rssi_in_dbm), remrssi=rssi_dbm(r["remrssi"], self.rssi_in_dbm),
                     noise=rssi_dbm(r["noise"], self.rssi_in_dbm),
                     remnoise=rssi_dbm(r["remnoise"], self.rssi_in_dbm), txbuf=r["txbuf"])
        tmp = self.status_file + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(d, f, separators=(",", ":"))
            os.replace(tmp, self.status_file)
        except OSError:
            pass

    def _note(self, msg: str) -> None:
        if not self.lines or self.lines[-1] != msg:
            self.lines.append(msg)
            print(f"rfd: {msg}", file=sys.stderr, flush=True)

    # --- settings, with the bridge paused
    def at(self, commands: list[str], remote_first: list[str] | None = None) -> str:
        """Run AT commands on this end's modem (and RT commands, for the other end, first), pausing
        the data meanwhile. Returns the transcript. Blocks for a few seconds."""
        if self.fd is None:
            raise RuntimeError("bridge not running")
        self._idle.clear()
        self._pause.set()
        try:
            self._idle.wait(3)
            return at_session(self.fd, (remote_first or []) + commands)
        finally:
            self._pause.clear()


# --- AT command mode ------------------------------------------------------------------------

# S registers by name (SiK 3.x on the RFD900x; `ATI5` lists them on the modem)
REGS = {"serial_speed": 1, "air_speed": 2, "netid": 3, "txpower": 4, "mavlink": 6, "opresend": 7,
        "min_freq": 8, "max_freq": 9, "num_channels": 10, "duty_cycle": 11, "lbt_rssi": 12, "rtscts": 13,
        "max_window": 14, "encryption_level": 15, "ant_mode": 20, "air_framelen": 26, "rssi_in_dbm": 27}
# what this project expects: 230400 baud serial (S1), air rate 64 kbit/s (S2: SiK 3.57 on the RFD900UX2
# accepts 12, 64, 125 and 224; 64 carries ~5 kB/s, enough for the ADPCM stream, and reaches further), MAVLink mode so the modems report RADIO_STATUS (S6: 3.57 reports at 1 or
# 2), RTS/CTS (S13), and RSSI in dBm (S27)
PRESET = {"serial_speed": 230, "air_speed": 64, "mavlink": 2, "rtscts": 1, "rssi_in_dbm": 1, "opresend": 0}
SPEED_BAUD = {9: 9600, 19: 19200, 38: 38400, 57: 57600, 115: 115200, 230: 230400, 460: 460800}


AT_RESULT = re.compile(rb"(?:^|\n)(?:OK|ERROR\d*)\r?\n")   # a whole result line (RT errors: ERROR3)
AT_ERROR = re.compile(r"ERROR\d*$")
AT_WRITE = re.compile(r"(AT|RT)(S\d+=|&W)")


def _read_until(fd: int, done, timeout: float, idle: float) -> bytes:
    """Read until done(buf) is true, nothing has come for `idle` s, or `timeout` s in all."""
    buf = bytearray()
    end = time.monotonic() + timeout
    last = time.monotonic()
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try:
                d = os.read(fd, 4096)
            except BlockingIOError:
                d = b""
            if d:
                buf += d
                last = time.monotonic()
                if done(buf):
                    break
                continue
        if buf and time.monotonic() - last > idle:
            break
    return bytes(buf)


def enter_command_mode(fd: int) -> bool:
    """'+++' after a second of silence, one character at a time (the modem misses them sent together)."""
    for _ in range(2):
        time.sleep(1.1)
        termios.tcflush(fd, termios.TCIFLUSH)
        for ch in b"+++":
            write_all(fd, bytes([ch]), timeout=2)
            time.sleep(0.06)
        got = _read_until(fd, lambda b: b"OK" in b, 2.5, 2.5)
        if b"OK" in got:
            return True
        # already in command mode? it answers AT
        write_all(fd, b"AT\r", timeout=2)
        if b"OK" in _read_until(fd, lambda b: b"OK" in b, 1.0, 0.5):
            return True
    return False


def at_command(fd: int, cmd: str) -> str:
    """Send one command; returns the modem's reply (echo removed). RT commands wait longer (over the air)."""
    write_all(fd, cmd.encode() + b"\r", timeout=2)
    remote = cmd.upper().startswith("RT")
    lists = cmd.upper()[2:].startswith("I")
    if cmd.upper()[2:] in ("Z", "O"):
        time.sleep(0.3)
        return ""
    raw = _read_until(fd, lambda b: not lists and AT_RESULT.search(b) is not None,
                      timeout=6.0 if remote else 3.0, idle=1.5 if remote else 0.4)
    text = raw.decode("ascii", "replace").replace("\r", "")
    lines = [ln for ln in text.split("\n") if ln.strip() and ln.strip() != cmd]
    return "\n".join(lines)


def at_steps(fd: int, commands: list[str]) -> tuple[str, bool]:
    """Enter command mode, run the commands, leave it (ATO, unless ATZ rebooted the modem). Returns
    (transcript, ok). A refused write, or one the other modem didn't answer, ends the session there, so
    nothing after it is saved (and the laptop's modem isn't changed when the buoy's wasn't). A read the
    other modem doesn't answer is noted and the session goes on."""
    if not enter_command_mode(fd):
        raise RuntimeError("the modem did not answer +++ (wrong baud rate? another program on the port?)")
    out, ok, rebooted = [], True, False
    for cmd in commands:
        c = cmd.upper()
        reply = at_command(fd, cmd)
        out.append(f"{cmd}: {reply}" if reply else cmd)
        if c == "ATZ":
            rebooted = True
        if c[2:] in ("Z", "O"):  # no reply to these
            continue
        refused = AT_ERROR.match(reply.strip()) is not None
        unanswered = c.startswith("RT") and (refused or not reply)
        if unanswered:
            out.append("(no answer from the other modem: is it powered and linked?)")
        elif refused:
            out.append(f"(refused: the modem does not accept {cmd})")
        if (unanswered or refused) and AT_WRITE.match(c):
            ok = False
            break
    if not rebooted:
        at_command(fd, "ATO")
    return "\n".join(out), ok


def at_session(fd: int, commands: list[str]) -> str:
    """at_steps' transcript alone (failures are noted in it)."""
    return at_steps(fd, commands)[0]


def parse_ati5(text: str) -> dict[str, tuple[int, int]]:
    """{'AIR_SPEED': (2, 224), ...} from ATI5's 'S2:AIR_SPEED=224' lines."""
    out = {}
    for m in re.finditer(r"S(\d+)\s*:\s*([A-Z0-9_/.]+)\s*=\s*(-?\d+)", text):
        out[m.group(2)] = (int(m.group(1)), int(m.group(3)))
    return out


def set_commands(settings: dict[int, int], remote: bool, local: bool) -> tuple[list[str], list[str]]:
    """(RT commands for the other modem, AT commands for this one) to write S registers, save and reboot.
    The other modem goes first: some settings unlink the pair until both have them."""
    regs = [f"S{r}={v}" for r, v in sorted(settings.items())]
    rt = [f"RT{s}" for s in regs] + ["RT&W", "RTZ"] if remote else []
    at = [f"AT{s}" for s in regs] + ["AT&W", "ATZ"] if local else []
    return rt, at


# --- command line -------------------------------------------------------------------------

def _cmd_bridge(a) -> int:
    b = Bridge(a.device, a.baud, P.parse_addr(a.listen) if a.listen else None,
               P.parse_addr(a.forward) if a.forward else None, a.framing, not a.no_rtscts, a.max_age,
               status_file=a.status_file, rssi_in_dbm=not a.rssi_counts, pace=not a.no_pace)
    try:
        b.start()
    except RuntimeError as e:
        print(f"rfd bridge: {e}", file=sys.stderr)
        return 1
    print(f"rfd bridge: {a.device} at {a.baud} baud, {a.framing} framing"
          + (f", from UDP {a.listen}" if a.listen else "") + (f", to UDP {a.forward}" if a.forward else ""), flush=True)
    last = time.time()
    try:
        while True:
            time.sleep(1)
            if time.time() - last >= a.report:
                secs = b.since(last)
                last = time.time()
                if not secs:
                    continue
                tot = lambda k: sum(getattr(s, k) for s in secs)
                r = b.radio
                rs = (f"rssi {rssi_dbm(r['rssi'], b.rssi_in_dbm)}/{rssi_dbm(r['remrssi'], b.rssi_in_dbm)} dBm, "
                      f"noise {rssi_dbm(r['noise'], b.rssi_in_dbm)}/{rssi_dbm(r['remnoise'], b.rssi_in_dbm)}, "
                      f"txbuf {r['txbuf']}%" if r else "no RADIO_STATUS yet")
                pace = secs[-1].pace
                rs += f", pace {pace} B/s" if pace is not None else ""
                print(f"rfd: sent {tot('tx_datagrams')} ({tot('drops')} dropped, queue {secs[-1].queue}); "
                      f"received {tot('datagrams')} ({tot('incomplete')} incomplete, {tot('missing')} missing, "
                      f"{tot('crc_err')} CRC errors); {rs}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        b.stop()
    return 0


def _open_for_commands(a) -> int:
    try:
        return open_serial(a.device, a.baud, not a.no_rtscts)
    except OSError as e:
        raise SystemExit(f"can't open {a.device}: {e.strerror or e} (is the bridge running on it? "
                         f"on a buoy: sudo systemctl stop rfd)")


def _cmd_show(a) -> int:
    fd = _open_for_commands(a)
    try:
        cmds = ["ATI", "ATI5", "ATI7"] + (["RTI", "RTI5", "RTI7"] if a.remote else [])
        print(at_session(fd, cmds))
    except RuntimeError as e:
        print(f"rfd: {e}", file=sys.stderr)
        return 1
    finally:
        os.close(fd)
    return 0


def _cmd_set(a) -> int:
    settings: dict[int, int] = {}
    if a.preset:
        settings.update({REGS[k]: v for k, v in PRESET.items()})
    for name in REGS:
        v = getattr(a, name, None)
        if v is not None:
            settings[REGS[name]] = v
    for kv in a.reg or []:
        r, _, v = kv.partition("=")
        settings[int(r.lstrip("Ss"))] = int(v)
    if not settings:
        print("nothing to set (see --help)", file=sys.stderr)
        return 1
    rt, at = set_commands(settings, remote=not a.local, local=True)
    fd = _open_for_commands(a)
    try:
        text, ok = at_steps(fd, rt + at)
        print(text)
    except RuntimeError as e:
        print(f"rfd: {e}", file=sys.stderr)
        return 1
    finally:
        os.close(fd)
    if not ok:
        print("rfd: settings not saved", file=sys.stderr)
        return 1
    new_baud = SPEED_BAUD.get(settings.get(REGS["serial_speed"], -1))
    if new_baud and new_baud != a.baud:
        print(f"serial speed is now {new_baud} baud (the bridge's --baud must match)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-rfd", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--device", default="/dev/rfd900")
        p.add_argument("--baud", type=int, default=230400, help="the modem's serial speed (S1; factory 57600)")
        p.add_argument("--no-rtscts", action="store_true", help="no hardware flow control (S13=0)")

    b = sub.add_parser("bridge", help="carry UDP datagrams over the radio")
    common(b)
    b.add_argument("--listen", help="HOST:PORT to take datagrams from, to send over the radio (the buoy: 127.0.0.1:5610)")
    b.add_argument("--forward", help="HOST:PORT to send datagrams from the radio to (the laptop: 127.0.0.1:5610)")
    b.add_argument("--framing", choices=("mavlink", "raw"), default="mavlink")
    b.add_argument("--max-age", type=float, default=1.0, help="drop datagrams that waited longer than this (s)")
    b.add_argument("--no-pace", action="store_true", help="don't slow down when the modem's buffer runs low")
    b.add_argument("--status-file", help="write the latest link numbers here each second (for status packets)")
    b.add_argument("--rssi-counts", action="store_true", help="the modems report raw RSSI counts (S27=0)")
    b.add_argument("--report", type=float, default=60.0, help="print a summary this often (s)")

    s = sub.add_parser("show", help="the modem's version, settings and signal report (ATI, ATI5, ATI7)")
    common(s)
    s.add_argument("--remote", action="store_true", help="the other modem's too, over the radio")

    t = sub.add_parser("set", help="write S registers, the other modem first (over the radio), then this one")
    common(t)
    t.add_argument("--preset", choices=("drifter",), help=f"this project's settings: {PRESET}")
    t.add_argument("--local", action="store_true", help="this modem only (e.g. setting up one at a time)")
    for name in REGS:
        t.add_argument(f"--{name.replace('_', '-')}", dest=name, type=int, help=f"S{REGS[name]}")
    t.add_argument("--reg", action="append", metavar="N=V", help="any S register")
    a = ap.parse_args(argv)
    return {"bridge": _cmd_bridge, "show": _cmd_show, "set": _cmd_set}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())
