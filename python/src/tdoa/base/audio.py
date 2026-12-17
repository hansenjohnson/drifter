"""The last hour of every drifter's audio, for listening on the real-time listening page.

The hub adds each unit's blocks (tdoa.receive.rx.Block) to a UnitAudio at the same block times as its
spectrogram (spectro.UnitSpectrogram.block_time), so what is heard lines up with what is drawn. The page
fetches short pieces by time (/api/audio/{unit}), for live listening as well as for replaying: live is
only the newest audio. Dropouts come out as silence, so a piece is always as long as the time it covers.
clip() is the same audio for measuring with: on an even grid in the drifter's time, with what is real marked.
"""

from __future__ import annotations

import struct
import threading
from collections import deque
from dataclasses import dataclass

import numpy as np

from .spectro import HISTORY_S, NOMINAL_FS

JOIN_S = 0.02     # entries whose times agree to within this follow each other without a gap or a cut
EXTEND_S = 0.005  # a block joins the last entry if its time agrees with the entry's to within this ...
ENTRY_S = 0.5     # ... and the entry is shorter than this
MAX_PIECE_S = 30.0

MAGIC = b"DAUD"
VERSION = 1
HEADER = struct.Struct("<4sHHIIddd")  # magic, version, 0, fs, samples of real audio, start, end, latest


@dataclass
class Piece:
    """The audio from start to end: int16, with silence where none was received."""
    start: float
    end: float      # at most `latest`: ask for what follows from here
    latest: float   # the unit's audio is known up to here (0: none yet)
    fs: int
    valid: int      # how many samples are real audio
    pcm: np.ndarray


def pack(p: Piece) -> bytes:
    return HEADER.pack(MAGIC, VERSION, 0, p.fs, p.valid, p.start, p.end, p.latest) + p.pcm.astype("<i2").tobytes()


def unpack(buf: bytes) -> Piece:
    magic, version, _, fs, valid, start, end, latest = HEADER.unpack_from(buf)
    if magic != MAGIC or version != VERSION:
        raise ValueError("not an audio message")
    return Piece(start, end, latest, fs, valid, np.frombuffer(buf, "<i2", offset=HEADER.size))


@dataclass
class Entry:
    """A short run of consecutive samples in the ring."""
    t0: float
    pos: int        # of its first sample, counted from the first one ever stored
    n: int
    fs: float
    clock: str = "gps"  # what timed it: see spectro.py


class UnitAudio:
    """One drifter's audio: add() every block; range() reads the history (any thread)."""

    def __init__(self, history_s: float = HISTORY_S):
        self.ring = np.zeros(int(history_s * NOMINAL_FS * 1.05) + 1, np.int16)
        self.written = 0
        self.entries: deque[Entry] = deque()
        self.latest = 0.0
        self.fs = NOMINAL_FS
        self.next: tuple[int, int] | None = None  # (session, sample_index) that continues the last entry
        self.lock = threading.Lock()

    def add(self, t0: float, b, clock: str = "gps") -> None:
        """Take one block whose first sample is at time t0, by that clock."""
        n, cap = b.samples.size, len(self.ring)
        with self.lock:
            self.fs = b.fs
            self.latest = t0 + n / b.fs
            if not b.valid or not n:  # a dropout: nothing to keep, but it is now known to be one
                self.next = None
                return
            x = np.clip(np.round(b.samples * 32768.0), -32768, 32767).astype(np.int16)
            e = self.entries[-1] if self.entries else None
            if (e is not None and self.next == (b.session, b.sample_index) and e.n < ENTRY_S * e.fs and e.clock == clock
                    and abs(e.t0 + e.n / e.fs - t0) < EXTEND_S):
                e.n += n
            else:
                self.entries.append(Entry(t0, self.written, n, b.fs, clock))
            self.ring[(self.written + np.arange(n)) % cap] = x
            self.written += n
            self.next = (b.session, b.sample_index + n)
            while self.entries[0].pos < self.written - cap:  # (partly) overwritten
                self.entries.popleft()

    def range(self, start: float, end: float) -> Piece:
        """The audio from start to end, or to the latest there is. Asking again from the returned end
        continues exactly where this left off: no sample is missed or repeated."""
        with self.lock:
            fs, latest = self.fs, self.latest
            end = max(start, min(end, latest))
            es = sorted((e for e in self.entries if e.t0 < end + 1 and e.t0 + e.n / e.fs > start - 1),
                        key=lambda e: e.t0)
            out, valid, at = [], 0, start  # `at`: the time reached so far
            for i, e in enumerate(es):
                stop = e.t0 + e.n / e.fs
                if i + 1 < len(es) and abs(es[i + 1].t0 - stop) < JOIN_S:
                    stop = es[i + 1].t0  # the clocks' small disagreements are spread over the entry
                lo, hi = max(at, e.t0), min(end, stop)
                if hi <= lo:
                    continue
                a, z = (int(round((t - e.t0) / (stop - e.t0) * e.n)) for t in (lo, hi))
                if lo - at >= JOIN_S:
                    out.append(np.zeros(int(round((lo - at) * fs)), np.int16))
                out.append(self.ring[(e.pos + np.arange(a, z)) % len(self.ring)])
                valid += z - a
                at = hi
            if end - at >= JOIN_S:
                out.append(np.zeros(int(round((end - at) * fs)), np.int16))
        return Piece(start, end, latest, int(round(fs)), valid, np.concatenate(out) if out else np.zeros(0, np.int16))

    def clip(self, start: float, end: float) -> tuple[np.ndarray, np.ndarray, float, float, set[str]] | None:
        """The audio from start to end for measuring arrival times: (samples, which are real, time of the
        first one, sample rate, clocks). Sample i is at t0 + i / fs, to within half a sample; None if there is
        no audio at all in the stretch."""
        with self.lock:
            es = sorted((e for e in self.entries if e.t0 < end and e.t0 + e.n / e.fs > start), key=lambda e: e.t0)
            data = [self.ring[(e.pos + np.arange(e.n)) % len(self.ring)] for e in es]
        if not es:
            return None
        fs = float(np.median([e.fs for e in es]))
        # consecutive entries are one run of samples: timed as a whole, not entry by entry
        runs: list[list[int]] = []
        for i, e in enumerate(es):
            p = es[i - 1] if i else None
            if p is not None and e.pos == p.pos + p.n and abs(p.t0 + p.n / fs - e.t0) < JOIN_S:
                runs[-1].append(i)
            else:
                runs.append([i])
        placed = []
        for run in runs:
            off = np.concatenate([[0], np.cumsum([es[i].n for i in run])])
            t0 = float(np.mean([es[i].t0 - o / fs for i, o in zip(run, off)]))
            placed.append((t0, np.concatenate([data[i] for i in run])))
        ref = max(placed, key=lambda p: p[1].size)[0]  # the longest run's samples are the grid
        t_grid = ref + np.floor((start - ref) * fs + 1e-6) / fs  # at or just before start, as search.find expects
        n = max(0, int(np.ceil((end - t_grid) * fs - 1e-6)))
        x, valid = np.zeros(n), np.zeros(n, bool)
        for t0, y in placed:
            k = int(round((t0 - t_grid) * fs))
            a, z = max(0, k), min(n, k + y.size)
            if z > a:
                x[a:z], valid[a:z] = y[a - k:z - k] / 32768.0, True
        return (x, valid, float(t_grid), fs, {e.clock for e in es}) if valid.any() else None
