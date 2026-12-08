"""Find GPS pulse-per-second edges recorded on an audio channel.

With the GPS hat's PPS wired into the ADC's second input (see docs/setup.md), each
rising edge marks the start of a GPS second. The ADC's input high-pass and
anti-alias filters turn the 3.3 V step into a band-limited step followed by a
slow decay, so edges are located as the 50% crossing between the level just
before the edge and the peak just after it, interpolated between samples. The
filters' delay is identical on the hydrophone channel, so it cancels.
"""

from __future__ import annotations

import numpy as np
from scipy import signal


def find_edges(x: np.ndarray, fs: float, min_snr: float = 20.0, rise_s: float = 1e-3) -> np.ndarray:
    """Sub-sample positions (in samples) of PPS rising edges in x."""
    if x.size < int(fs):
        return np.zeros(0)
    d = np.diff(x.astype(np.float64))
    noise = 1.4826 * np.median(np.abs(d - np.median(d))) + 1e-12
    peaks, _ = signal.find_peaks(d, height=min_snr * noise, distance=int(0.5 * fs))
    if peaks.size == 0:
        return np.zeros(0)
    # one PPS per second: discard weaker peaks (e.g. noise bursts) far below the typical edge
    peaks = peaks[d[peaks] > 0.3 * np.median(d[peaks])]
    w = max(2, int(round(rise_s * fs)))
    edges = []
    for k in peaks:
        lo, hi = k - 4 * w, k + 2 * w
        if lo < 0 or hi >= x.size:
            continue
        base = np.median(x[lo:k - w])
        top = x[k:hi].max()
        level = 0.5 * (base + top)
        seg = x[k - w:hi]
        above = np.flatnonzero(seg >= level)
        if above.size == 0 or above[0] == 0:
            continue
        i = k - w + above[0] - 1  # last sample below the level
        y0, y1 = x[i], x[i + 1]
        edges.append(i + (level - y0) / (y1 - y0))
    return np.asarray(edges)


def label_edges(edge_times: np.ndarray, ambiguity: float = 0.35) -> np.ndarray | None:
    """GPS second for each edge, given coarse times of the edges (seconds).

    Edges are whole GPS seconds, so the coarse clock only has to be right to
    within half a second. One integer offset is chosen for all edges; returns
    None when the coarse times sit too close to half-way between seconds to
    tell which second is which.
    """
    if edge_times.size == 0:
        return None
    frac = np.median((edge_times + 0.5) % 1.0 - 0.5)
    if abs(frac) > ambiguity:
        return None
    return np.round(edge_times - frac)
