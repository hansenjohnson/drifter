"""Detectors for right whale upcalls and other distinct sounds in single-channel audio.

Detections are reported as sample indices into the input signal (at its original
sample rate), so they stay valid whatever clock model is later used to turn
samples into absolute time.

Two detectors are provided:

  detect_upcalls     spectrogram correlation (Mellinger & Clark 2000) against a
                     bank of upsweep kernels. Each kernel column is zero mean
                     across frequency, so broadband knocks and clicks score ~0.
  detect_transients  band-limited energy above an adaptive noise floor, with
                     onsets refined at the full sample rate.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np
from scipy import ndimage, signal


@dataclass
class Detection:
    kind: str
    start: int        # first sample of the event
    end: int          # last sample of the event
    peak: int         # sample of maximum energy / detector response
    onset: int        # refined arrival sample (first rise out of the noise before the peak)
    f_low: float      # Hz
    f_high: float     # Hz
    score: float      # detector statistic (kernel score for upcalls, peak SNR for transients)
    snr_db: float     # peak level above the local noise floor

    def as_dict(self) -> dict:
        return asdict(self)


# --- shared helpers ----------------------------------------------------------

def spectrogram_db(x: np.ndarray, fs: float, nperseg: int, hop: int,
                   fmin: float, fmax: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Hann-window PSD spectrogram in dB limited to [fmin, fmax]. Times are frame centres in seconds."""
    f, t, S = signal.spectrogram(x, fs, window="hann", nperseg=nperseg, noverlap=nperseg - hop,
                                 detrend=False, mode="psd")
    keep = (f >= fmin) & (f <= fmax)
    return f[keep], t, 10 * np.log10(S[keep] + 1e-20)


def whiten(S_db: np.ndarray, clip_db: float) -> np.ndarray:
    """Remove each frequency row's median (stationary noise and tones) and clip to [0, clip_db]."""
    return np.clip(S_db - np.median(S_db, axis=1, keepdims=True), 0.0, clip_db)


