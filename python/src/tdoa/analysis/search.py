"""Find a selected sound on the other drifters: "where else was this heard, and how much later?"

A selection is a box on one drifter's spectrogram: a unit, a GPS-time span and a frequency band. find()
takes that stretch of the unit's audio as a template and slides it along every other drifter's audio, over
the lags the geometry allows (see Settings and lag_limit): |delay| <= distance / the slowest plausible sound
speed + both clocks' uncertainties + a margin for GPS position errors. Each drifter's best match is its
delay (arrival there minus arrival at the selected drifter: draw the selection shifted by it to show where
the sound is), its peak (normalized correlation, 1 = identical up to scale) and its PSR (peak over the best
peak outside the main lobe: near 1 means another lag fits almost as well).

Before correlating, each drifter's audio is filtered to the band and, by default ("whiten"), divided by its
own noise spectrum, so steady tones (a boat's engine lines) that every drifter hears at once can't make a
match. "band" only band-passes; "envelope" correlates the band's Hilbert envelopes, coarse but tolerant of
phase changes. The noise spectrum comes from a gap-free stretch just before the audio being filtered,
stepping back past gaps (mtime-timed files leave some at file boundaries) up to NOISE_MAX_BACK_S; failing
that, from the drifter's own search stretch, whose median spectrum one call barely moves. Every drifter must
be filtered like the template: correlating a whitened template with unwhitened audio is meaningless (where
one has its energy, the other has had it removed), so a drifter with no noise at all is reported as "no
noise stretch", and a template that can't be whitened makes the whole search fall back to "band".

"onset" doesn't correlate at all, for impulsive sounds (a knock, a struck pipe, a gunshot): see _find_onsets.
A sharp impulse's first arrival is better defined than any correlation peak of its ringing, which differs from
drifter to drifter; on the 2026-12-17 pipe strikes, onsets located every strike inside the array to 1-3 m,
where the whitened search fixed about half of them.

How likely is the peak by chance? The template is also slid along each drifter's audio at lags too large to
be the same sound (beyond max_lag + the selection's length, out to at least NULL_SPAN_S on each side), split
into blocks as wide as the search. Each block's highest peak is what unrelated audio, with this drifter's
real noise, tones and knocks, gives over a search's worth of lags: `chance` is their median, `beaten` the
share of blocks that reached the match's peak. (A repeated sound, a call bout or a train of knocks, can land
in a block too, which only makes chance more cautious.) When no block has enough audio, chance comes from
white noise instead: a T-second template in a B-Hz band correlates with noise with a spread of about
1 / sqrt(2 B T), over about 2 B max_lag independent lags (chance_peak). grade() rates a match against chance
and its PSR.

With 3+ drifters found, each pair of them is correlated too (the first one's matched stretch as the
template), peaks are chosen jointly (xcorr.joint_tdoas: the delays must fit one set of arrival times, which
fixes most cycle slips on narrowband calls) and every triplet's closure is reported.

Settings (filtering method, sound speed and its tolerance, ...) are one serializable object, so the base
station can keep an on-site sound speed measurement and send it with every search.

Where the audio comes from is an AudioSource: SessionSource reads the recordings offline; the base station
will provide one over its live streams. Results are plain data, with as_dict() for a JSON API:

    from tdoa.analysis import io, search, session
    src = search.SessionSource(session.Session(io.scan("~/Documents/2026-04-20")))
    res = search.find(src, search.Selection("2", t0, t0 + 1.2, 50, 300),
                      search.Settings(sound_speed=1487, sound_speed_tol=5))   # measured on site
    for m in res.matches.values():
        print(m.unit, m.status, m.delay_s, m.peak, m.grade)

    uv run tdoa-find ~/Documents/2026-04-20 --unit 2 --start "2026-04-20 18:01:02.5" --length 1.2 --band 50-300
"""

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from typing import TYPE_CHECKING, Protocol

import numpy as np
from scipy import fft, signal

from . import extract, xcorr
from .session import distance_m

if TYPE_CHECKING:
    from .session import Session

SOUND_SPEED = 1500.0        # m/s: nominal, when nothing was measured on site
SOUND_SPEED_TOL = 60.0      # m/s, ±: covers 1440-1560 m/s, i.e. near-freezing to warm salty water
SOUND_SPEED_RANGE = (1300.0, 1700.0)  # what a setting may be (seawater and fresh water are ~1400-1600 m/s)
MAX_SPACING_M = 2000.0      # distance assumed when a drifter's position is unknown
DEFAULT_UNCERTAINTY_S = 0.05  # clock uncertainty assumed when the source doesn't say (mtime-timed files)
LAG_MARGIN_S = 0.01         # GPS position errors (a few m each) and rounding; not scaled with distance
MIN_COVERAGE = 0.8          # share of real audio needed: in the selection, and under the template at a lag
MIN_SELECTION_S = 0.02
MAX_SELECTION_S = 30.0
NOISE_GUARD_S = 0.25        # gap between the noise stretch and the audio it whitens
NOISE_MAX_BACK_S = 30.0     # how far back to look for a gap-free noise stretch
OWN_NOISE_FACTOR = 4.0      # the search stretch can serve as noise if it holds this many templates of audio
METHODS = ("whiten", "band", "envelope", "onset")
NULL_SPAN_S = 1.0           # at least this much of unrelated lags on each side, for chance
NULL_MAX_BLOCKS = 10        # per side
GOOD_RATIO, FAIR_RATIO = 1.6, 1.25  # peak / chance for "good" and "fair"
GOOD_PSR = 1.2


