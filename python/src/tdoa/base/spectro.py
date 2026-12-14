"""Live spectrograms of every drifter's stream, for the real-time listening page.

The hub feeds each unit's blocks (tdoa.receive.rx.Block) to a UnitSpectrogram, all the time, so the last
hour is there for anyone who opens the page and, later, for call detection. Each column is placed at an
absolute time (the centre of its frame), so bursts, late repairs, gaps and restarts land where they
belong and the drifters share one time axis:
  - "gps":     the drifter's GPS time (t_first with timing 2)
  - "system":  the drifter's own clock (timing 1), not disciplined by GPS
  - "arrival": when the audio arrived here, for a drifter with no clock or one that is far off
Columns that are mostly dropped audio are not made at all: the page shows "no data" there.

Columns go to the browser as 8-bit levels (DB_MIN..+3 dB re a full-scale sine, DB_STEP per step), in
pack()'s binary format, both live (/ws/spectrogram) and from the history (/api/spectrogram/{unit}).
"""

from __future__ import annotations

import struct
import threading

import numpy as np

NFFT = 1024           # 8.6 Hz bins at 8820 Hz
HOP = 256             # 29 ms: ~34.5 columns a second
BINS = NFFT // 2 + 1
DB_MIN = -150.0       # level 0 (below the int16 quantization floor, ~-128 dB a bin); 255 is +3 dB
DB_STEP = 0.6
NOMINAL_FS = 8820.0
HISTORY_S = 3600.0
CLOCK_SANE_S = 120.0  # a drifter clock further than this from the arrival time is not believed
MIN_VALID = 0.5       # a frame needs this much real audio to become a column

MAGIC = b"DSPC"
VERSION = 1
HEADER = struct.Struct("<4sBBHH")  # magic, version, unit name length, columns, bins


def config(history_s: float = HISTORY_S) -> dict:
    return {"fs": NOMINAL_FS, "nfft": NFFT, "hop": HOP, "bins": BINS, "db_min": DB_MIN, "db_step": DB_STEP,
            "history_s": history_s}


def pack(unit: str, times: np.ndarray, data: np.ndarray) -> bytes:
    """Columns as bytes: header, the unit's name, float64 times, then uint8 levels column by column."""
    name = unit.encode("ascii")
    n = len(times)
    bins = data.shape[1] if n else BINS
    return (HEADER.pack(MAGIC, VERSION, len(name), n, bins) + name
            + np.asarray(times, "<f8").tobytes() + np.ascontiguousarray(data, np.uint8).tobytes())


def unpack(buf: bytes) -> tuple[str, np.ndarray, np.ndarray]:
    magic, version, name_len, n, bins = HEADER.unpack_from(buf)
    if magic != MAGIC or version != VERSION:
        raise ValueError("not a spectrogram message")
    at = HEADER.size
    unit = buf[at:at + name_len].decode("ascii")
    at += name_len
    times = np.frombuffer(buf, "<f8", n, at)
    data = np.frombuffer(buf, np.uint8, n * bins, at + 8 * n).reshape(n, bins)
    return unit, times, data


class UnitSpectrogram:
    """One drifter's spectrogram: feed() it every block; range() reads the history (any thread)."""

    def __init__(self, history_s: float = HISTORY_S, nfft: int = NFFT, hop: int = HOP):
        self.nfft, self.hop = nfft, hop
        self.win = np.hanning(nfft).astype(np.float32)
        self.ref = float(self.win.sum()) / 2  # |rfft| of a full-scale sine at its bin
        self.history_s = history_s
        cap = int(history_s * NOMINAL_FS / hop * 1.05) + 16
        self.times = np.full(cap, np.nan)
        self.data = np.zeros((cap, nfft // 2 + 1), np.uint8)
        self.written = 0
        self.lock = threading.Lock()
        self.clock: str | None = None  # how the latest columns were timed
        self.block_time = 0.0          # the latest block's first sample, on this time axis (audio.UnitAudio)
        self.session: int | None = None
        self.next_index: int | None = None
        self.fs = 0.0
        self.anchor: float | None = None  # arrival time of sample 0 of the session (for "arrival" timing)
        self.buf = np.zeros(0, np.float32)
        self.valid = np.zeros(0, bool)
        self.buf_index = 0  # sample index of buf[0]

    # --- feeding (the hub thread) --------------------------------------------------------

    def _block_time(self, b) -> float:
        """Time of the block's first sample."""
        if b.timing >= 1 and b.t_first > 0 and (not b.arrival or abs(b.arrival - b.t_first) < CLOCK_SANE_S):
            self.clock = "gps" if b.timing >= 2 else "system"
            return b.t_first
        self.clock = "arrival"
        a = b.arrival - b.sample_index / b.fs
        # the earliest arrival is the least delayed; a gap block's arrival is only when it was declared
        if self.anchor is None or (b.valid and a < self.anchor):
            self.anchor = a
        return self.anchor + b.sample_index / b.fs

    def feed(self, b) -> tuple[np.ndarray, np.ndarray] | None:
        """Take one block; returns the new columns (times, levels) or None."""
        if b.session != self.session or b.sample_index != self.next_index or abs(b.fs - self.fs) > 1:
            if b.session != self.session:
                self.anchor = None
            self.session, self.fs = b.session, b.fs
            self.buf, self.valid, self.buf_index = np.zeros(0, np.float32), np.zeros(0, bool), b.sample_index
        t0 = self.block_time = self._block_time(b)
        x = np.asarray(b.samples, np.float32)
        self.buf = np.concatenate([self.buf, x])
        self.valid = np.concatenate([self.valid, np.full(x.size, bool(b.valid))])
        self.next_index = b.sample_index + x.size
        if self.buf.size < self.nfft:
            return None

        count = (self.buf.size - self.nfft) // self.hop + 1
        starts = np.arange(count) * self.hop
        cum = np.concatenate([[0], np.cumsum(self.valid)])
        good = (cum[starts + self.nfft] - cum[starts]) >= MIN_VALID * self.nfft
        out = None
        if good.any():
            s = starts[good]
            frames = np.lib.stride_tricks.sliding_window_view(self.buf, self.nfft)[s] * self.win
            mag = np.abs(np.fft.rfft(frames, axis=1)) / self.ref
            db = 20 * np.log10(mag + 1e-12)
            levels = np.clip(np.round((db - DB_MIN) / DB_STEP), 0, 255).astype(np.uint8)
            times = t0 + (self.buf_index + s + self.nfft / 2 - b.sample_index) / b.fs
            self._store(times, levels)
            out = (times, levels)
        used = count * self.hop
        self.buf, self.valid = self.buf[used:], self.valid[used:]
        self.buf_index += used
        return out

    def _store(self, times: np.ndarray, levels: np.ndarray) -> None:
        cap = len(self.times)
        idx = (self.written + np.arange(len(times))) % cap
        with self.lock:
            self.times[idx] = times
            self.data[idx] = levels
            self.written += len(times)

    # --- reading (any thread) --------------------------------------------------------------

    def range(self, t0: float, t1: float) -> tuple[np.ndarray, np.ndarray]:
        """The columns from t0 to t1, in time order."""
        with self.lock:
            idx = np.nonzero((self.times >= t0) & (self.times <= t1))[0]
            times, data = self.times[idx], self.data[idx]
        order = np.argsort(times, kind="stable")
        return times[order], data[order]
