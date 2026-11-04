"""Streaming decimation with numpy only (runs on the Pi, which has no scipy)."""

from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view


def lowpass_taps(factor: int, taps_per_phase: int = 64, beta: float = 6.8) -> np.ndarray:
    """Kaiser-windowed sinc low-pass for decimating by `factor`.

    Odd length, so the group delay is a whole number of input samples. Cut-off at 93% of the
    output Nyquist frequency; beta 6.8 gives about 70 dB of stop-band attenuation. For /5 at
    44.1 kHz: flat to ~3.8 kHz, alias-free above ~4.4 kHz.
    """
    n = factor * taps_per_phase + 1
    fc = 0.93 * 0.5 / factor  # cycles per input sample
    k = np.arange(n) - (n - 1) / 2
    h = 2 * fc * np.sinc(2 * fc * k) * np.kaiser(n, beta)
    return h / h.sum()


class Decimator:
    """Low-pass and keep every factor-th sample, across consecutive chunks.

    Output sample j corresponds to input sample j * factor - delay (the filter's group delay),
    counting input samples from the first one ever pushed. The first outputs, whose window
    reaches back before the start, see zeros there.
    """

    def __init__(self, factor: int, taps: np.ndarray | None = None):
        self.factor = factor
        self.taps = lowpass_taps(factor) if taps is None else np.asarray(taps, dtype=np.float64)
        self.delay = (self.taps.size - 1) // 2
        self._rev = self.taps[::-1].copy()
        self._hist = np.zeros(self.taps.size - 1)
        self._pos = 0       # input samples pushed so far
        self._next = 0      # input index whose window ends the next output

    @property
    def n_out(self) -> int:
        """Output samples produced so far."""
        return self._next // self.factor

    def push(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        buf = np.concatenate([self._hist, x])
        start = self._pos - self._hist.size          # input index of buf[0]
        self._pos += x.size
        m = self._next
        if m >= self._pos:
            self._hist = buf[-self._hist.size:] if self._hist.size else buf[:0]
            return np.zeros(0)
        # windows ending at input indices m, m + factor, ... < pos
        ends = np.arange(m, self._pos, self.factor)
        win = sliding_window_view(buf, self.taps.size)  # win[i] covers buf[i : i + ntaps]
        y = win[ends - start - (self.taps.size - 1)] @ self._rev
        self._next = int(ends[-1]) + self.factor
        self._hist = buf[-self._hist.size:] if self._hist.size else buf[:0]
        return y