@dataclass(frozen=True)
class Settings:
    """How to search. Plain values, so the base station can store them and take them from its web UI.

    sound_speed, sound_speed_tol: the speed of sound (m/s) and how far off it may be (±m/s). Only the slowest
    plausible speed, sound_speed - sound_speed_tol, matters to the search: it gives the longest possible
    delay between two drifters (lag_limit). Measured on site (e.g. from a CTD cast, or by timing a test call
    from a known position), the tolerance can come down to a few m/s.
    max_spacing_m: the distance assumed between two drifters when either position is unknown.
    max_lag_s: search |delay| <= this on every unit instead of the geometry's limit (for clocks known to be
    worse than they claim). joint: with 3+ units found, choose their delays jointly (see module doc)."""
    method: str = "whiten"
    sound_speed: float = SOUND_SPEED
    sound_speed_tol: float = SOUND_SPEED_TOL
    max_spacing_m: float = MAX_SPACING_M
    max_lag_s: float | None = None
    joint: bool = True

    def __post_init__(self):
        lo, hi = SOUND_SPEED_RANGE
        if self.method not in METHODS:
            raise ValueError(f"unknown method {self.method!r}; choose from {', '.join(METHODS)}")
        if not lo <= self.sound_speed <= hi:
            raise ValueError(f"sound speed must be {lo:.0f}-{hi:.0f} m/s, not {self.sound_speed:g}")
        if not 0 <= self.sound_speed_tol <= 200:
            raise ValueError(f"sound speed tolerance must be 0-200 m/s, not {self.sound_speed_tol:g}")
        if not self.max_spacing_m > 0:
            raise ValueError(f"max spacing must be positive, not {self.max_spacing_m:g}")
        if self.max_lag_s is not None and not 0 < self.max_lag_s <= 30:
            raise ValueError(f"max lag must be 0-30 s, not {self.max_lag_s:g}")

    @property
    def slowest_sound_speed(self) -> float:
        return self.sound_speed - self.sound_speed_tol

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict, base: "Settings | None" = None) -> "Settings":
        """Settings from JSON-like values: the given keys over base (default: the defaults). Raises
        ValueError on an unknown key or a bad value."""
        base = base or cls()
        names = {f.name: f for f in dataclasses.fields(cls)}
        unknown = set(d) - set(names)
        if unknown:
            raise ValueError(f"unknown setting(s) {', '.join(sorted(unknown))}; known: {', '.join(names)}")
        out = {}
        try:
            for k, v in d.items():
                if k == "method":
                    out[k] = str(v)
                elif k == "joint":
                    out[k] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
                elif k == "max_lag_s":
                    out[k] = None if v is None or v == "" else float(v)
                else:
                    out[k] = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"bad value for {k}: {v!r}") from None
        return dataclasses.replace(base, **out)


def lag_limit(distance: float, unc_a: float, unc_b: float, settings: Settings) -> float:
    """Longest possible |delay| of one sound between two drifters distance metres apart: the sound can't
    cover more than their distance between reaching one and the other (triangle inequality), at the slowest
    plausible sound speed, plus both clocks' uncertainties and LAG_MARGIN_S. Unknown distance (nan):
    settings.max_spacing_m. settings.max_lag_s, when set, overrides all of it."""
    if settings.max_lag_s is not None:
        return settings.max_lag_s
    d = distance if math.isfinite(distance) else settings.max_spacing_m
    return d / settings.slowest_sound_speed + unc_a + unc_b + LAG_MARGIN_S


@dataclass
class Selection:
    unit: str
    t0: float        # GPS time, s
    t1: float
    f_low: float     # Hz
    f_high: float

    @property
    def duration(self) -> float:
        return self.t1 - self.t0

    @property
    def band(self) -> tuple[float, float]:
        return self.f_low, self.f_high

    def as_dict(self) -> dict:
        return {"unit": self.unit, "t0": self.t0, "t1": self.t1, "f_low": self.f_low, "f_high": self.f_high}


@dataclass
class Clip:
    """A stretch of one drifter's audio on a regular grid: sample i is at GPS time t0 + i / fs."""
    x: np.ndarray
    fs: float
    t0: float
    valid: np.ndarray                 # True where there is real audio (gaps are zero-filled)
    clock: str = ""                   # what times it, e.g. "pps-audio" or "mtime"
    uncertainty_s: float = math.nan   # how far off that clock may be

    @property
    def t1(self) -> float:
        return self.t0 + self.x.size / self.fs

    @property
    def coverage(self) -> float:
        return float(self.valid.mean()) if self.valid.size else 0.0


class AudioSource(Protocol):
    def units(self) -> list[str]: ...

    def clip(self, unit: str, t0: float, t1: float) -> Clip | None:
        """The unit's audio from GPS time t0 to t1 (None if it has none there)."""

    def position(self, unit: str, t: float) -> tuple[float, float] | None:
        """(lat, lon) of the unit at GPS time t, None if unknown."""


class SessionSource:
    """Recordings on disk, through a Session (its clocks; its display offsets are ignored)."""

    def __init__(self, session: "Session"):
        self.session = session

    def units(self) -> list[str]:
        return self.session.units

    def clip(self, unit: str, t0: float, t1: float) -> Clip | None:
        x, fs, info = extract.segment(self.session, unit, t0, t1, snap_to_samples=True)
        if not x.size or not fs:
            return None
        valid = np.ones(x.size, dtype=bool)
        for a, b in info.gaps:
            valid[max(0, int(round((a - info.t0) * fs))):int(round((b - info.t0) * fs))] = False
        return Clip(x.astype(np.float64), fs, info.t0, valid, ";".join(info.methods), info.uncertainty_s)

    def position(self, unit: str, t: float) -> tuple[float, float] | None:
        return self.session.position(unit, t)


