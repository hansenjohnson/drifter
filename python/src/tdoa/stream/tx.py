"""stream_tx: send a buoy's live hydrophone audio and status to the boat (runs on the Pi).

    PYTHONPATH=/home/admin/drifter/py python3 -m tdoa.stream.tx --dest 192.168.1.121:5600
    python3 -m tdoa.stream.tx --source test --unit 9 --dest 127.0.0.1:5600   # synthetic, any machine

Test calls (tdoa.stream.testcalls; schedule them with tdoa-testcall) are mixed into the outgoing
audio only, at their GPS times, from the schedule in --testcall-file.

Reads recorder.py's tap (--tap), low-passes and decimates channel 1 (the hydrophone) to --rate,
and sends packets of --frame-ms with the GPS time of their first sample (see protocol.py), plus a
status packet every --status-interval seconds. With wfb-ng the destination is wfb_tx's local input
(the default, 127.0.0.1:5600); for tests over ordinary Wi-Fi it is the laptop.

A destination can have its own sample rate, codec and packet length, for a slower link:
--dest 127.0.0.1:5610@4410,adpcm,80ms sends the 900 MHz bridge (tdoa.stream.rfd) audio at 4410 Hz in
IMA ADPCM (4 bits a sample) in 80 ms packets, while the other destinations get --rate in 16-bit PCM
in --frame-ms packets. Each combination is a separate stream (its own packet numbers); status packets
go to every destination.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from collections import deque
from typing import Callable, Iterator

import numpy as np

from . import protocol as P
from . import status as S
from . import testcalls
from .clock import ALSA_TS_LATENCY_S, CaptureClock
from .dsp import Decimator
from .testcalls import TestSchedule


StreamKey = tuple[int, int, float]   # sample rate, codec, packet length (ms)


def parse_dests(specs: list[str] | None, rate: int, frame_ms: float = 40.0,
                codec: int = P.CODEC_S16) -> dict[StreamKey, list[tuple[str, int]]]:
    """{(sample rate, codec, frame ms): [(host, port)]} from --dest values (default 127.0.0.1:5600):
    HOST:PORT, then optionally @ and comma-separated options: a sample rate (4410), a codec
    (s16, adpcm) and a packet length (80ms), each defaulting to rate, codec and frame_ms."""
    out: dict[StreamKey, list[tuple[str, int]]] = {}
    for spec in specs or ["127.0.0.1:5600"]:
        addr, _, opts = spec.partition("@")
        r, c, f = rate, codec, frame_ms
        for o in filter(None, (o.strip().lower() for o in opts.split(","))):
            if o in P.CODECS:
                c = P.CODECS[o]
            elif o.endswith("ms"):
                f = float(o[:-2])
            elif o.isdigit():
                r = int(o)
            else:
                raise ValueError(f"--dest {spec}: {o!r} is not a rate, codec ({', '.join(P.CODECS)}) or NNms")
        out.setdefault((r, c, f), []).append(P.parse_addr(addr))
    return out


def default_unit() -> str:
    """Unit id from the hostname, as deploy.sh derives it (drifter2 -> 2)."""
    h = socket.gethostname().split(".")[0]
    u = h[len("drifter"):].lstrip("-_") if h.startswith("drifter") else h
    u = "".join(c if c.isalnum() or c == "_" else "_" for c in (u or h))
    return u[:8]


class Streamer:
    """Turns tap chunks into audio packets. No I/O, so it can be tested directly.

    A new session (sample_index restarts at 0) begins whenever the audio timeline breaks:
    the first chunk, a gap in the recorder's frame count (recorder restarted), an ALSA overrun,
    or a change of rate or channels.

    Audio is filtered in batches of at least `batch` capture frames (~93 ms by default), which
    keeps the per-call numpy overhead down on the Pi at the cost of that much latency.

    If `testcall` (a TestSchedule) is set, its calls are added to the outgoing audio at their GPS
    times (never to the recordings), and the packets carrying them are flagged FLAG_TEST.
    `position` returns this buoy's (lat, lon), for schedules with a pretend source position.
    """

    def __init__(self, unit: str | None = None, out_rate: int = 8820, frame_ms: float = 20.0,
                 timing: Callable[[], int] = lambda: P.TIMING_GPS, batch: int = 4096,
                 testcall: TestSchedule | None = None,
                 position: Callable[[], tuple[float, float] | None] = lambda: None,
                 codec: int = P.CODEC_S16):
        self.unit = unit
        self.out_rate = out_rate
        self.frame_ms = frame_ms
        self.codec = codec
        self.batch = batch
        self.timing = timing          # quality of the system clock right now (from chrony)
        self.seq = 0
        self.session = int(time.time()) & 0xFFFFFFFF  # distinct across stream_tx restarts too
        self._key = None              # (rate, channels, xruns) of the current session
        self._expect = None           # stream_frame expected next
        self.last_chunk: P.TapChunk | None = None
        self.last_chunk_at = 0.0
        self.packets = 0
        self.sessions = 0
        self.testcall = testcall
        self.position = position
        self.test_packets = 0

    def _new_session(self, c: P.TapChunk) -> None:
        if c.rate % self.out_rate:
            raise ValueError(f"stream rate {self.out_rate} must divide the capture rate {c.rate}")
        self.factor = c.rate // self.out_rate
        self.frame_n = max(1, int(round(self.frame_ms * 1e-3 * self.out_rate)))
        if self.codec == P.CODEC_ADPCM:
            self.frame_n += self.frame_n % 2  # ADPCM packs two samples a byte
        if P.AUDIO_HEADER.size + P.payload_size(self.frame_n, self.codec) > P.MAX_DATAGRAM:
            raise ValueError(f"--frame-ms {self.frame_ms} makes packets larger than {P.MAX_DATAGRAM} bytes")
        if self.sessions:
            self.session = (self.session + 1) & 0xFFFFFFFF
        self.sessions += 1
        self.dec = Decimator(self.factor)
        self.clock = CaptureClock(c.rate)
        self.start_frame = c.stream_frame   # capture frame of session input sample 0
        self._in: list[np.ndarray] = []     # channel-1 samples waiting to be filtered
        self._in_n = 0
        self.pending = np.zeros(0)          # filtered samples not yet in a packet
        self.next_index = 0                 # stream sample index of pending[0]
        self.files: deque[P.TapChunk] = deque(maxlen=128)  # recent chunk -> file mapping (no audio kept)
        self._key = (c.rate, c.channels, c.xruns)

    def _file_of(self, frame: float) -> tuple[int, int]:
        """(file number, frame within file) of a capture frame, from recent chunks."""
        frame = int(round(frame))
        ref = self.files[0]
        for c in self.files:
            if c.stream_frame <= frame:
                ref = c
        fif, fn = ref.frame_in_file + max(0, frame - ref.stream_frame), ref.file_number
        if ref.frames_per_file:
            fn += fif // ref.frames_per_file
            fif %= ref.frames_per_file
        return fn, fif

    def push(self, c: P.TapChunk) -> list[P.AudioPacket]:
        self.last_chunk, self.last_chunk_at = c, time.time()
        if self.unit is None:
            self.unit = c.unit
        out = []
        if (c.rate, c.channels, c.xruns) != self._key or c.stream_frame != self._expect:
            if self._key is not None:
                out = self.flush()  # finish the old session's audio first
            self._new_session(c)
        self._expect = c.stream_frame + c.n_frames
        self.files.append(P.TapChunk(c.unit, c.channels, c.rate, c.frames_per_file, c.file_number,
                                     c.frame_in_file, c.stream_frame, 0, 0.0, 0, 0, 0, b""))
        if c.ts_frame > 0:
            self.clock.add(c.ts_frame, c.ts)
        self._in.append(np.frombuffer(c.data, dtype="<i2")[::c.channels])  # channel 1
        self._in_n += c.n_frames
        return out + (self.flush() if self._in_n >= self.batch else [])

    def flush(self) -> list[P.AudioPacket]:
        """Filter whatever input is waiting and packetize all complete packets."""
        if not self._in:
            return []
        x = np.concatenate(self._in) / 32768.0
        self._in, self._in_n = [], 0
        y = self.dec.push(x)
        buf = np.concatenate([self.pending, y]) if self.pending.size else y
        n = buf.size // self.frame_n
        out = [self._packet(buf[k * self.frame_n:(k + 1) * self.frame_n]) for k in range(n)]
        self.pending = buf[n * self.frame_n:]
        return out

    def _packet(self, block: np.ndarray) -> P.AudioPacket:
        j = self.next_index
        frame = self.start_frame + j * self.factor - self.dec.delay  # capture frame of this sample
        if self.clock.ready:
            t_first, fs, timing = self.clock.time(frame), self.clock.rate / self.factor, self.timing()
        else:
            t_first, fs, timing = 0.0, float(self.out_rate), P.TIMING_NONE
        fn, fif = self._file_of(frame)
        flags = 0
        if self.testcall is not None and timing != P.TIMING_NONE:
            inj = self.testcall.render(t_first + np.arange(block.size) / fs, self.position())
            if inj.any():
                block = block + inj
                flags |= P.FLAG_TEST
                self.test_packets += 1
        pcm = np.clip(np.round(block * 32768.0), -32768, 32767).astype("<i2")
        p = P.AudioPacket(self.unit, self.seq, self.session, j, t_first, fs, timing, fn, fif,
                          P.encode_samples(pcm, self.codec), self.codec, flags)
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.next_index += block.size
        self.packets += 1
        return p


# --- sources --------------------------------------------------------------------

def tap_source(addr: tuple[str, int], stop: threading.Event) -> Iterator[P.TapChunk | None]:
    """Chunks from recorder.py's tap; yields None about once a second while it is quiet."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    s.bind(addr)
    s.settimeout(1.0)
    while not stop.is_set():
        try:
            d = s.recv(65536)
        except socket.timeout:
            yield None
            continue
        c = P.parse_tap(d)
        if c is not None:
            yield c


