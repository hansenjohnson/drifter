"""stream_rx: receive live audio and status from up to several buoys (runs on the boat laptop).

    uv run tdoa-stream-rx                          # live table of all units on UDP 5600
    uv run tdoa-stream-rx --out DIR --play 2       # also save everything and listen to unit 2

Receiver is the reusable part (no Qt): it reorders each unit's packets in a short jitter buffer and
hands out contiguous Blocks of samples with their GPS time, with zero-filled, invalid-marked gaps
where packets were lost, ready for real-time detection and TDOA. The command line wraps it with a
status table, recording (per-unit wav + packet timing CSV, stats.csv, status.jsonl) and playback.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import queue
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

import numpy as np

from ..common import protocol as P
from ..common.status import describe_storage

# A gap longer than this is treated as a break in the timeline rather than zero-filled.
MAX_GAP_S = 60.0


@dataclass
class Block:
    """Contiguous samples of one unit. Gap blocks have valid=False and zero samples."""
    unit: str
    session: int
    sample_index: int      # index of samples[0] in the session, at the stream rate
    t_first: float         # GPS time of samples[0] (POSIX s); 0 if the sender had no timing
    fs: float
    samples: np.ndarray    # float32, full scale +/-1
    valid: bool
    timing: int
    file_number: int = 0
    frame_in_file: int = 0
    arrival: float = 0.0   # laptop time the packet arrived (gaps: when the gap was declared)
    test: bool = False     # a synthetic test call is mixed in (protocol.FLAG_TEST)


@dataclass
class UnitStats:
    received: int = 0
    lost: int = 0          # from gaps in the sender's packet counter
    late: int = 0          # arrived after their slot was zero-filled
    duplicate: int = 0
    gap_samples: int = 0
    sessions: int = 0
    test: int = 0          # packets carrying a test call
    bytes: int = 0
    latency: list[float] = field(default_factory=list)  # arrival - GPS time of the last sample, recent packets

    def snapshot(self) -> "UnitStats":
        s = UnitStats(**{k: v for k, v in self.__dict__.items() if k != "latency"})
        s.latency = list(self.latency)
        return s


def _seq_after(a: int, b: int) -> bool:
    return a != b and ((a - b) & 0xFFFFFFFF) < 0x80000000


class UnitStream:
    """Reorder buffer for one unit: packets in, contiguous Blocks out."""

    def __init__(self, unit: str, latency_s: float = 0.5):
        self.unit = unit
        self.latency_s = latency_s
        self.session: int | None = None
        self.next_index = 0
        self.pending: dict[int, tuple[P.AudioPacket, float]] = {}
        self.last: P.AudioPacket | None = None
        self.max_seq: int | None = None
        self.seen: set[int] = set()            # recent packet numbers, to spot duplicates
        self.seen_order: deque[int] = deque()
        self.stats = UnitStats()

    def handle(self, p: P.AudioPacket, now: float) -> list[Block]:
        out: list[Block] = []
        st = self.stats
        st.received += 1
        st.bytes += len(p.payload)
        if p.session != self.session:
            out += self.drain(now)
            self.session, self.next_index, self.max_seq, self.last = p.session, p.sample_index, None, None
            self.seen.clear()
            self.seen_order.clear()
            st.sessions += 1
        if p.seq in self.seen:
            st.duplicate += 1
            return out + self.release(now)
        self.seen.add(p.seq)
        self.seen_order.append(p.seq)
        if len(self.seen_order) > 4096:
            self.seen.discard(self.seen_order.popleft())
        if self.max_seq is None or _seq_after(p.seq, self.max_seq):
            if self.max_seq is not None:
                st.lost += ((p.seq - self.max_seq) & 0xFFFFFFFF) - 1
            self.max_seq = p.seq
        else:
            st.lost -= 1  # counted lost when a later packet overtook it; it arrived after all
        if p.flags & P.FLAG_TEST:
            st.test += 1
        if p.timing != P.TIMING_NONE:
            st.latency.append(now - (p.t_first + p.n / p.fs))
            del st.latency[:-200]
        if p.sample_index < self.next_index:
            st.late += 1  # its slot was already zero-filled
        else:
            self.pending[p.sample_index] = (p, now)
        return out + self.release(now)

    def release(self, now: float) -> list[Block]:
        """Emit what is in order, zero-filling gaps whose packets are overdue."""
        out = []
        while self.pending:
            if self.next_index in self.pending:
                p, arrival = self.pending.pop(self.next_index)
                out.append(self._block(p, arrival))
                continue
            first = min(self.pending)
            if now - self.pending[first][1] < self.latency_s:
                break
            out += self._gap(first, now)
        return out

    def drain(self, now: float) -> list[Block]:
        """Emit everything pending, filling gaps (on a session change or at shutdown)."""
        out = []
        while self.pending:
            first = min(self.pending)
            if first != self.next_index:
                out += self._gap(first, now)
            out += self.release(now + self.latency_s)
        return out

    def _block(self, p: P.AudioPacket, arrival: float) -> Block:
        x = np.frombuffer(p.payload, dtype="<i2").astype(np.float32) / 32768.0
        self.last = p
        self.next_index = p.sample_index + x.size
        return Block(self.unit, p.session, p.sample_index, p.t_first, p.fs, x, True, p.timing,
                     p.file_number, p.frame_in_file, arrival, bool(p.flags & P.FLAG_TEST))

    def _gap(self, upto: int, now: float) -> list[Block]:
        n = upto - self.next_index
        ref = self.last or self.pending[upto][0]
        fs = ref.fs
        if n > MAX_GAP_S * fs:  # too long to fill: jump
            self.next_index = upto
            return []
        t = ref.t_first + (self.next_index - ref.sample_index) / fs if ref.timing != P.TIMING_NONE else 0.0
        b = Block(self.unit, self.session, self.next_index, t, fs, np.zeros(n, dtype=np.float32), False,
                  ref.timing, arrival=now)
        self.stats.gap_samples += n
        self.next_index = upto
        return [b]


class Receiver:
    """Receives packets on a UDP port in a background thread.

    on_block(Block) and on_status(unit, status dict, arrival) are called from that thread;
    with neither given, use the `blocks` and `statuses` queues instead.
    """

    def __init__(self, port: int = 5600, bind: str = "0.0.0.0", latency_s: float = 0.5,
                 on_block: Callable[[Block], None] | None = None,
                 on_status: Callable[[str, dict, float], None] | None = None):
        self.addr = (bind, port)
        self.latency_s = latency_s
        self.units: dict[str, UnitStream] = {}
        self.status: dict[str, tuple[dict, float]] = {}   # unit -> (latest status, arrival)
        self.blocks: queue.Queue[Block] = queue.Queue()
        self.statuses: queue.Queue[tuple[str, dict, float]] = queue.Queue()
        self.on_block = on_block or self.blocks.put
        self.on_status = on_status or (lambda u, s, t: self.statuses.put((u, s, t)))
        self.invalid = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
        self.sock.bind(self.addr)
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True, name="stream-rx")

    def start(self) -> "Receiver":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(2)
        now = time.time()
        with self._lock:
            for u in self.units.values():
                for b in u.drain(now):
                    self.on_block(b)
        self.sock.close()

    def stats(self) -> dict[str, UnitStats]:
        with self._lock:
            return {u: s.stats.snapshot() for u, s in self.units.items()}

    def feed(self, d: bytes, now: float) -> None:
        """Process one datagram (the receive thread calls this; tests can too)."""
        p = P.parse(d)
        if p is None:
            self.invalid += 1
            return
        if isinstance(p, P.StatusPacket):
            self.status[p.unit] = (p.status, now)
            self.on_status(p.unit, p.status, now)
            return
        with self._lock:
            u = self.units.get(p.unit) or self.units.setdefault(p.unit, UnitStream(p.unit, self.latency_s))
            blocks = u.handle(p, now)
        for b in blocks:
            self.on_block(b)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                d = self.sock.recv(65536)
                self.feed(d, time.time())
            except socket.timeout:
                pass
            except OSError:
                if self._stop.is_set():
                    return
                raise
            now = time.time()
            with self._lock:
                blocks = [b for u in self.units.values() for b in u.release(now)]
            for b in blocks:
                self.on_block(b)


# --- command line ---------------------------------------------------------------

class UnitRecorder:
    """Writes one unit's received audio (one wav per session) and per-packet timing to DIR/unit<U>/."""

    def __init__(self, root: str, unit: str):
        self.dir = os.path.join(root, f"unit{unit}")
        os.makedirs(self.dir, exist_ok=True)
        self.session = None
        self.wav = None
        self.timing = None
        self.last_flush = 0.0

    def write(self, b: Block) -> None:
        if b.session != self.session:
            self.close()
            self.session = b.session
            start = b.t_first or b.arrival
            stem = os.path.join(self.dir, f"stream-{datetime.fromtimestamp(start, timezone.utc):%Y-%m-%d_%H%M%S}-s{b.session}")
            self.wav = wave.open(stem + ".wav", "wb")
            self.wav.setnchannels(1)
            self.wav.setsampwidth(2)
            self.wav.setframerate(int(round(b.fs)))
            self.timing = open(stem + ".csv", "w", newline="")
            self.timing_w = csv.writer(self.timing)
            self.timing_w.writerow(["sample_index", "n", "valid", "t_first", "fs", "timing", "file_number",
                                    "frame_in_file", "arrival", "test"])
        pcm = np.clip(np.round(b.samples * 32768.0), -32768, 32767).astype("<i2").tobytes()
        self.wav.writeframesraw(pcm)
        self.timing_w.writerow([b.sample_index, b.samples.size, int(b.valid), f"{b.t_first:.6f}", f"{b.fs:.4f}",
                                b.timing, b.file_number, b.frame_in_file, f"{b.arrival:.3f}", int(b.test)])
        if b.arrival - self.last_flush > 1.0:
            self.wav.writeframes(b"")  # keep the header valid if we are killed
            self.timing.flush()
            self.last_flush = b.arrival

    def close(self) -> None:
        if self.wav:
            self.wav.close()
            self.timing.close()
            self.wav = self.timing = None