@dataclass
class Match:
    unit: str
    status: str                      # "ok", or why there is no estimate ("no audio", "gap", ...)
    delay_s: float = math.nan        # arrival here minus arrival at the selected unit
    peak: float = math.nan           # normalized correlation at the match (method "onset": impulse over noise, dB)
    psr: float = math.nan            # peak / best peak outside the main lobe (onset: / the next impulse)
    second_delay_s: float = math.nan  # that other peak's delay
    chance: float = math.nan         # typical highest peak of unrelated audio over as many lags (module doc)
    beaten: float = math.nan         # share of the unrelated blocks whose highest peak reached this peak
    null_blocks: int = 0             # how many there were (0: chance is the white-noise model's)
    grade: str = ""                  # "good", "fair" or "poor" (see grade())
    independent_delay_s: float = math.nan  # the highest peak's delay, before joint selection
    alternatives: list[tuple[float, float]] = field(default_factory=list)  # other (delay, peak), best first
    max_lag_s: float = math.nan
    distance_m: float = math.nan     # from the selected unit (nan: position unknown, MAX_SPACING_M assumed)
    clock: str = ""
    uncertainty_s: float = math.nan
    method: str = ""
    noise: str = ""                  # where the whitening noise came from: "before" or "search stretch"
    corr: xcorr.PairCorrelation | None = field(default=None, repr=False)  # tdoa_s = delay
    null_peaks: np.ndarray | None = field(default=None, repr=False)        # each unrelated block's highest peak

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_dict(self) -> dict:
        d = {k: getattr(self, k) for k in ("unit", "status", "delay_s", "peak", "psr", "second_delay_s", "chance",
                                           "beaten", "null_blocks", "grade", "independent_delay_s", "max_lag_s",
                                           "distance_m", "clock", "uncertainty_s", "method", "noise")}
        d["alternatives"] = [list(a) for a in self.alternatives]
        return {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in d.items()}


@dataclass
class SearchResult:
    selection: Selection
    status: str                                   # "ok", or why nothing was searched
    clock: str = ""                               # the selected unit's clock
    uncertainty_s: float = math.nan
    method: str = ""                              # what the selection's template was filtered with
    noise: str = ""                               # where the template's whitening noise came from
    settings: Settings = field(default_factory=Settings)
    matches: dict[str, Match] = field(default_factory=dict)
    closures: dict[tuple[str, str, str], float] = field(default_factory=dict)  # s; see find()
    joint: bool = False                           # delays were chosen jointly across 3+ drifters
    ref_onset_t: float = math.nan                 # method "onset": first arrival at the selected unit (GPS s)
    ref_peak_db: float = math.nan                 # ... and its impulse's peak over the noise, dB

    def as_dict(self) -> dict:
        unc = self.uncertainty_s if math.isfinite(self.uncertainty_s) else None
        return {"selection": self.selection.as_dict(), "status": self.status, "clock": self.clock,
                "uncertainty_s": unc, "method": self.method, "noise": self.noise, "joint": self.joint,
                "settings": self.settings.as_dict(),
                "ref_onset_t": self.ref_onset_t if math.isfinite(self.ref_onset_t) else None,
                "ref_peak_db": self.ref_peak_db if math.isfinite(self.ref_peak_db) else None,
                "matches": [m.as_dict() for m in self.matches.values()],
                "closures": [{"units": list(k), "closure_s": v} for k, v in self.closures.items()]}


def chance_peak(bandwidth_hz: float, duration_s: float, max_lag_s: float) -> float:
    """Expected highest correlation of the template with unrelated white noise over |lag| <= max_lag_s.
    In white noise the highest peak's median is 0.9-1.0 x this, its 95th percentile 1.05-1.2 x."""
    sigma = 1.0 / math.sqrt(max(1.0, 2.0 * bandwidth_hz * duration_s))
    n = max(2.0, 2.0 * bandwidth_hz * max_lag_s)
    return min(1.0, sigma * math.sqrt(2.0 * math.log(n)))


def grade(peak: float, psr: float, chance: float, beaten: float = 0.0) -> str:
    """good: well above chance and unambiguous; fair: above chance; poor: could be noise (or some unrelated
    stretch of audio matched as well)."""
    if not math.isfinite(peak) or peak < FAIR_RATIO * chance or beaten > 0:
        return "poor"
    return "good" if peak >= GOOD_RATIO * chance and psr >= GOOD_PSR else "fair"