def demo_signal(t: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Synthetic (hydrophone, PPS) at GPS times t: a 100->250 Hz upsweep in each second (0.1-0.9 s),
    a 1 kHz tone at -30 dBFS, and a 100 ms pulse at each whole second on channel 2."""
    ph = t % 1.0
    sweep_t = np.clip(ph - 0.1, 0, 0.8)
    sweep = np.where((ph >= 0.1) & (ph < 0.9),
                     0.3 * np.sin(2 * np.pi * (100 * sweep_t + 0.5 * (150 / 0.8) * sweep_t ** 2)), 0.0)
    tone = 0.0316 * np.sin(2 * np.pi * 1000.0 * (t % 1000.0))
    pps = np.where(ph < 0.1, 0.03, 0.0)
    return sweep + tone, pps


def synthetic_source(unit: str, stop: threading.Event, rate: int = 44100, chunk: int = 1024,
                     t0: float | None = None, realtime: bool = True, n_chunks: int | None = None,
                     signal: Callable = demo_signal, frames_per_file: int = 300 * 44100) -> Iterator[P.TapChunk]:
    """Tap chunks of signal(t) -> (hydrophone, PPS), timestamped like the real recorder (incl. capture latency)."""
    t0 = time.time() if t0 is None else t0
    fpf = frames_per_file
    k = 0
    while not stop.is_set() and (n_chunks is None or k // chunk < n_chunks):
        t = t0 + (k + np.arange(chunk)) / rate
        if realtime and (wait := t[-1] - time.time()) > 0:
            time.sleep(wait)
        h, pps = signal(t)
        data = np.clip(np.round(np.stack([h, pps], axis=1) * 32768), -32768, 32767).astype("<i2").tobytes()
        end = k + chunk
        yield P.TapChunk(unit, 2, rate, fpf, 1 + k // fpf, k % fpf, k, end,
                         t0 + end / rate + ALSA_TS_LATENCY_S, 0, 0, 0, data)
        k = end


# --- main -------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-stream-tx", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=("tap", "test"), default="tap")
    ap.add_argument("--tap", default="127.0.0.1:5700", help="address recorder.py --tap sends to")
    ap.add_argument("--dest", action="append",
                    help="HOST:PORT[@OPTS] to send to (repeatable; default 127.0.0.1:5600). OPTS, comma-separated: "
                         "its own sample rate, codec (s16, adpcm) and packet length, e.g. 127.0.0.1:5610@4410,adpcm,80ms")
    ap.add_argument("--unit", help="unit id (default: from the tap, or the hostname for --source test)")
    ap.add_argument("--rate", type=int, default=8820, help="stream sample rate (must divide 44100)")
    ap.add_argument("--frame-ms", type=float, default=40.0,
                    help="audio per packet (fewer, bigger packets make wfb-ng's 100-packet FEC blocks span ~4 s)")
    ap.add_argument("--status-interval", type=float, default=5.0)
    ap.add_argument("--data-dir", default="/external/drifter", help="for the free-space figure")
    ap.add_argument("--version-file", default="/home/admin/drifter/VERSION")
    ap.add_argument("--no-gpsd", action="store_true")
    ap.add_argument("--testcall-file", default=testcalls.DEFAULT_FILE,
                    help="test-call schedule to mix into the stream (written by tdoa-testcall)")
    a = ap.parse_args(argv)
    by_key = parse_dests(a.dest, a.rate, a.frame_ms)
    dests = [d for ds in by_key.values() for d in ds]
    unit = a.unit or (default_unit() if a.source == "test" else None)

    stop = threading.Event()
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    errors = [0]
    lock = threading.Lock()

    def send(d: bytes, to: list[tuple[str, int]] = dests) -> None:
        for addr in to:
            try:
                out.sendto(d, addr)
            except OSError:
                with lock:
                    errors[0] += 1

    gpsd = None if a.no_gpsd else S.GpsdWatcher()
    if gpsd:
        gpsd.start()
    chrony_state = {"locked": False}

    def position() -> tuple[float, float] | None:
        """This buoy's latest fix, if recent (for test calls from a pretend source position)."""
        t = gpsd.tpv if gpsd else None
        if t and t.get("mode", 0) >= 2 and "lat" in t and time.time() - gpsd.tpv_at < 10:
            return t["lat"], t["lon"]
        return None

    streamers = {k: Streamer(unit, k[0], k[2],
                             timing=lambda: P.TIMING_GPS if chrony_state["locked"] else P.TIMING_SYSTEM,
                             position=position, codec=k[1])
                 for k in by_key}
    streamer = streamers.get((a.rate, P.CODEC_S16, a.frame_ms)) or next(iter(streamers.values()))  # status reports on it
    test_mtime = [None]

    def check_testcall() -> None:
        """Pick up a new, changed or removed test-call schedule."""
        try:
            m = os.stat(a.testcall_file).st_mtime_ns
        except OSError:
            m = None
        if m == test_mtime[0]:
            return
        test_mtime[0] = m
        try:
            tc = testcalls.load_schedule(a.testcall_file)
        except (OSError, ValueError, TypeError) as e:
            print(f"stream_tx: ignoring test-call schedule {a.testcall_file}: {e}", flush=True)
            tc = None
        for s in streamers.values():
            s.testcall = tc
        print(f"stream_tx: test calls {streamer.testcall.describe() if streamer.testcall else 'off'}", flush=True)

    def status_loop() -> None:
        seq = 0
        while not stop.wait(0 if seq == 0 else a.status_interval):
            st = S.snapshot(gpsd, a.data_dir, a.version_file)
            chrony_state["locked"] = bool(st.get("chrony", {}).get("locked"))
            c = streamer.last_chunk
            if c is not None:
                st["rec"] = {"file": c.file_number, "frame": c.frame_in_file, "age": round(time.time() - streamer.last_chunk_at, 2),
                             "xruns": c.xruns, "drops": c.tap_drops}
                if streamer.sessions and streamer.clock.ready:
                    st["rec"]["rate"] = round(streamer.clock.rate, 4)
            st["tx"] = {"pkts": streamer.packets, "errs": errors[0], "session": streamer.session,
                        "rate": streamer.out_rate, "src": a.source}
            if len(streamers) > 1:
                st["tx"]["rates"] = {str(k[0]): s.packets for k, s in streamers.items()}
            tc = streamer.testcall
            if tc is not None:
                nxt = testcalls.next_start(tc, time.time())
                d = tc.delay(position())
                st["test"] = {"call": tc.describe(), "next": nxt and round(nxt, 3),
                              "delay_ms": None if d is None else round(d * 1e3, 3), "pkts": streamer.test_packets}
            u = streamer.unit or unit or default_unit()
            try:
                send(P.pack_status(u, seq, st))
            except ValueError as e:  # too big: drop the bulkiest optional parts
                print(f"status packet: {e}", file=sys.stderr, flush=True)
                st.pop("gps", None)
                send(P.pack_status(u, seq, st))
            seq += 1

    threading.Thread(target=status_loop, daemon=True, name="status").start()
    source = (tap_source(P.parse_addr(a.tap), stop) if a.source == "tap"
              else synthetic_source(unit, stop))
    codec_names = {v: k for k, v in P.CODECS.items()}
    for (r, cod, fms), ds in by_key.items():
        print(f"stream_tx: {a.source} -> {', '.join(f'{h}:{p}' for h, p in ds)} at {r} Hz, "
              f"{codec_names[cod]}, {fms:g} ms packets", flush=True)
    last_log = last_check = time.time()
    check_testcall()
    try:
        for c in source:
            if c is not None:
                for k, s in streamers.items():
                    for p in s.push(c):
                        send(P.pack_audio(p), by_key[k])
            if time.time() - last_check >= 1:
                last_check = time.time()
                check_testcall()
            if time.time() - last_log >= 60:
                last_log = time.time()
                print(f"stream_tx: {streamer.packets} packets, {errors[0]} send errors, session {streamer.session}",
                      flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