def onset_refine(x: np.ndarray, fs: float, lo: int, peak: int, band: tuple[float, float],
                 rise_db: float = 6.0, peak_db: float = -20.0, smooth_s: float = 0.5e-3,
                 quiet_s: float = 2e-3) -> int:
    """Refine an arrival time to the full sample rate.

    Band-passes x[lo:peak], takes a smoothed amplitude envelope and returns the
    first sample of the final rise into the peak: the last sample before the
    peak at which the envelope was below both rise_db above the noise at the
    start of the window and peak_db relative to the peak, for at least quiet_s
    (so brief dips inside the event do not trigger late).

    The filter is causal, so no energy leaks ahead of the true arrival; its
    small group delay is the same on every unit and cancels in a TDOA.
    """
    lo = max(0, lo)
    if peak - lo < 16:
        return peak
    nyq = fs / 2
    f1, f2 = max(band[0], 1.0), min(band[1], 0.95 * nyq)
    if f2 <= f1:
        return peak
    sos = signal.butter(4, [f1, f2], "bandpass", fs=fs, output="sos")
    y = signal.sosfilt(sos, x[lo:peak + 1])
    n = max(1, int(smooth_s * fs))
    env = np.sqrt(np.convolve(y * y, np.ones(n) / n, mode="full")[: len(y)])[: peak - lo + 1]
    noise = np.median(env[: max(n, len(env) // 4)])
    level = max(noise * 10 ** (rise_db / 20), env.max() * 10 ** (peak_db / 20))
    quiet = [(a, b) for a, b in _runs(env < level) if b - a >= quiet_s * fs or a == 0]
    return lo + int(quiet[-1][1]) if quiet else lo


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """[start, stop) index pairs of True runs."""
    d = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))


# --- upcall detector ---------------------------------------------------------

@dataclass(frozen=True)
class UpsweepKernel:
    f0: float          # start frequency (Hz)
    f1: float          # end frequency (Hz)
    duration: float    # seconds
    bandwidth: float = 15.0  # width of the ridge (Hz, Gaussian sigma)


# Typical NARW upcalls sweep from ~50-100 Hz up to ~150-250 Hz over ~0.5-1.5 s.
DEFAULT_KERNELS = (
    UpsweepKernel(70, 140, 0.6),
    UpsweepKernel(90, 180, 0.9),
    UpsweepKernel(100, 220, 1.0),
    UpsweepKernel(120, 300, 1.2),
)


@dataclass
class UpcallParams:
    decimate: int = 20            # 44100 -> 2205 Hz
    nperseg: int = 256            # ~116 ms window, ~8.6 Hz bins at 2205 Hz
    hop: int = 32                 # ~14.5 ms
    fmin: float = 30.0
    fmax: float = 450.0
    kernels: tuple[UpsweepKernel, ...] = DEFAULT_KERNELS
    clip_db: float = 20.0
    threshold: float = 4.5        # kernel score (roughly dB of ridge above surroundings)
    min_separation_s: float = 1.0
    trace_db: float = 6.0         # (smoothed) level needed to extend the contour while tracing
    max_jump_hz: float = 10.0     # max contour frequency rise between frames while tracing
    max_drop_hz: float = 5.0      # max contour frequency fall between frames while tracing
    max_gap_frames: int = 2       # frames below trace_db tolerated while tracing
    max_duration_s: float = 3.0
    min_sweep_hz: float = 30.0    # fitted rise over the contour; rejects flat tones
    min_r2: float = 0.6           # linear-fit R^2 of the contour; rejects flat tones with a hook
    min_duration_s: float = 0.3


def upsweep_kernel(k: UpsweepKernel, f: np.ndarray, hop_s: float) -> np.ndarray:
    """Mexican-hat ridge along a linear upsweep; each column (time frame) is zero mean."""
    nt = max(2, int(round(k.duration / hop_s)))
    fc = np.linspace(k.f0, k.f1, nt)
    d = (f[:, None] - fc[None, :]) / k.bandwidth
    K = (1 - d * d) * np.exp(-0.5 * d * d)
    K -= K.mean(axis=0, keepdims=True)
    return K / K.clip(min=0).sum()


def upcall_scores(Sw: np.ndarray, f: np.ndarray, hop_s: float,
                  kernels: tuple[UpsweepKernel, ...]) -> tuple[np.ndarray, np.ndarray, list[np.ndarray]]:
    """Kernel score per frame (aligned to the kernel's first frame) for each kernel.

    Returns (best score per frame, index of best kernel per frame, list of kernels).
    """
    T = Sw.shape[1]
    Ks = [upsweep_kernel(k, f, hop_s) for k in kernels]
    scores = np.full((len(Ks), T), -np.inf)
    for i, K in enumerate(Ks):
        if K.shape[1] > T:
            continue
        s = signal.fftconvolve(Sw, K[::-1, ::-1], mode="valid")[0]
        scores[i, : s.size] = s
    best = scores.argmax(axis=0)
    return scores[best, np.arange(T)], best, Ks


def detect_upcalls(x: np.ndarray, fs: float, p: UpcallParams | None = None) -> list[Detection]:
    p = p or UpcallParams()
    y = signal.resample_poly(x, 1, p.decimate) if p.decimate > 1 else x
    fs_d = fs / p.decimate
    hop_s = p.hop / fs_d
    f, t, S = spectrogram_db(y, fs_d, p.nperseg, p.hop, p.fmin, p.fmax)
    if S.shape[1] < 2:
        return []
    Sw = whiten(S, p.clip_db)
    score, best, Ks = upcall_scores(Sw, f, hop_s, p.kernels)

    peaks, _ = signal.find_peaks(np.nan_to_num(score, neginf=-1e9), height=p.threshold,
                                 distance=max(1, int(p.min_separation_s / hop_s)))
    Sm = ndimage.uniform_filter(Sw, size=3)
    out = []
    for i in peaks:
        k = p.kernels[best[i]]
        nt = Ks[best[i]].shape[1]
        j = np.arange(i, min(i + nt, Sw.shape[1]))
        # seed: strongest bin within 2 bandwidths of the kernel line in each frame
        fc = np.linspace(k.f0, k.f1, nt)[: j.size]
        rows = np.abs(f[:, None] - fc[None, :]) <= 2 * k.bandwidth
        vals = np.where(rows, Sm[:, j], -np.inf)
        r = vals.argmax(axis=0)
        c = int(np.argmax(vals[r, np.arange(j.size)]))
        if vals[r[c], c] < p.trace_db:
            continue
        cj, cr = trace_contour(Sm, j[c], r[c], f, hop_s, p)
        lv = Sw[cr, cj]
        fr, ts = f[cr], t[cj]
        dur = ts[-1] - ts[0] + hop_s
        if dur < p.min_duration_s or dur > p.max_duration_s:
            continue
        if ts.size < 3:
            continue
        slope, icept = np.polyfit(ts, fr, 1)
        r2 = 1 - np.var(fr - (slope * ts + icept)) / max(np.var(fr), 1e-12)
        if slope * (ts[-1] - ts[0]) < p.min_sweep_hz or r2 < p.min_r2:
            continue
        start, end = int(round((ts[0] - hop_s / 2) * fs)), int(round((ts[-1] + hop_s / 2) * fs))
        peak = int(round(ts[np.argmax(lv)] * fs))
        f_low, f_high = float(fr.min()), float(fr.max())
        onset = onset_refine(x, fs, start - int(0.25 * fs), peak, (f_low - 20, f_high + 20))
        out.append(Detection("upcall", start, end, peak, onset, f_low, f_high,
                             float(score[i]), float(lv.mean())))
    return _dedupe(out)


def trace_contour(S: np.ndarray, col: int, row: int, f: np.ndarray, hop_s: float,
                  p: UpcallParams) -> tuple[np.ndarray, np.ndarray]:
    """Follow a ridge forwards and backwards in time from a seed bin, taking the strongest nearby bin."""
    df = f[1] - f[0]
    up, down = max(1, int(round(p.max_jump_hz / df))), int(round(p.max_drop_hz / df))
    max_len = int(p.max_duration_s / hop_s) + 1
    path = {col: row}
    for step in (1, -1):
        j, r, gap = col, row, 0
        while 0 <= j + step < S.shape[1] and gap <= p.max_gap_frames and len(path) < max_len:
            j += step
            # going forward in time an upcall rises; going backward it falls
            below, above = (down, up) if step > 0 else (up, down)
            lo, hi = max(0, r - below), min(S.shape[0], r + above + 1)
            rr = lo + int(np.argmax(S[lo:hi, j]))
            if S[rr, j] >= p.trace_db:
                path[j], r, gap = rr, rr, 0
            else:
                gap += 1
    js = np.array(sorted(path))
    full = np.arange(js[0], js[-1] + 1)
    rs = np.round(np.interp(full, js, [path[v] for v in js])).astype(int)
    return full, rs


def _dedupe(dets: list[Detection]) -> list[Detection]:
    """Drop detections whose extent overlaps a higher-scoring one (contours of the same call)."""
    kept: list[Detection] = []
    for d in sorted(dets, key=lambda d: -d.score):
        if all(d.end < k.start or d.start > k.end for k in kept):
            kept.append(d)
    return sorted(kept, key=lambda d: d.start)


# --- transient detector ------------------------------------------------------

@dataclass
class TransientParams:
    fmin: float = 100.0
    fmax: float = 5000.0
    frame_s: float = 0.010        # energy integration window
    hop_s: float = 0.005
    floor_block_s: float = 1.0    # noise floor = rolling median of per-block low percentiles
    floor_window_s: float = 30.0
    floor_percentile: float = 20.0
    threshold_db: float = 12.0    # peak must exceed the floor by this much
    end_db: float = 6.0           # event extends while above the floor by this much
    merge_gap_s: float = 0.05
    min_duration_s: float = 0.005
    max_duration_s: float = 5.0
    onset_rise_db: float = 6.0


def band_energy_db(x: np.ndarray, fs: float, fmin: float, fmax: float,
                   frame_s: float, hop_s: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Band-pass, then mean power in sliding frames. Returns (frame centre samples, dB, filtered signal)."""
    sos = signal.butter(4, [fmin, min(fmax, 0.45 * fs)], "bandpass", fs=fs, output="sos")
    y = signal.sosfiltfilt(sos, x).astype(np.float32)
    n, h = int(round(frame_s * fs)), int(round(hop_s * fs))
    c = np.concatenate([[0.0], np.cumsum(y.astype(np.float64) ** 2)])
    starts = np.arange(0, len(y) - n + 1, h)
    p = (c[starts + n] - c[starts]) / n
    return starts + n // 2, 10 * np.log10(p + 1e-20), y


def noise_floor_db(e_db: np.ndarray, hop_s: float, p: TransientParams) -> np.ndarray:
    blk = max(1, int(round(p.floor_block_s / hop_s)))
    nb = int(np.ceil(len(e_db) / blk))
    padded = np.pad(e_db, (0, nb * blk - len(e_db)), mode="edge").reshape(nb, blk)
    lows = np.percentile(padded, p.floor_percentile, axis=1)
    w = max(1, int(round(p.floor_window_s / p.floor_block_s)))
    lows = ndimage.median_filter(lows, size=min(w, nb), mode="nearest")
    centres = (np.arange(nb) + 0.5) * blk
    return np.interp(np.arange(len(e_db)), centres, lows)


def spectral_band(seg: np.ndarray, fs: float, fmin: float, fmax: float,
                  q: tuple[float, float] = (0.1, 0.9)) -> tuple[float, float]:
    """Frequencies bounding the central 80% of a segment's energy within [fmin, fmax]."""
    if seg.size < 8:
        return fmin, fmax
    P = np.abs(np.fft.rfft(seg * np.hanning(seg.size))) ** 2
    f = np.fft.rfftfreq(seg.size, 1 / fs)
    keep = (f >= fmin) & (f <= fmax)
    if not keep.any() or P[keep].sum() <= 0:
        return fmin, fmax
    c = np.cumsum(P[keep]) / P[keep].sum()
    fk = f[keep]
    return float(fk[np.searchsorted(c, q[0])]), float(fk[min(np.searchsorted(c, q[1]), fk.size - 1)])


def detect_transients(x: np.ndarray, fs: float, p: TransientParams | None = None) -> list[Detection]:
    p = p or TransientParams()
    centres, e, y = band_energy_db(x, fs, p.fmin, p.fmax, p.frame_s, p.hop_s)
    if e.size == 0:
        return []
    snr = e - noise_floor_db(e, p.hop_s, p)

    # hysteresis: regions above end_db that reach threshold_db, with short gaps merged
    regions = _runs(snr > p.end_db)
    gap = int(round(p.merge_gap_s / p.hop_s))
    merged: list[list[int]] = []
    for a, b in regions:
        if merged and a - merged[-1][1] <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])

    half = int(round(p.frame_s * fs / 2))
    out = []
    for a, b in merged:
        seg = snr[a:b]
        if seg.max() < p.threshold_db:
            continue
        start = max(0, int(centres[a]) - half)
        end = min(len(x) - 1, int(centres[b - 1]) + half)
        dur = (end - start) / fs
        if not (p.min_duration_s <= dur <= p.max_duration_s):
            continue
        k = a + int(seg.argmax())
        # sample of max |y| within the peak frame
        lo, hi = max(0, int(centres[k]) - half), min(len(y), int(centres[k]) + half)
        peak = lo + int(np.argmax(np.abs(y[lo:hi])))
        f_low, f_high = spectral_band(y[start:min(end, start + int(fs))], fs, p.fmin, p.fmax)
        onset = onset_refine(x, fs, start - int(p.frame_s * fs * 4), peak,
                             (p.fmin, p.fmax), p.onset_rise_db)
        out.append(Detection("transient", start, end, peak, onset, f_low, f_high,
                             float(seg.max()), float(seg.max())))
    return out


DETECTORS = {"upcall": detect_upcalls, "transient": detect_transients}