def ncc(a: np.ndarray, b: np.ndarray, valid_b: np.ndarray | None = None,
        min_coverage: float = MIN_COVERAGE) -> tuple[np.ndarray, np.ndarray]:
    """Normalized cross-correlation of template a along b, at every lag where a fits inside b.

    c[k] = Pearson correlation of a with b[k:k + a.size], in [-1, 1]. Returns (c, ok): ok is False where
    less than min_coverage of b's samples under the template are real audio (valid_b)."""
    a = np.asarray(a, np.float64)
    b = np.asarray(b, np.float64)
    m = a.size
    n = b.size - m + 1
    if m < 2 or n < 1:
        return np.zeros(0), np.zeros(0, dtype=bool)
    a = a - a.mean()
    ea = math.sqrt(float(np.dot(a, a)))
    nfft = fft.next_fast_len(b.size + m)
    num = fft.irfft(fft.rfft(b, nfft) * np.conj(fft.rfft(a, nfft)), nfft)[:n]

    def window_sum(v):
        cs = np.concatenate([[0.0], np.cumsum(v)])
        return cs[m:] - cs[:-m]

    s1, s2 = window_sum(b), window_sum(b * b)
    var = np.maximum(s2 - s1 * s1 / m, 0.0)
    pos = var[var > 0]
    floor = 1e-6 * float(np.median(pos)) if pos.size else 1e-300
    c = num / (max(ea, 1e-300) * np.sqrt(np.maximum(var, floor)))
    ok = var > floor
    if valid_b is not None:
        ok &= window_sum(np.asarray(valid_b, np.float64)) >= min_coverage * m
    return np.clip(c, -1.0, 1.0), ok


def _prefilter(x: np.ndarray, fs: float, band: tuple[float, float], method: str,
               noise: np.ndarray | None, nperseg: int, edge_n: int) -> np.ndarray:
    """Band-pass (and whiten by the noise PSD) in the frequency domain, zero-phase; envelope if asked.
    The first and last edge_n samples are tapered and should be discarded by the caller."""
    x = np.asarray(x, np.float64)
    x = x - x.mean()
    if edge_n > 0 and x.size > 2 * edge_n:
        ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(edge_n) / edge_n)
        x = x.copy()
        x[:edge_n] *= ramp
        x[-edge_n:] *= ramp[::-1]
    nfft = fft.next_fast_len(x.size + 2 * max(edge_n, 1))
    f = fft.rfftfreq(nfft, 1 / fs)
    w = xcorr.band_window(f, band)
    if noise is not None:
        fn, pn = xcorr.noise_psd(noise, fs, nperseg)
        pn = np.interp(f, fn, pn)
        w = w / np.sqrt(pn + 1e-12 * max(float(pn.max()), 1e-300))
    y = fft.irfft(fft.rfft(x, nfft) * w, nfft)[:x.size]
    if method == "envelope":
        y = np.abs(signal.hilbert(y))
    return y


def _resample(c: Clip, fs: float) -> Clip:
    if c.fs == fs:
        return c
    r = Fraction(fs / c.fs).limit_denominator(1000)
    x = signal.resample_poly(c.x, r.numerator, r.denominator)
    idx = np.minimum((np.arange(x.size) * c.fs / fs).astype(int), c.valid.size - 1)
    return Clip(x, fs, c.t0, c.valid[idx], c.clock, c.uncertainty_s)


def _unc(c: Clip) -> float:
    return c.uncertainty_s if math.isfinite(c.uncertainty_s) else DEFAULT_UNCERTAINTY_S


@dataclass
class _Prepared:
    """One unit's filtered audio over the stretch it is searched in."""
    y: np.ndarray
    valid: np.ndarray
    t0: float
    fs: float
    method: str
    clip: Clip
    noise: str = ""


def _noise_before(source: AudioSource, unit: str, end: float, length: float, fs: float) -> np.ndarray | None:
    """A gap-free stretch of the unit's audio ending at or before end, stepping back past gaps, at most
    NOISE_MAX_BACK_S before end."""
    limit = end - NOISE_MAX_BACK_S
    while end - length >= limit:
        nc = source.clip(unit, end - length, end)
        if nc is None:
            return None  # no audio there at all: nothing earlier either, as far as we know
        if nc.coverage >= 0.999:
            return (_resample(nc, fs) if nc.fs != fs else nc).x
        bad = np.flatnonzero(~nc.valid)
        end = nc.t0 + bad[0] / nc.fs - NOISE_GUARD_S  # just before the first gap
    return None


def _noise_from(c: Clip, min_samples: int) -> np.ndarray | None:
    """The clip's real audio (gaps left out) as a noise stretch, if there is at least min_samples of it."""
    x = c.x[c.valid]
    return x if x.size >= min_samples else None


def _prepare(source: AudioSource, unit: str, t0: float, t1: float, sel: Selection, method: str, fs: float | None,
             edge_s: float) -> _Prepared | str:
    """The unit's audio from t0 to t1, filtered with the method; a str says why there is none."""
    raw = source.clip(unit, t0 - edge_s, t1 + edge_s)
    if raw is None or raw.coverage == 0:
        return "no audio"
    c = _resample(raw, fs) if fs else raw
    nper = max(16, int(round(sel.duration * c.fs)))
    noise, where = None, ""
    if method == "whiten":
        n_len = min(max(2 * sel.duration, 1.0), 10.0)
        noise = _noise_before(source, unit, t0 - edge_s - NOISE_GUARD_S, n_len, c.fs)
        where = "before"
        if noise is None:
            noise = _noise_from(c, int(OWN_NOISE_FACTOR * nper))
            where = "search stretch"
        if noise is None:
            return "no noise stretch"
    y = _prefilter(c.x, c.fs, sel.band, method, noise, nper, int(round(edge_s * c.fs)))
    e = int(round(edge_s * c.fs))
    sl = slice(e, c.x.size - e)
    return _Prepared(y[sl], c.valid[sl], c.t0 + e / c.fs, c.fs, method, c, where)


