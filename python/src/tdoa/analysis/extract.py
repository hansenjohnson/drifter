"""Audio by GPS time: cut any unit's recording between two GPS times, across file boundaries.

Drifter recordings are gapless from one file to the next (recorder.py), but each file has its own clock
(tdoa.analysis.timing), so a window that crosses a file boundary is stitched by placing every file at the
times its own clock gives. Where the clocks of two neighbouring files disagree (mtime-timed files are only
good to ~50 ms), that shows up as a jump at the boundary: a gap (zero-filled) or an overlap (the later file
wins). Both are reported in SegmentInfo, so a caller can drop windows that straddle a bad boundary.

    from tdoa.analysis import io, session, extract
    s = session.Session(io.scan("~/Documents/2026-04-20"))
    x, fs, info = extract.segment(s, "2", t0, t0 + 3.0)
    n = extract.noise(s, "2", t_onset, 4.0, avoid=extract.busy_intervals(detections, "2"))
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from .session import Session

MIN_GAP_S = 1e-3  # holes shorter than this (sample rounding at file boundaries) aren't reported as gaps


@dataclass
class SegmentInfo:
    unit: str
    t0: float
    t1: float
    fs: float
    files: list[str] = field(default_factory=list)       # stems of the files that contributed, in time order
    methods: list[str] = field(default_factory=list)     # their clock methods (distinct, in order)
    uncertainty_s: float = float("nan")                  # the largest clock uncertainty among them
    gaps: list[tuple[float, float]] = field(default_factory=list)  # GPS-time spans with no audio (zero-filled)
    boundary_jumps_s: list[float] = field(default_factory=list)    # next file's start minus previous file's end

    @property
    def coverage(self) -> float:
        """Fraction of the window that has audio."""
        span = self.t1 - self.t0
        return 1.0 - sum(b - a for a, b in self.gaps) / span if span > 0 else 0.0

    @property
    def crosses_boundary(self) -> bool:
        return len(self.files) > 1

    @property
    def max_jump_s(self) -> float:
        return max((abs(j) for j in self.boundary_jumps_s), default=0.0)


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """[start, stop) index ranges where mask is True."""
    d = np.diff(np.concatenate([[0], mask.view(np.int8), [0]]))
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))


def snap(session: "Session", unit: str, t: float) -> float:
    """The time of the unit's sample nearest to GPS time t (t itself if no file covers it)."""
    for rec in session.unit_recordings(unit):
        c = session.clock(rec)
        if c is not None and c.t0 <= t < c.t_end:
            return float(c.time(round(float(c.sample(t)))))
    return t


def segment(session: "Session", unit: str, t0: float, t1: float, offset: float = 0.0,
            snap_to_samples: bool = False) -> tuple[np.ndarray, float, SegmentInfo]:
    """Audio of one unit (channel 1) between GPS times t0 and t1, on a regular grid starting at t0.

    Returns (samples, fs, info); samples are float32 and zero where there is no recording. fs is the
    nominal rate (the wav header's; 0.0 if no file overlaps the window). offset shifts the
    unit's audio by hand (the review GUI's display offsets); leave it at 0 for analysis.

    Samples are placed on the grid to the nearest sample, so their times can be off by up to half a sample
    (11 us at 44.1 kHz). For TDOA, pass snap_to_samples=True: the window then moves by under half a sample
    so that it starts exactly on one of the unit's samples, and info.t0 / info.t1 give the window's exact
    times."""
    if snap_to_samples:
        d = snap(session, unit, t0) - t0
        t0, t1 = t0 + d, t1 + d
    info = SegmentInfo(unit, t0, t1, 0.0)
    out = filled = None
    prev_end = None
    for rec in session.unit_recordings(unit):
        c = session.clock(rec)
        if c is None or c.t_end + offset < t0 or c.t0 + offset > t1:
            if c is not None:
                prev_end = c.t_end
            continue
        if out is None:
            info.fs = float(session.nominal_fs(rec))
            n = int(round((t1 - t0) * info.fs))
            out, filled = np.zeros(n, dtype=np.float32), np.zeros(n, dtype=bool)
        if prev_end is not None and info.files:
            info.boundary_jumps_s.append(float(c.t0 - prev_end))
        prev_end = c.t_end
        s0 = int(np.floor(c.sample(t0 - offset)))
        s1 = int(np.ceil(c.sample(t1 - offset)))
        s0c, s1c = max(0, s0), min(c.n_frames, s1)
        if s1c <= s0c:
            continue
        x, _ = rec.read(s0c, s1c)
        i = int(round((float(c.time(s0c)) + offset - t0) * info.fs))
        j0, j1 = max(0, i), min(out.size, i + x.size)
        if j1 <= j0:
            continue
        out[j0:j1] = x[j0 - i:j1 - i]
        filled[j0:j1] = True
        info.files.append(rec.stem)
        if c.method not in info.methods:
            info.methods.append(c.method)
        u = c.uncertainty_s
        info.uncertainty_s = u if np.isnan(info.uncertainty_s) else max(info.uncertainty_s, u)
    if out is None:
        info.gaps = [(t0, t1)] if t1 > t0 else []
        return np.zeros(0, dtype=np.float32), 0.0, info
    min_gap = max(1, int(round(MIN_GAP_S * info.fs)))
    info.gaps = [(t0 + a / info.fs, t0 + b / info.fs) for a, b in _runs(~filled) if b - a >= min_gap]
    return out, info.fs, info


def busy_intervals(detections: list[dict], unit: str, pad_s: float = 0.0) -> list[tuple[float, float]]:
    """(t_start, t_end) of every detection of any kind on a unit, padded, sorted: spans that aren't noise."""
    out = []
    for d in detections:
        if str(d.get("unit")) != str(unit):
            continue
        try:
            a, b = float(d["t_start"]), float(d["t_end"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append((a - pad_s, b + pad_s))
    return sorted(out)


def noise(session: "Session", unit: str, t_onset: float, length_s: float, guard_s: float = 0.5,
          avoid: list[tuple[float, float]] = (), max_back_s: float = 60.0
          ) -> tuple[np.ndarray, float, float] | None:
    """A noise-only stretch of a unit's audio ending guard_s before t_onset, for prewhitened TDOA.

    Steps back past any span in `avoid` (other detections, see busy_intervals) and any gap in the
    recording, at most max_back_s before the onset. Returns (samples, fs, t_start), or None if there is no
    clean stretch that long."""
    avoid = sorted(avoid)
    end = t_onset - guard_s
    while end - length_s >= t_onset - max_back_s:
        start = end - length_s
        hit = [a for a, b in avoid if a < end + guard_s and b > start - guard_s]
        if hit:
            end = min(hit) - guard_s
            continue
        x, fs, info = segment(session, unit, start, end)
        if not info.gaps:
            return x, fs, start
        end = info.gaps[0][0] - guard_s / 10  # step back past the (first) gap
    return None