# PipeWire's own player where there is one: without pipewire-alsa, aplay's default device is the sound
# card itself, which PipeWire already holds ("Device or resource busy")
DEFAULT_PLAY_CMD = ("pw-play --rate {rate} --channels 1 --format s16 -" if shutil.which("pw-play")
                    else "aplay -q -t raw -f S16_LE -c 1 -r {rate}")


class Player:
    """Pipes one unit's samples to an external player (DEFAULT_PLAY_CMD: pw-play, else aplay).

    Never blocks the caller: the player plays in real time, so audio that arrives in a burst after a
    dropout (while it was playing silence) would otherwise pile up in the pipe until every write waits
    for it, freezing whatever is calling. The pipe holds ~1 s; what doesn't fit is dropped (counted in
    `dropped`), so playback can't fall behind. Don't write zero-filled gaps: the player has already
    played silence for them."""

    PIPE_BYTES = 16384  # ~0.9 s at 8820 Hz, 16-bit

    def __init__(self, cmd: str, rate: int):
        self.proc = subprocess.Popen(shlex.split(cmd.format(rate=rate)), stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.fd = self.proc.stdin.fileno()
        try:
            fcntl.fcntl(self.fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), self.PIPE_BYTES)
        except OSError:
            pass
        os.set_blocking(self.fd, False)
        self.dropped = 0  # samples that didn't fit

    def write(self, x: np.ndarray) -> bool:
        """False once the player has exited."""
        data = np.clip(np.round(x * 32768.0), -32768, 32767).astype("<i2").tobytes()
        i = 0
        try:
            # pipe writes of up to 4096 bytes go in whole or not at all, so samples stay aligned
            for i in range(0, len(data), 4096):
                os.write(self.fd, data[i:i + 4096])
        except BlockingIOError:
            self.dropped += (len(data) - i) // 2
        except OSError:  # BrokenPipeError: the player exited
            return False
        return True

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        self.proc.terminate()