def _correlate(template: np.ndarray, t_template: float, other: _Prepared, max_lag: float,
               method: str) -> tuple[xcorr.PairCorrelation | None, np.ndarray]:
    """Correlation of the template (starting at GPS time t_template) along another unit's audio, as a
    PairCorrelation whose tdoa_s is the delay: arrival there minus arrival in the template; and where the
    correlation is defined at all (enough audio), at any lag."""
    c, ok = ncc(template, other.y, other.valid)
    if not c.size:
        return None, ok
    delay = other.t0 + np.arange(c.size) / other.fs - t_template
    valid = ok & (np.abs(delay) <= max_lag)
    if not valid.any():
        return None, ok
    return xcorr.PairCorrelation(delay, c, valid, other.fs, method, float(max_lag)), ok


def _null_blocks(corr: xcorr.PairCorrelation, ok: np.ndarray, duration: float) -> np.ndarray:
    """Highest correlation in each block of unrelated lags (see module doc), blocks with enough audio only."""
    ml = corr.max_lag
    width = max(2 * ml, 1.0 / corr.fs)
    far = np.abs(corr.tdoa_s) - (ml + duration)
    out = []
    for side in (-1, 1):
        sel = (np.sign(corr.tdoa_s) == side) & (far >= 0)
        k = np.floor(far[sel] / width).astype(int)
        c, good = corr.c[sel], ok[sel]
        for b in range(min(NULL_MAX_BLOCKS, int(k.max()) + 1 if k.size else 0)):
            inb = k == b
            if inb.sum() and good[inb].mean() >= 0.5 and inb.sum() >= 0.9 * width * corr.fs:
                out.append(float(c[inb & good].max()))
    return np.array(out)


def _max_lag(source: AudioSource, a: str, b: str, t: float, ua: float, ub: float,
             settings: Settings) -> tuple[float, float]:
    pa, pb = source.position(a, t), source.position(b, t)
    d = distance_m(pa, pb) if pa and pb else math.nan
    return lag_limit(d, ua, ub, settings), d


def find(source: AudioSource, sel: Selection, settings: Settings | None = None,
         units: list[str] | None = None) -> SearchResult:
    """Look for the selected sound on every other unit (or the given ones), with the given settings
    (default: Settings()).

    Closures, for every triplet of the selected unit and two found units i, j: delay_j - delay_i minus the
    delay of j measured directly against i's matched stretch; near 0 when the three agree."""
    settings = settings or Settings()
    method = settings.method
    if sel.t1 < sel.t0:
        sel = Selection(sel.unit, sel.t1, sel.t0, sel.f_low, sel.f_high)
    if sel.f_high < sel.f_low:
        sel = Selection(sel.unit, sel.t0, sel.t1, sel.f_high, sel.f_low)
    res = SearchResult(sel, "ok", settings=settings)
    if not MIN_SELECTION_S <= sel.duration <= MAX_SELECTION_S:
        res.status = f"select between {MIN_SELECTION_S * 1e3:.0f} ms and {MAX_SELECTION_S:.0f} s"
        return res
    if sel.f_high - sel.f_low < 1.0:
        res.status = "select a band at least 1 Hz wide"
        return res
    if method == "onset":
        res.method = "onset"
        others = [u for u in (units if units is not None else source.units()) if u != sel.unit]
        return _find_onsets(source, sel, settings, res, others)
    edge_s = min(2.0, max(0.25, 4.0 / max(sel.f_low, 1.0)))
    ref = _prepare(source, sel.unit, sel.t0, sel.t1, sel, method, None, edge_s)
    if ref == "no noise stretch":  # the template can't be whitened: then nobody is
        method = "band"
        ref = _prepare(source, sel.unit, sel.t0, sel.t1, sel, method, None, edge_s)
    if isinstance(ref, str):
        res.status = f"{ref} on unit {sel.unit}"
        return res
    f_high = min(sel.f_high, 0.5 * ref.fs)
    if f_high - sel.f_low < 1.0:
        res.status = f"the band is above unit {sel.unit}'s Nyquist frequency ({0.5 * ref.fs:.0f} Hz)"
        return res
    sel = Selection(sel.unit, sel.t0, sel.t1, sel.f_low, f_high)
    res.selection, res.method, res.noise = sel, ref.method, ref.noise
    res.clock, res.uncertainty_s = ref.clip.clock, ref.clip.uncertainty_s
    i0 = int(round((sel.t0 - ref.t0) * ref.fs))
    m = max(2, int(round(sel.duration * ref.fs)))
    template, t_template = ref.y[i0:i0 + m], ref.t0 + i0 / ref.fs
    if np.mean(ref.valid[i0:i0 + m]) < MIN_COVERAGE:
        res.status = f"the selection is mostly a gap in unit {sel.unit}'s audio"
        return res
    bw = sel.f_high - sel.f_low
    u_ref = _unc(ref.clip)
    t_mid = 0.5 * (sel.t0 + sel.t1)

    prepared: dict[str, _Prepared] = {}
    others = [u for u in (units if units is not None else source.units()) if u != sel.unit]
    for u in others:
        # size the search from a quick look at the unit's clock, then read the whole stretch
        probe = source.clip(u, t_mid - 0.05, t_mid + 0.05)
        uu = _unc(probe) if probe is not None else DEFAULT_UNCERTAINTY_S
        ml, d = _max_lag(source, sel.unit, u, t_mid, u_ref, uu, settings)
        mt = Match(u, "ok", max_lag_s=ml, distance_m=d)
        res.matches[u] = mt
        blocks = min(NULL_MAX_BLOCKS, max(1, math.ceil(NULL_SPAN_S / (2 * ml))))
        reach = ml + sel.duration + blocks * 2 * ml  # the search, then unrelated lags for chance
        p = _prepare(source, u, sel.t0 - reach, sel.t1 + reach, sel, method, ref.fs, edge_s)
        if isinstance(p, str):
            mt.status = p
            continue
        mt.clock, mt.uncertainty_s, mt.method, mt.noise = p.clip.clock, p.clip.uncertainty_s, p.method, p.noise
        corr, ok = _correlate(template, t_template, p, ml, p.method)
        if corr is None:
            mt.status = "gap"
            continue
        mt.corr, mt.null_peaks = corr, _null_blocks(corr, ok, sel.duration)
        prepared[u] = p
        mt.null_blocks = int(mt.null_peaks.size)
        mt.chance = float(np.median(mt.null_peaks)) if mt.null_peaks.size else chance_peak(bw, sel.duration, ml)
        _fill(mt, corr.estimate(), corr)

    found = [u for u in others if res.matches[u].ok]
    if len(found) >= 2:
        corrs = {(u, sel.unit): res.matches[u].corr for u in found}
        for i, j in itertools.combinations(found, 2):
            pi, mi = prepared[i], res.matches[i]
            k0 = int(round((t_template + mi.independent_delay_s - pi.t0) * pi.fs))
            if k0 < 0 or k0 + m > pi.y.size or np.mean(pi.valid[k0:k0 + m]) < MIN_COVERAGE:
                corrs = None
                break
            ml_ij, _ = _max_lag(source, i, j, t_mid, _unc(pi.clip), _unc(prepared[j].clip), settings)
            c, _ = _correlate(pi.y[k0:k0 + m], pi.t0 + k0 / pi.fs, prepared[j], ml_ij, "band")
            if c is None:
                corrs = None
                break
            corrs[(j, i)] = c  # tdoa_s = arrival at j minus arrival at i
        if corrs is not None:
            joint = settings.joint
            est = xcorr.joint_tdoas(corrs)[0] if joint else {p: c.estimate() for p, c in corrs.items()}
            res.joint = joint
            for u in found:
                mt = res.matches[u]
                _fill(mt, est[(u, sel.unit)], mt.corr, keep_independent=True)
            for i, j in itertools.combinations(found, 2):
                ij = est[(j, i)].tdoa
                res.closures[(sel.unit, i, j)] = (res.matches[j].delay_s - res.matches[i].delay_s) - ij
    return res


