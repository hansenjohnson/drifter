"""A simulated audio feed, for trying the real-time listening page without any drifters.

Random calls every few seconds, upcalls and tonal calls, over noise, on each drifter's channel. Every
drifter hears the same calls, each with its own delay and level, as it would from a real source. The hub
shows this in place of a drifter's stream (Hub.simulate), never in the recordings or metrics.csv: it has
its own history, which goes when it is switched off, and a real drifter that is heard takes its channel back.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from ..common.testcalls import waveform
from ..receive.rx import Block
from . import audio as AU
from . import spectro as SP

FS = SP.NOMINAL_FS
CHUNK = 4410              # samples at a time (0.5 s)
DELAY_S = 1.0             # behind real time, about as a radio link with no losses
PREFILL_S = 600.0         # made up at the start, to have something to scroll back through
CALL_EVERY_S = (4.0, 14.0)
MAX_DELAY_S = 0.6         # between drifters: within ~900 m of each other
NOISE_RMS = 10 ** (-55 / 20)
NOISE_LOOP = 1 << 18      # samples (30 s)
MAX_BEHIND_S = 30.0       # the clock was set: carry on from the new time


@dataclass
class Call:
    t: float
    kind: str             # a shape of testcalls.waveform
    duration: float
    f0: float
    f1: float
    heard: dict[str, tuple[float, float]]  # unit -> (delay s, peak amplitude)


class Simulator:
    """Makes every unit's audio up to now (advance), with each one's spectrogram and audio history."""

    def __init__(self, units: list[str], now: float, history_s: float = SP.HISTORY_S,
                 prefill_s: float = PREFILL_S, seed: int | None = None):
        self.units = list(units)
        self.rng = np.random.default_rng(seed)
        self.spectro = {u: SP.UnitSpectrogram(history_s) for u in units}
        self.audio = {u: AU.UnitAudio(history_s) for u in units}
        self.noise = {u: self._noise() for u in units}
        self.t0 = now - DELAY_S - min(prefill_s, history_s)
        self.k = 0                            # chunks made
        self.started = False                  # the prefill is done
        self.calls: list[Call] = []           # recent and coming
        self.next_call = self.t0 + 2.0

    def _noise(self) -> np.ndarray:
        """Noise that falls with frequency, as at sea; it loops without a seam."""
        f = np.fft.rfftfreq(NOISE_LOOP, 1 / FS)
        spec = np.fft.rfft(self.rng.standard_normal(NOISE_LOOP)) / np.sqrt(1 + (f / 150.0) ** 2) * (f > 15)
        x = np.fft.irfft(spec, NOISE_LOOP)
        return (x * NOISE_RMS / x.std()).astype(np.float32)

    def _call(self, t: float) -> Call:
        r = self.rng
        if r.random() < 0.5:
            kind, d, f0, f1 = "upcall", r.uniform(0.8, 1.2), r.uniform(80, 120), r.uniform(170, 250)
        elif r.random() < 0.5:
            f0 = r.uniform(250, 800)
            kind, d, f1 = "chirp", r.uniform(1.0, 2.5), f0 * r.uniform(0.9, 1.15)  # nearly steady
        else:
            f0 = r.uniform(200, 450)
            kind, d, f1 = "humpback", r.uniform(1.0, 2.0), f0
        level = r.uniform(-24, -10)
        return Call(t, kind, d, f0, f1, {u: (r.uniform(0, MAX_DELAY_S), 10 ** ((level - r.uniform(0, 14)) / 20))
                                         for u in self.units})

    def advance(self, now: float) -> list[tuple[str, np.ndarray, np.ndarray]]:
        """Make what is due by now; returns each unit's new spectrogram columns (unit, times, levels)."""
        behind = now - DELAY_S - (self.t0 + self.k * CHUNK / FS)
        if self.started and abs(behind) > MAX_BEHIND_S:
            self.k = math.floor((now - DELAY_S - self.t0) * FS / CHUNK)
            self.calls, self.next_call = [], now
        out = []
        while (start := self.t0 + self.k * CHUNK / FS) + CHUNK / FS <= now - DELAY_S:
            end = start + CHUNK / FS
            while self.next_call < end:
                self.calls.append(self._call(self.next_call))
                self.next_call += self.rng.uniform(*CALL_EVERY_S)
            self.calls = [c for c in self.calls if c.t + c.duration + MAX_DELAY_S > start]
            t = start + np.arange(CHUNK) / FS
            for u in self.units:
                i = self.k * CHUNK
                x = self.noise[u][(i + np.arange(CHUNK)) % NOISE_LOOP].astype(np.float64)
                for c in self.calls:
                    delay, amp = c.heard[u]
                    x += amp * waveform(c.kind, t - c.t - delay, c.duration, c.f0, c.f1)
                b = Block(u, 0, i, start, FS, x.astype(np.float32), True, 2, arrival=end + DELAY_S)
                cols = self.spectro[u].feed(b)
                self.audio[u].add(self.spectro[u].block_time, b)
                if cols is not None:
                    out.append((u, *cols))
            self.k += 1
        self.started = True
        return out
