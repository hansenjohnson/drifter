"""A simulated audio feed, for trying the real-time listening page without any drifters.

Random calls every few seconds, upcalls and tonal calls, over noise, on each drifter's channel. Each call is
made somewhere around the drifters, which drift slowly, so every drifter hears it with the delay and level of
its distance: it can be localized (sounds.py), and where it really was is known (truth). The hub
shows this in place of a drifter's stream (Hub.simulate), never in the recordings or metrics.csv: it has
its own history, which goes when it is switched off, and a real drifter that is heard takes its channel back.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np

from ..common.testcalls import SOUND_SPEED, distance_m, waveform
from ..receive.rx import Block
from . import audio as AU
from . import spectro as SP

FS = SP.NOMINAL_FS
CHUNK = 4410              # samples at a time (0.5 s)
DELAY_S = 1.0             # behind real time, about as a radio link with no losses
PREFILL_S = 600.0         # made up at the start, to have something to scroll back through
CALL_EVERY_S = (4.0, 14.0)
CENTER = (43.6750, -70.2250)  # Casco Bay
SPREAD_M = (250.0, 450.0)     # the drifters' distance from their middle
DRIFT_M_S = 0.15
SOURCE_M = 900.0              # calls come from within this far of the middle ...
FAR_M = (4000.0, 8000.0)      # ... or a few from this far: only their direction can be found
FAR_SHARE = 0.12
MAX_DELAY_S = 1.0             # between drifters, at most
EARTH_M_PER_DEG = 111195.0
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
    source: tuple[float, float]            # lat, lon
    heard: dict[str, tuple[float, float]]  # unit -> (delay s after the first one, peak amplitude)


class Simulator:
    """Makes every unit's audio up to now (advance), with each one's spectrogram and audio history."""

    def __init__(self, units: list[str], now: float, history_s: float = SP.HISTORY_S,
                 prefill_s: float = PREFILL_S, seed: int | None = None,
                 center: tuple[float, float] | None = None):
        self.units = list(units)
        self.rng = np.random.default_rng(seed)
        self.spectro = {u: SP.UnitSpectrogram(history_s) for u in units}
        self.audio = {u: AU.UnitAudio(history_s) for u in units}
        self.noise = {u: self._noise() for u in units}
        self.center = center or CENTER
        turn = self.rng.uniform(0, 360)
        self.home = {u: (self.rng.uniform(*SPREAD_M), turn + 360 * i / len(units) + self.rng.uniform(-20, 20))
                     for i, u in enumerate(units)}               # (metres, bearing) from the middle, at t0
        together = self.rng.uniform(0, 360)
        self.drift = {u: together + self.rng.uniform(-25, 25) for u in units}  # bearing it drifts to
        self.t0 = now - DELAY_S - min(prefill_s, history_s)
        self.k = 0                            # chunks made
        self.started = False                  # the prefill is done
        self.calls: list[Call] = []           # recent and coming
        self.history: deque[Call] = deque(maxlen=int(history_s / CALL_EVERY_S[0]) + 10)
        self.next_call = self.t0 + 2.0

    def _noise(self) -> np.ndarray:
        """Noise that falls with frequency, as at sea; it loops without a seam."""
        f = np.fft.rfftfreq(NOISE_LOOP, 1 / FS)
        spec = np.fft.rfft(self.rng.standard_normal(NOISE_LOOP)) / np.sqrt(1 + (f / 150.0) ** 2) * (f > 15)
        x = np.fft.irfft(spec, NOISE_LOOP)
        return (x * NOISE_RMS / x.std()).astype(np.float32)

    @staticmethod
    def _move(p: tuple[float, float], metres: float, bearing: float) -> tuple[float, float]:
        th = math.radians(bearing)
        return (p[0] + metres * math.cos(th) / EARTH_M_PER_DEG,
                p[1] + metres * math.sin(th) / (EARTH_M_PER_DEG * math.cos(math.radians(p[0]))))

    def position(self, unit: str, t: float) -> tuple[float, float] | None:
        """Where the simulated drifter was at time t."""
        if unit not in self.home:
            return None
        return self._move(self._move(self.center, *self.home[unit]), DRIFT_M_S * (t - self.t0), self.drift[unit])

    def truth(self, unit: str, t0: float, t1: float) -> tuple[float, float] | None:
        """Where the call the unit heard from t0 to t1 really was; None if there was none, or several."""
        def overlap(c):
            a = c.t + c.heard[unit][0]
            return min(t1, a + c.duration) - max(t0, a)
        found = [c for c in list(self.history) if unit in c.heard and overlap(c) > 0.3 * min(t1 - t0, c.duration)]
        return found[0].source if len(found) == 1 else None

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
        far = r.random() < FAR_SHARE
        source = self._move(self.center, r.uniform(*FAR_M) if far else SOURCE_M * math.sqrt(r.random()), r.uniform(0, 360))
        dist = {u: distance_m(source, self.position(u, t)) for u in self.home}
        near, level = min(dist.values()), r.uniform(-18, -8)
        return Call(t, kind, d, f0, f1, source,
                    {u: ((m - near) / SOUND_SPEED, 10 ** ((level - min(16.0, 20 * math.log10(max(m, 50) / max(near, 50)))) / 20))
                     for u, m in dist.items()})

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
                self.history.append(self.calls[-1])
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