def _fill(mt: Match, e: xcorr.TdoaEstimate, corr: xcorr.PairCorrelation, keep_independent: bool = False) -> None:
    mt.delay_s, mt.peak, mt.psr, mt.second_delay_s = e.tdoa, e.peak, e.psr, e.second_tdoa
    if not keep_independent:
        mt.independent_delay_s = e.tdoa
    mt.alternatives = [(t, p) for t, p in corr.peaks(4) if abs(t - e.tdoa) > 0.5 / corr.fs][:3]
    nul = mt.null_peaks
    mt.beaten = float(np.mean(nul >= mt.peak)) if nul is not None and nul.size else math.nan
    mt.grade = grade(mt.peak, mt.psr, mt.chance, mt.beaten if math.isfinite(mt.beaten) else 0.0)


# --- impulsive sounds: first arrivals instead of correlation ------------------------------------------------

ONSET_SIGMA = 8.0          # an onset is where the band-passed audio first exceeds this many noise sigmas ...
ONSET_FRAC = 0.1           # ... and this share of the impulse's peak, whichever is higher
ONSET_LOOKBACK_S = 0.06    # the onset is looked for this far before the impulse's peak
ONSET_NOISE_S = 0.3        # noise stretch just before the searched audio
ONSET_GUARD_S = 0.05       # between that noise stretch and the searched audio (filter settling, pre-echo)
ONSET_TAIL_S = (-0.005, 0.05)  # ringing and echoes of the same impulse: not a second impulse
ONSET_FAIR_DB, ONSET_GOOD_DB = 6.0, 14.0  # peak over chance (dB) for "fair" and "good"
ONSET_GOOD_PSR = 2.0       # and the impulse at least this many times the next one, for "good"


@dataclass
class _Onset:
    t: float                 # GPS time of the first arrival
    peak_db: float           # the impulse's peak over the noise sigma, dB
    chance_db: float         # the highest noise excursion expected over the searched stretch, dB
    psr: float = math.nan    # impulse peak / next impulse's peak
    second_t: float = math.nan  # that next impulse's first-arrival time (approx.)
    alternatives: list[tuple[float, float]] = field(default_factory=list)  # (onset time, peak dB) of others


