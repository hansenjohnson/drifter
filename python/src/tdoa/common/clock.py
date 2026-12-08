"""Real-time sample clock from the recorder's kernel capture timestamps (numpy only)."""

from __future__ import annotations

from collections import deque

import numpy as np

# How far the kernel capture timestamps run behind the audio (ADC filter + DMA). Measured on drifter2
# and drifter3, 2026-11-03: the PPS edge recorded on channel 2 is 0.978 ms (0.978, 0.979) earlier than
# a line through the .tim timestamps predicts (HiFiBerry PCM1863, 44.1 kHz, 1024-frame periods).
# tdoa.analysis.timing uses this constant too.
ALSA_TS_LATENCY_S = 0.978e-3


class CaptureClock:
    """Maps capture frame index -> GPS time from recent (frame, timestamp) pairs.

    Like tdoa.analysis.timing.fit_line(late_only=True): timestamps are only ever late (interrupt latency),
    so the line is fitted, timestamps far above it are dropped, and it is then lowered to the
    least-delayed ones. Refitted at most every `refit_s` seconds over the last `window_s`.
    Until there are enough points it uses the latest timestamp and the nominal rate.
    """

    def __init__(self, nominal_rate: float, window_s: float = 60.0, refit_s: float = 5.0,
                 latency_s: float = ALSA_TS_LATENCY_S):
        self.nominal = float(nominal_rate)
        self.window_frames = window_s * nominal_rate
        self.refit_frames = refit_s * nominal_rate
        self.latency = latency_s
        self.points: deque[tuple[int, float]] = deque()
        self._fit: tuple[int, float, float] | None = None  # (frame0, t0, seconds per frame)
        self._fit_at = -np.inf

    def add(self, frame: int, t: float) -> None:
        self.points.append((frame, t))
        while self.points and self.points[0][0] < frame - self.window_frames:
            self.points.popleft()
        if frame - self._fit_at >= self.refit_frames:
            self._refit()
            self._fit_at = frame

    def _refit(self) -> None:
        if len(self.points) < 10:
            f0, t0 = self.points[-1]
            self._fit = (f0, t0, 1 / self.nominal)
            return
        f = np.fromiter((p[0] for p in self.points), dtype=np.float64, count=len(self.points))
        t = np.fromiter((p[1] for p in self.points), dtype=np.float64, count=len(self.points))
        f0, t0 = f[-1], t[-1]
        x, y = f - f0, t - t0
        keep = np.ones(x.size, dtype=bool)
        for _ in range(4):
            b, a = np.polyfit(x[keep], y[keep], 1)
            r = y - (a + b * x)
            med = np.median(r[keep])
            mad = 1.4826 * np.median(np.abs(r[keep] - med)) + 1e-12
            new = r <= med + 3 * mad
            if new.sum() < 3 or (new == keep).all():
                break
            keep = new
        if b <= 0 or abs(b * self.nominal - 1) > 1e-3:
            b = 1 / self.nominal  # implausible rate: keep nominal, anchored at the latest point
            a = 0.0
        else:
            a += np.percentile(r[keep], 1)
        self._fit = (int(f0), float(t0 + a), float(b))

    @property
    def ready(self) -> bool:
        return self._fit is not None

    @property
    def rate(self) -> float:
        """Measured capture rate (frames per GPS second)."""
        return 1 / self._fit[2] if self._fit else self.nominal

    def time(self, frame: float) -> float:
        """GPS time at which capture frame `frame` entered the ADC (latency removed)."""
        f0, t0, spf = self._fit
        return t0 + (frame - f0) * spf - self.latency