TIMING_NAMES = {P.TIMING_NONE: "none", P.TIMING_SYSTEM: "sys", P.TIMING_GPS: "gps"}


def _fmt_status(st: dict | None, age: float | None) -> list[str]:
    if not st:
        return ["-"] * 7
    gps, ch, pi, rec = st.get("gps") or {}, st.get("chrony") or {}, st.get("pi") or {}, st.get("rec") or {}
    fix = f"{gps.get('mode', 0)}D" + (f" {gps['sats'][0]}sat" if gps.get("sats") else "") if gps else "-"
    sync = (("PPS ok" if ch.get("locked") else f"{ch.get('ref', '?')} {ch.get('leap', '')}".strip()) if ch else "-")
    power = f"{pi['volts']:.2f}V {pi.get('throttled', '')}" if "volts" in pi else pi.get("throttled", "-")
    recs = f"#{rec['file']:03d} x{rec.get('xruns', 0)}" if rec else "no audio"
    store, ok = describe_storage(st)
    return [fix, sync, power, f"{pi['temp']:.0f}C" if "temp" in pi else "-",
            store if ok else f"!! {store}", recs, f"{age:.0f}s" if age is not None else "-"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-stream-rx", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=5600)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--latency", type=float, default=6.0,
                    help="how long (s) to wait for a missing packet before it is a gap; covers wfb-ng's FEC "
                         "repairs of up to ~4 s blocks (audio after a gap waits for it)")
    ap.add_argument("--out", metavar="DIR", help="save audio, timing, stats.csv and status.jsonl here")
    ap.add_argument("--play", metavar="UNIT", help="listen to this unit")
    ap.add_argument("--play-cmd", default=DEFAULT_PLAY_CMD, help="{rate} is the stream's sample rate (default: %(default)s)")
    ap.add_argument("--interval", type=float, default=1.0, help="table/stats period (s)")
    ap.add_argument("--duration", type=float, help="stop after this many seconds")
    a = ap.parse_args(argv)

    rx = Receiver(a.port, a.bind, a.latency).start()
    print(f"listening on {a.bind}:{rx.port}", file=sys.stderr)
    recorders: dict[str, UnitRecorder] = {}
    player: Player | None = None
    status_f = stats_w = None
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        status_f = open(os.path.join(a.out, "status.jsonl"), "a")
        stats_f = open(os.path.join(a.out, "stats.csv"), "a", newline="")
        stats_w = csv.writer(stats_f)
        if stats_f.tell() == 0:
            stats_w.writerow(["time", "unit", "received", "lost", "late", "duplicate", "gap_samples", "sessions",
                              "kbps", "latency_ms_median", "latency_ms_max", "test"])
    prev: dict[str, UnitStats] = {}
    t_start = last = time.time()
    tty = sys.stdout.isatty()
    try:
        while a.duration is None or time.time() - t_start < a.duration:
            try:
                b = rx.blocks.get(timeout=0.05)
                if a.out:
                    recorders.setdefault(b.unit, UnitRecorder(a.out, b.unit)).write(b)
                if a.play is not None and b.unit == a.play and b.valid:
                    if player is None:
                        player = Player(a.play_cmd, int(round(b.fs)))
                    if not player.write(b.samples):
                        print("player exited; playback off", file=sys.stderr)
                        a.play = None
            except queue.Empty:
                pass
            while not rx.statuses.empty():
                u, st, t = rx.statuses.get()
                if status_f:
                    status_f.write(json.dumps({"arrival": round(t, 3), "unit": u, **st}) + "\n")
                    status_f.flush()  # one line every few s per unit; others (a web page) read it live
            now = time.time()
            if now - last < a.interval:
                continue
            dt, last = now - last, now
            stats = rx.stats()
            rows = []
            for u in sorted(set(stats) | set(rx.status), key=lambda u: (len(u), u)):
                s, p = stats.get(u, UnitStats()), prev.get(u, UnitStats())
                rec, lost = s.received - p.received, s.lost - p.lost
                lat = sorted(s.latency[-max(1, rec):]) if s.latency else []
                med = 1e3 * lat[len(lat) // 2] if lat else float("nan")
                kbps = 8 * (s.bytes - p.bytes) / dt / 1e3
                st, at = rx.status.get(u, (None, None))
                ntest = s.test - p.test
                rows.append([u, f"{rec / dt:.0f}", f"{100 * lost / max(1, rec + lost):.1f}%", str(s.late - p.late),
                             f"{kbps:.0f}", f"{med:.0f}ms" if lat else "-", f"{ntest / dt:.0f}/s" if ntest else "-",
                             *_fmt_status(st, now - at if at else None)])
                if stats_w:
                    stats_w.writerow([f"{now:.3f}", u, rec, lost, s.late - p.late, s.duplicate - p.duplicate,
                                      s.gap_samples - p.gap_samples, s.sessions, f"{kbps:.1f}",
                                      f"{med:.1f}" if lat else "", f"{1e3 * lat[-1]:.1f}" if lat else "",
                                      s.test - p.test])
            prev = stats
            head = ["unit", "pkt/s", "loss", "late", "kbps", "latency", "test", "gps", "sync", "power", "temp",
                    "storage", "recorder", "status"]
            lines = [head, *rows]
            widths = [max(len(r[i]) for r in lines) for i in range(len(head))]
            text = "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)) for r in lines)
            stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%H:%M:%S UTC")
            if tty:
                print("\x1b[H\x1b[2J" + f"{stamp}  udp {rx.port}" + ("" if not a.play else f"  playing unit {a.play}"))
            print(text if tty else f"{stamp}\n{text}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        rx.stop()
        while not rx.blocks.empty():
            b = rx.blocks.get()
            if a.out:
                recorders.setdefault(b.unit, UnitRecorder(a.out, b.unit)).write(b)
        for r in recorders.values():
            r.close()
        if player:
            player.close()
        if status_f:
            status_f.close()
            stats_f.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