def _onset_in(source: AudioSource, unit: str, a: float, b: float, sel: Selection,
              earliest: float | None = None) -> _Onset | str:
    """The strongest impulse in the unit's band-passed audio between GPS times a and b and its first arrival
    (no earlier than `earliest`); a str says why there is none. The band-pass is causal, so nothing leaks
    ahead of the onset; the noise level comes from ONSET_NOISE_S just before a."""
    n0 = a - ONSET_GUARD_S - ONSET_NOISE_S
    c = source.clip(unit, n0 - 0.05, b)  # 50 ms more for the filter to settle
    if c is None or c.coverage == 0:
        return "no audio"
    fs = c.fs
    hi = min(sel.f_high, 0.45 * fs)
    if hi <= sel.f_low:
        return "band above Nyquist"
    sos = signal.butter(4, [sel.f_low, hi], "bandpass", fs=fs, output="sos")
    y = np.abs(signal.sosfilt(sos, c.x - np.mean(c.x[c.valid]) if c.valid.any() else c.x))
    idx = lambda t: int(round((t - c.t0) * fs))
    ia, ib, in0, in1 = idx(a), min(idx(b), y.size), max(idx(n0), 0), idx(a - ONSET_GUARD_S)
    if ib - ia < 2 or np.mean(c.valid[ia:ib]) < MIN_COVERAGE:
        return "gap"
    noise = y[in0:in1][c.valid[in0:in1]]
    if noise.size < 0.5 * ONSET_NOISE_S * fs:
        return "no noise stretch"
    sigma = max(float(np.median(noise)) / 0.6745, 1e-12)  # |Gaussian|'s median is 0.6745 sigma; robust to a click
    seg = np.where(c.valid[ia:ib], y[ia:ib], 0.0)

    def first_arrival(k_peak: int) -> float:
        lo = max(k_peak - int(ONSET_LOOKBACK_S * fs), idx(earliest) - ia if earliest is not None else 0, 0)
        thr = max(ONSET_SIGMA * sigma, ONSET_FRAC * seg[k_peak])
        j = lo + int(np.argmax(seg[lo:k_peak + 1] > thr))
        f = 0.0 if j == 0 else (thr - seg[j - 1]) / max(seg[j] - seg[j - 1], 1e-300)
        return c.t0 + (ia + j - 1 + f) / fs if j > 0 else c.t0 + (ia + j) / fs

    k = int(np.argmax(seg))
    on = _Onset(first_arrival(k), 20 * math.log10(seg[k] / sigma),
                20 * math.log10(math.sqrt(2 * math.log(max(seg.size, 2)))))
    # other impulses, strongest first; each impulse's rise, ringing and echoes are masked out once seen
    rest = seg.copy()
    t_seg = c.t0 + (ia + np.arange(seg.size)) / fs

    def mask(t_on: float, k_peak: int) -> float:
        end = max(t_on, t_seg[k_peak]) + ONSET_TAIL_S[1]
        rest[(t_seg >= min(t_on, t_seg[k_peak]) + ONSET_TAIL_S[0]) & (t_seg <= end)] = 0.0
        return end

    main_end = mask(on.t, k)
    for _ in range(6):
        k2 = int(np.argmax(rest))
        if rest[k2] < ONSET_SIGMA * sigma or len(on.alternatives) == 3:
            break
        t2, p2 = first_arrival(k2), 20 * math.log10(rest[k2] / sigma)
        mask(t2, k2)
        if not on.t + ONSET_TAIL_S[0] <= t2 <= main_end:  # else a late part of the same impulse
            on.alternatives.append((t2, p2))
    if on.alternatives:
        on.second_t = on.alternatives[0][0]
        on.psr = 10 ** ((on.peak_db - on.alternatives[0][1]) / 20)
    else:
        on.psr = math.inf
    return on


def onset_grade(peak_db: float, chance_db: float, psr: float) -> str:
    """good: well above the noise and clearly the strongest impulse; fair: above the noise; poor: could be
    noise."""
    if not math.isfinite(peak_db) or peak_db < chance_db + ONSET_FAIR_DB:
        return "poor"
    return "good" if peak_db >= chance_db + ONSET_GOOD_DB and psr >= ONSET_GOOD_PSR else "fair"


def _find_onsets(source: AudioSource, sel: Selection, settings: Settings, res: SearchResult,
                 others: list[str]) -> SearchResult:
    """find() for method "onset": the selected unit's first arrival in the box, then the strongest impulse
    within each other unit's lag limit, and the difference of their first arrivals."""
    ref = _onset_in(source, sel.unit, sel.t0, sel.t1, sel, earliest=sel.t0 - ONSET_GUARD_S)
    if isinstance(ref, str):
        res.status = f"{ref} on unit {sel.unit}"
        return res
    probe = source.clip(sel.unit, ref.t - 0.05, ref.t + 0.05)
    res.clock, res.uncertainty_s = (probe.clock, probe.uncertainty_s) if probe else ("", math.nan)
    res.ref_onset_t, res.ref_peak_db = ref.t, ref.peak_db
    u_ref = _unc(probe) if probe else DEFAULT_UNCERTAINTY_S
    for u in others:
        probe = source.clip(u, ref.t - 0.05, ref.t + 0.05)
        uu = _unc(probe) if probe is not None else DEFAULT_UNCERTAINTY_S
        ml, d = _max_lag(source, sel.unit, u, ref.t, u_ref, uu, settings)
        mt = Match(u, "ok", max_lag_s=ml, distance_m=d, method="onset")
        res.matches[u] = mt
        on = _onset_in(source, u, ref.t - ml, ref.t + ml + ONSET_LOOKBACK_S, sel, earliest=ref.t - ml)
        if isinstance(on, str):
            mt.status = on
            continue
        if probe is not None:
            mt.clock, mt.uncertainty_s = probe.clock, probe.uncertainty_s
        mt.delay_s = mt.independent_delay_s = on.t - ref.t
        mt.peak, mt.chance, mt.psr = on.peak_db, on.chance_db, on.psr
        mt.second_delay_s = on.second_t - ref.t
        mt.alternatives = [(t - ref.t, p) for t, p in on.alternatives]
        mt.grade = onset_grade(on.peak_db, on.chance_db, on.psr)
        if abs(mt.delay_s) > ml:
            mt.grade = "poor"  # the impulse's rise starts outside the possible lags
    return res


