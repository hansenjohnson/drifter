"""Time differences of arrival between pairs of drifters, by generalized cross-correlation.

Sign convention (as tdoa.analysis.sim.Scene.tdoa): pair_tdoa(a, b) estimates toa_a - toa_b, positive when
the sound reaches a later than b. The two segments must start at the same GPS time.

Methods (frequency weightings of the cross-spectrum, all restricted to the call's band with soft edges):

  cc        plain cross-correlation. Best for narrowband calls in white-ish noise; its peak is as broad
            as 1 / bandwidth, so echoes within a few ms of the direct path pull it (upcalls: ~100 Hz wide).
  phat      GCC-PHAT: every frequency weighted equally (whitened), giving the sharpest peak and the most
            resistance to reverberation, but it amplifies bins where there is only noise.
  scot      smoothed coherence transform: whitens by each channel's smoothed spectrum, a middle ground.
  envelope  correlates the band's Hilbert envelopes: ignores the waveform's phase, so it is coarse but
            tolerant of phase distortion (e.g. the inverted surface reflection).
  whiten    prewhitened by each drifter's noise spectrum, measured from a noise-only stretch (noise_a,
            noise_b; e.g. the seconds before the call). Steady tones such as a boat's engine lines, which
            otherwise correlate between drifters at arbitrary lags, become narrow notches.
  ml        whiten, then weight each frequency by its SNR, snr / (1 + snr), so noise-only frequencies count
            for nothing: a practical approximation to the Hannan-Thomson (maximum likelihood) weighting.
            Not recommended yet: the SNR comes from a single noisy periodogram, and in the benchmark it has
            more outliers than whiten, with inflated peaks, so `peak` doesn't flag them.

Benchmark (scripts/xcorr_benchmark.py, upcalls, 2026-12-09): on 2026-04-20 field noise, whiten halves
cc's outliers (0-20 dB: 15% vs 29%), and keeping estimates with peak >= 0.3 leaves 1-2% outliers while
keeping two thirds of them. In white noise it matches cc. Use whiten when a noise stretch is available.

Search is limited to |lag| <= max_lag, normally the distance between the drifters / sound speed plus a
margin for position and clock errors (max_lag_s). This is the most effective guard against false peaks.

Quality: `peak` is the normalized correlation (1 = identical up to delay and scale, by Cauchy-Schwarz for
any weighting). `psr` is the ratio of the peak to the highest other local maximum outside the main lobe;
near 1 means an ambiguous estimate. With 3+ drifters, closure() checks that tdoa_ij + tdoa_jk = tdoa_ik.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import asdict, dataclass

import numpy as np
from scipy import fft, ndimage, signal

METHODS = ("cc", "phat", "scot", "envelope", "whiten", "ml")
NEEDS_NOISE = ("whiten", "ml")


@dataclass
class TdoaEstimate:
    tdoa: float          # s, toa_a - toa_b
    peak: float          # normalized correlation at the peak, <= 1
    psr: float           # peak / highest other local maximum outside the main lobe (inf if none)
    second_tdoa: float   # s, lag of that other maximum (nan if none)
    method: str
    max_lag: float

    def as_dict(self) -> dict:
        return asdict(self)


def max_lag_s(pos_a, pos_b, sound_speed: float = 1500.0, margin_s: float = 0.01) -> float:
    """Largest physically possible |TDOA| between two drifters, plus a margin (position/clock errors)."""
    return math.dist(pos_a[:2], pos_b[:2]) / sound_speed + margin_s


def band_window(f: np.ndarray, band: tuple[float, float] | None, edge: float = 0.15) -> np.ndarray:
    """1 inside the band, raised-cosine edges of edge * bandwidth outside it (fewer sidelobes than a brick wall)."""
    if band is None:
        return np.ones(f.size)
    lo, hi = band
    w = edge * (hi - lo)
    out = np.zeros(f.size)
    out[(f >= lo) & (f <= hi)] = 1.0
    low = (f > lo - w) & (f < lo)
    out[low] = 0.5 - 0.5 * np.cos(np.pi * (f[low] - (lo - w)) / w)
    high = (f > hi) & (f < hi + w)
    out[high] = 0.5 + 0.5 * np.cos(np.pi * (f[high] - hi) / w)
    return out


def noise_psd(x: np.ndarray, fs: float, nperseg: int, taper: float = 0.1) -> tuple[np.ndarray, np.ndarray]:
    """One-sided noise PSD by Welch, with the same window as the segments being correlated (nperseg samples,
    Tukey taper), so a steady tone spreads over the same bins in both and is notched out cleanly.
    75% overlap, and the median over pieces, so a knock in the noise stretch doesn't inflate it."""
    x = np.asarray(x, dtype=np.float64)
    nper = min(nperseg, x.size)
    return signal.welch(x - x.mean(), fs, window=signal.windows.tukey(nper, taper), nperseg=nper,
                        noverlap=(3 * nper) // 4, average="median")


def _smooth(p: np.ndarray, bins: int) -> np.ndarray:
    return ndimage.uniform_filter1d(p, max(1, bins), mode="nearest") if bins > 1 else p


def _envelope(x: np.ndarray, fs: float, band: tuple[float, float] | None) -> np.ndarray:
    if band is not None:
        sos = signal.butter(4, [max(band[0], 1.0), min(band[1], 0.45 * fs)], btype="bandpass", fs=fs, output="sos")
        x = signal.sosfiltfilt(sos, x)
    e = np.abs(signal.hilbert(x))
    return e - e.mean()


def correlation(a: np.ndarray, b: np.ndarray, fs: float, max_lag: float, band: tuple[float, float] | None = None,
                method: str = "cc", smooth_hz: float = 10.0, noise_a: np.ndarray | None = None,
                noise_b: np.ndarray | None = None, taper: float = 0.1) -> tuple[np.ndarray, np.ndarray]:
    """(lags in samples, normalized correlation) for |lag| <= max_lag. Peak at +k when a lags b by k samples.

    noise_a / noise_b: noise-only stretches from the same drifters, needed by the whiten and ml methods; at
    least as long as the segments, preferably twice (more pieces to take the median over).
    taper: fraction of each segment tapered (Tukey window), half at each end; keep the call away from the ends."""
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}; choose from {', '.join(METHODS)}")
    if method in NEEDS_NOISE and (noise_a is None or noise_b is None):
        raise ValueError(f"method {method!r} needs a noise-only stretch from each drifter (noise_a, noise_b)")
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    if method == "envelope":
        a, b = _envelope(a, fs, band), _envelope(b, fs, band)
        band = None
    # taper the ends so steady tones don't leak across the spectrum (they'd escape the noise notches)
    wa, wb = signal.windows.tukey(a.size, taper), signal.windows.tukey(b.size, taper)
    a = (a - a.mean()) * wa
    b = (b - b.mean()) * wb
    nfft = fft.next_fast_len(a.size + b.size)
    A = fft.rfft(a, nfft)
    B = fft.rfft(b, nfft)
    f = fft.rfftfreq(nfft, 1 / fs)
    W = band_window(f, band)
    Paa, Pbb = np.abs(A) ** 2, np.abs(B) ** 2
    if method == "phat":
        W = W / (np.abs(A * np.conj(B)) + 1e-30)
    elif method == "scot":
        bins = int(round(smooth_hz / (f[1] - f[0])))
        W = W / np.sqrt(np.maximum(_smooth(Paa, bins) * _smooth(Pbb, bins), 0) + 1e-30)
    elif method in NEEDS_NOISE:
        fa, Na = noise_psd(noise_a, fs, wa.size, taper)
        fb, Nb = noise_psd(noise_b, fs, wb.size, taper)
        Na, Nb = np.interp(f, fa, Na), np.interp(f, fb, Nb)
        tiny = 1e-12 * max(Na.max(), Nb.max(), 1e-300)
        Na, Nb = Na + tiny, Nb + tiny
        W = W / np.sqrt(Na * Nb)
        if method == "ml":
            bins = int(round(smooth_hz / (f[1] - f[0])))
            # periodogram as a PSD, comparable with the Welch noise estimate
            Sa = np.clip(_smooth(Paa, bins) * 2 / (fs * np.sum(wa ** 2)) - Na, 0, None)
            Sb = np.clip(_smooth(Pbb, bins) * 2 / (fs * np.sum(wb ** 2)) - Nb, 0, None)
            snr = np.sqrt(Sa * Sb / (Na * Nb))
            W = W * snr / (1 + snr)
    r = fft.irfft(A * np.conj(B) * W, nfft)
    norm = math.sqrt(max(fft.irfft(Paa * W, nfft)[0], 1e-300) * max(fft.irfft(Pbb * W, nfft)[0], 1e-300))
    m = min(int(math.ceil(max_lag * fs)), nfft // 2 - 1)
    c = np.concatenate([r[nfft - m:], r[:m + 1]]) / norm
    return np.arange(-m, m + 1), c


def _parabolic(c: np.ndarray, i: int) -> float:
    if 0 < i < c.size - 1:
        y0, y1, y2 = c[i - 1], c[i], c[i + 1]
        d = y0 - 2 * y1 + y2
        if d < 0:
            return float(np.clip(0.5 * (y0 - y2) / d, -0.5, 0.5))
    return 0.0


def _main_lobe(c: np.ndarray, i: int) -> tuple[int, int]:
    """Indices [lo, hi] of the peak's main lobe: out to the first local minimum on each side."""
    lo = i
    while lo > 0 and c[lo - 1] <= c[lo]:
        lo -= 1
    hi = i
    while hi < c.size - 1 and c[hi + 1] <= c[hi]:
        hi += 1
    return lo, hi


@dataclass
class PairCorrelation:
    """A pair's correlation over the allowed lags, kept so peaks can be chosen jointly across pairs."""
    tdoa_s: np.ndarray   # the full TDOA (offset + lag) at each point of c
    c: np.ndarray        # normalized correlation
    valid: np.ndarray    # |TDOA| <= max_lag
    fs: float
    method: str
    max_lag: float

    def _refined(self, i: int) -> float:
        return float(self.tdoa_s[i] + _parabolic(self.c, i) / self.fs)

    def best_index(self) -> int:
        return int(np.argmax(np.where(self.valid, self.c, -np.inf)))

    def peaks(self, k: int = 5) -> list[tuple[float, float]]:
        """The k highest local maxima within the lag limit, as (tdoa, height), highest first."""
        p, _ = signal.find_peaks(self.c)
        p = p[self.valid[p]]
        if not p.size:
            p = np.array([self.best_index()])
        p = p[np.argsort(self.c[p])[::-1][:k]]
        return [(self._refined(int(i)), float(self.c[i])) for i in p]

    def value(self, tdoa: float) -> float:
        """Correlation at any TDOA (linear interpolation); -1 outside the lag limit."""
        if abs(tdoa) > self.max_lag or not self.tdoa_s[0] <= tdoa <= self.tdoa_s[-1]:
            return -1.0
        return float(np.interp(tdoa, self.tdoa_s, self.c))

    def index_near(self, tdoa: float) -> int:
        """The local maximum reached by climbing from the sample nearest to tdoa."""
        i = int(np.clip(np.searchsorted(self.tdoa_s, tdoa), 0, self.c.size - 1))
        if i > 0 and abs(self.tdoa_s[i - 1] - tdoa) < abs(self.tdoa_s[i] - tdoa):
            i -= 1
        while True:
            nbrs = [j for j in (i - 1, i + 1) if 0 <= j < self.c.size and self.valid[j] and self.c[j] > self.c[i]]
            if not nbrs:
                return i
            i = max(nbrs, key=lambda j: self.c[j])

    def estimate(self, i: int | None = None) -> TdoaEstimate:
        """The TDOA at peak index i (default: the highest), with PSR against the best peak outside its lobe."""
        c = self.c
        i = self.best_index() if i is None else i
        lo, hi = _main_lobe(c, i)
        peaks, _ = signal.find_peaks(c)
        others = peaks[((peaks < lo) | (peaks > hi)) & self.valid[peaks]]
        if others.size:
            j = int(others[np.argmax(c[others])])
            second, psr = float(self.tdoa_s[j]), float(c[i] / c[j]) if c[j] > 0 else math.inf
        else:
            second, psr = math.nan, math.inf
        return TdoaEstimate(self._refined(i), float(c[i]), psr, second, self.method, float(self.max_lag))


def pair_correlation(a: np.ndarray, b: np.ndarray, fs: float, max_lag: float,
                     band: tuple[float, float] | None = None, method: str = "cc", offset: float = 0.0,
                     search: float | None = None, **kw) -> PairCorrelation:
    """The correlation behind pair_tdoa (same arguments), for choosing among its peaks."""
    if search is None:
        search = max_lag + abs(offset)
    lags, c = correlation(a, b, fs, search, band, method, **kw)
    t = offset + lags / fs
    valid = np.abs(t) <= max_lag
    if not valid.any():
        raise ValueError(f"no lag within {search} s of the offset {offset} s satisfies |TDOA| <= {max_lag} s")
    return PairCorrelation(t, c, valid, fs, method, float(max_lag))


def pair_tdoa(a: np.ndarray, b: np.ndarray, fs: float, max_lag: float, band: tuple[float, float] | None = None,
              method: str = "cc", offset: float = 0.0, search: float | None = None, **kw) -> TdoaEstimate:
    """Estimate toa_a - toa_b from two segments containing the same sound: the highest correlation peak.

    offset: start time of segment a minus that of segment b (0: equally timed segments). With windows cut
    around each drifter's own detector onset, offset is the onset difference and the correlation only has
    to find the residual lag: search limits it to |lag| <= search (default: whatever max_lag allows). The
    result is always the full TDOA, offset + lag, and |TDOA| <= max_lag."""
    return pair_correlation(a, b, fs, max_lag, band, method, offset, search, **kw).estimate()


def joint_tdoas(corrs: dict[tuple[str, str], PairCorrelation], k: int = 5
                ) -> tuple[dict[tuple[str, str], TdoaEstimate], float]:
    """Choose every pair's peak jointly, so the TDOAs fit one set of arrival times.

    Narrowband calls (upcalls, moans) correlate with fringes one cycle apart, and the highest fringe is often
    the wrong one (a cycle slip). Instead of taking each pair's highest peak, this searches arrival times
    tau (one per drifter, relative to a reference drifter): candidates come from the k highest peaks of the
    pairs with the reference, every drifter is tried as the reference, and each candidate set is scored by
    the sum over all pairs of the correlation at tau_i - tau_j (the steered response). Each pair's TDOA is
    then the peak nearest to the best set's tau_i - tau_j, so the result still sits on real correlation
    peaks and its closures stay a (weaker) check.

    With two drifters this is just the highest peak. Note what it can't fix: if one drifter's whole set of
    pairs agrees on the wrong fringe, the triplets close anyway. Returns ({pair: estimate}, score / n pairs).
    corrs: {(i, j): pair_correlation(...)} for every pair i < j, with tdoa = toa_i - toa_j."""
    names = list(dict.fromkeys(n for p in corrs for n in p))
    if len(names) < 3:
        return {p: c.estimate() for p, c in corrs.items()}, float(np.mean([c.c[c.best_index()] for c in corrs.values()]))

    def pair(i, j):  # (corr, sign) with tdoa_ij = sign * corr's tdoa
        return (corrs[(i, j)], 1.0) if (i, j) in corrs else (corrs[(j, i)], -1.0)

    def score(tau: dict[str, float]) -> float:
        return sum(c.value(tau[i] - tau[j]) for (i, j), c in corrs.items())

    best, best_tau = -np.inf, None
    for ref in names:
        others = [n for n in names if n != ref]
        cands = []
        for j in others:
            c, sgn = pair(ref, j)  # tdoa_ref,j = tau_ref - tau_j = -tau_j
            cands.append([-sgn * t for t, _ in c.peaks(k)])
        for combo in itertools.product(*cands):
            tau = {ref: 0.0, **dict(zip(others, combo))}
            s = score(tau)
            if s > best:
                best, best_tau = s, tau
    out = {}
    for (i, j), c in corrs.items():
        out[(i, j)] = c.estimate(c.index_near(best_tau[i] - best_tau[j]))
    return out, float(best / len(corrs))


def segment(x: np.ndarray, fs: float, x_t0: float, t0: float, t1: float) -> np.ndarray:
    """Samples of x (whose sample 0 is at time x_t0) between times t0 and t1, zero-padded where x has none."""
    i0 = int(round((t0 - x_t0) * fs))
    n = int(round((t1 - t0) * fs))
    out = np.zeros(n)
    a, b = max(i0, 0), min(i0 + n, x.size)
    if b > a:
        out[a - i0:b - i0] = x[a:b]
    return out


def all_pairs(segments: dict[str, np.ndarray], fs: float, positions: dict[str, tuple] | None = None,
              band: tuple[float, float] | None = None, method: str = "cc", sound_speed: float = 1500.0,
              margin_s: float = 0.01, max_lag: float | None = None, noise: dict[str, np.ndarray] | None = None,
              starts: dict[str, float] | None = None, search: float | None = None,
              **kw) -> dict[tuple[str, str], TdoaEstimate]:
    """pair_tdoa for every pair (i < j in the given order) of segments.

    The lag limit comes from the reported positions (max_lag_s) unless max_lag is given. noise: a noise-only
    stretch per drifter, for the whiten and ml methods. starts: each segment's start time, when they are cut
    around each drifter's own onset rather than equally timed; search then limits the residual lag."""
    names = list(segments)
    out = {}
    for ii, i in enumerate(names):
        for j in names[ii + 1:]:
            ml = max_lag if max_lag is not None else max_lag_s(positions[i], positions[j], sound_speed, margin_s)
            nk = {"noise_a": noise[i], "noise_b": noise[j]} if noise is not None else {}
            off = starts[i] - starts[j] if starts is not None else 0.0
            out[(i, j)] = pair_tdoa(segments[i], segments[j], fs, ml, band, method, offset=off, search=search,
                                    **nk, **kw)
    return out


def closure(est: dict[tuple[str, str], TdoaEstimate]) -> dict[tuple[str, str, str], float]:
    """For every triplet i<j<k: tdoa_ij + tdoa_jk - tdoa_ik (s). Zero when the three estimates agree."""
    names = list(dict.fromkeys(n for p in est for n in p))
    out = {}
    for a in range(len(names)):
        for b in range(a + 1, len(names)):
            for c in range(b + 1, len(names)):
                i, j, k = names[a], names[b], names[c]
                out[(i, j, k)] = est[(i, j)].tdoa + est[(j, k)].tdoa - est[(i, k)].tdoa
    return out