# --- command line -------------------------------------------------------------------------------------------


def parse_time(s: str) -> float:
    """POSIX seconds, or an ISO date and time (UTC unless it says otherwise)."""
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _noise_note(where: str) -> str:
    return " (noise from its search stretch)" if where == "search stretch" else ""


def format_result(res: SearchResult) -> str:
    s = res.selection
    when = datetime.fromtimestamp(s.t0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    lines = [f"unit {s.unit}, {when} UTC + {s.duration:.3f} s, {s.f_low:.0f}-{s.f_high:.0f} Hz, "
             f"{res.method or '-'}{_noise_note(res.noise)}, clock {res.clock or '-'}, sound speed {res.settings.sound_speed:.0f} "
             f"± {res.settings.sound_speed_tol:.0f} m/s"]
    if res.status != "ok":
        return "\n".join(lines + [f"  {res.status}"])
    if res.method != res.settings.method:
        lines.append(f"  (no noise stretch for unit {s.unit}'s template: every unit {res.method} instead of "
                     f"{res.settings.method})")
    for m in res.matches.values():
        if not m.ok:
            lines.append(f"  unit {m.unit}: {m.status}")
            continue
        alt = ", ".join(f"{1e3 * t:+.1f} ms ({p:.2f})" for t, p in m.alternatives)
        dist = f"{m.distance_m:.0f} m" if math.isfinite(m.distance_m) else "distance unknown"
        beat = f", beaten {m.beaten:.0%} of {m.null_blocks}" if m.null_blocks else ", model"
        lines.append(f"  unit {m.unit}: {1e3 * m.delay_s:+9.2f} ms  peak {m.peak:.2f} (chance {m.chance:.2f}{beat})  "
                     f"PSR {m.psr:.2f}  {m.grade:4}  searched ±{1e3 * m.max_lag_s:.0f} ms ({dist}), "
                     f"{m.method}{_noise_note(m.noise)}, clock {m.clock or '-'}"
                     + (f"\n      also {alt}" if alt else ""))
    for k, v in res.closures.items():
        lines.append(f"  closure {'-'.join(k)}: {1e3 * v:+.2f} ms")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from .io import DEFAULT_UNIT, scan
    from .session import Session
    ap = argparse.ArgumentParser(prog="tdoa-find", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recordings", help="deployment folder(s), comma-separated")
    ap.add_argument("--unit", required=True, help="the unit the sound was selected on")
    ap.add_argument("--start", required=True, help="selection start: POSIX seconds or ISO time (UTC)")
    end = ap.add_mutually_exclusive_group(required=True)
    end.add_argument("--length", type=float, help="selection length, s")
    end.add_argument("--end", help="selection end, as --start")
    ap.add_argument("--band", required=True, help="f_low-f_high in Hz, e.g. 50-300")
    ap.add_argument("--method", choices=METHODS, default="whiten")
    ap.add_argument("--sound-speed", type=float, default=SOUND_SPEED, help="m/s (default %(default)g)")
    ap.add_argument("--sound-speed-tol", type=float, default=SOUND_SPEED_TOL,
                    help="± m/s: how far off --sound-speed may be (default %(default)g; a few m/s when measured)")
    ap.add_argument("--max-spacing", type=float, default=MAX_SPACING_M,
                    help="drifter spacing (m) assumed when a position is unknown (default %(default)g)")
    ap.add_argument("--max-lag", type=float, help="search ±this many seconds on every unit (default: geometry)")
    ap.add_argument("--independent", action="store_true", help="each unit's highest peak, not a joint choice")
    ap.add_argument("--clock", default="best", help="clock method (see tdoa-detect --clock)")
    ap.add_argument("--default-unit", default=DEFAULT_UNIT)
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument("--locate", action="store_true", help="also locate the sound (tdoa.analysis.locate)")
    ap.add_argument("--source", help="LAT,LON where the sound was made: show the residuals there (implies --locate)")
    from . import locate
    locate.add_arguments(ap)
    a = ap.parse_args(argv)
    recs = []
    for root in a.recordings.split(","):
        recs += scan(root, default_unit=a.default_unit)
    if not recs:
        ap.error("no recordings found")
    t0 = parse_time(a.start)
    t1 = t0 + a.length if a.length is not None else parse_time(a.end)
    try:
        lo, hi = (float(v) for v in a.band.split("-"))
    except ValueError:
        ap.error("--band must look like 50-300")
    try:
        settings = Settings(a.method, a.sound_speed, a.sound_speed_tol, a.max_spacing, a.max_lag, not a.independent)
    except ValueError as e:
        ap.error(str(e))
    try:
        known = locate.parse_latlon(a.source) if a.source else None
    except ValueError:
        ap.error("--source must look like 41.79,-70.27")
    src = SessionSource(Session(recs, clock_method=a.clock))
    res = find(src, Selection(a.unit, t0, t1, lo, hi), settings)
    loc = locate.locate(res, src, locate.settings_from(a)) if a.locate or known else None
    if a.json:
        d = res.as_dict()
        if loc is not None:
            d["locate"] = loc.as_dict()
            if known and loc.obs is not None:
                d["locate"]["residuals_at_source_s"] = locate.residuals_at(loc.obs, known)
        print(json.dumps(d, indent=2))
    else:
        print(format_result(res))
        if loc is not None:
            print(locate.format_result(loc, known))
    return 0 if res.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
