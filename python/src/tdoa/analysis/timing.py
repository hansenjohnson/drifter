"""Map wav sample indices to GPS (UTC) time.

Anchors, best first ("best" picks the first one available for each file):

  "pps-audio": GPS PPS edges recorded on channel 2 of the wav (hardware mod,
           see docs/setup.md). Each edge is a whole GPS second at a known sample.
           The clock interpolates between the edges, so it also follows the
           ADC oscillator drifting within a file (~30 us over 4 min on a Pi
           that had just been powered up); ~1 us between edges on hardware.
           Finding the edges reads the whole file, so results are cached
           (tdoa.analysis.cache).
  "alsa-ts": kernel capture timestamps logged by recorder.py in the .tim
           sidecar, converted to GPS time with the .gps PPS records, then
           line-fitted. Timestamp jitter is late (interrupt latency), so the
           fit follows the least-delayed timestamps. The timestamps run a fixed
           ALSA_TS_LATENCY_S behind the audio (ADC filter + DMA), which is
           removed so these clocks agree with "pps-audio"; ~10-20 us on hardware.

Older recordings (arecord, deploy.sh before recorder.py) only have metadata
anchors, all read from the Pi's system clock:

  "mtime": the wav file's modification time, i.e. when arecord was killed
           (end of audio), minus the audio duration. exFAT stores mtime to 10 ms.
  "gpsd":  when gpsd activated the GPS device for the gpspipe started
           immediately before arecord (ms resolution).
  "name":  the timestamp in the file name (1 s resolution, taken before the
           chrony calls in deploy.sh, so usually ~0.5 s early).

Each anchor is converted from system-clock time to GPS time using the PPS
records gpspipe logged in the .gps file. The sample rate is corrected by the
oscillator error chrony reports in the .log file, assuming the I2S clock is
derived from the same crystal as the system clock (true on the Pi 3B+).

None of these anchors is sample accurate; see FileClock.uncertainty_s.

Files recorded before the GPS first set the clock (the Pi has no RTC, so it
boots with a stale time) have no PPS records and a system clock that can be
weeks off. carried_offsets() recovers them from the first PPS record of the
unit's next file, which logs the clock error just before chrony stepped it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np
from scipy import ndimage

from . import cache
from .io import GpsInfo, LogInfo, Recording, TimInfo, WavInfo
# how far the .tim kernel timestamps run behind the audio (measured; shared with live streaming)
from ..common.clock import ALSA_TS_LATENCY_S
from .ppsdetect import find_edges, label_edges

# Anchors in order of preference; file_clock() falls back along this list.
METHODS = ["pps-audio", "alsa-ts", "mtime", "gpsd", "name"]

# Rough 1-sigma uncertainty of each metadata anchor for sample 0, in seconds.
ANCHOR_UNCERTAINTY_S = {"mtime": 0.05, "gpsd": 0.2, "name": 1.0}

# Fitted anchors are rejected if the fitted sample rate is further than this from nominal.
MAX_RATE_ERROR = 1e-3

# Realistic floor for the uncertainty of an alsa-ts t0: against the PPS edges the two
# units differed by 16 us after the latency correction, with 2-10 us timestamp jitter.
ALSA_TS_UNCERTAINTY_S = 20e-6

# PPS edges further than this from the line fit through all edges are rejected (the ADC
# start-up transient, mislabelled seconds); real drift within a file is tens of us.
PPS_MAX_RESIDUAL_S = 2e-3
# A wired PPS channel gives an edge every second with ~1 us jitter. A channel with nothing wired
# to it (CHANNELS=2 on drifters 1 and 4 in 2026-12) still shows a 1 Hz disturbance 0.1-0.35 s after
# the second, probably the GPS module's NMEA burst, in about half the seconds and with 60-70 us
# jitter. Its clock was off by up to 0.34 s, so require both of these.
PPS_MAX_JITTER_S = 20e-6
PPS_MIN_EDGE_FRACTION = 0.6
# Bump when pps_audio_clock changes, to invalidate cached results.
PPS_CACHE_VERSION = 2

# Returned by pps_audio_clock(compute=False) when the result is not cached yet.
PENDING = object()


@dataclass
class FileClock:
    """Linear map from sample index to GPS time (POSIX seconds) for one wav file."""
    t0: float              # GPS time of sample 0
    fs: float              # effective sample rate (samples per GPS second)
    n_frames: int
    method: str
    uncertainty_s: float   # 1-sigma uncertainty of t0
    offset_s: float = 0.0  # extra calibration offset added to t0 (e.g. from a cross-unit sync)
    residual_s: float = float("nan")  # RMS residual of the line fit, for fitted anchors
    # Optional (samples, seconds): GPS time minus the line at known samples (PPS edges);
    # interpolated between them, and held at the end values outside them.
    knots: tuple[np.ndarray, np.ndarray] | None = None
    # True when a better anchor ("pps-audio") applies but has not been computed yet.
    pending: bool = False

    def time(self, sample: np.ndarray | float) -> np.ndarray | float:
        s = np.asarray(sample, dtype=np.float64)
        t = self.t0 + self.offset_s + s / self.fs
        if self.knots is not None:
            t = t + np.interp(s, *self.knots)
        return t

    def sample(self, t: np.ndarray | float) -> np.ndarray | float:
        t = np.asarray(t, dtype=np.float64)
        s = (t - self.t0 - self.offset_s) * self.fs
        if self.knots is not None:
            for _ in range(2):  # the correction changes by microseconds per second, so this converges at once
                s = (t - self.t0 - self.offset_s - np.interp(s, *self.knots)) * self.fs
        return s

    @property
    def t_end(self) -> float:
        return self.time(self.n_frames)


def system_to_gps(t_sys: float | np.ndarray, gps: GpsInfo) -> float | np.ndarray:
    """Convert system-clock time(s) to GPS time using the PPS offsets in a .gps file."""
    if gps.pps_real.size == 0:
        return t_sys
    off = gps.clock_offset
    # PPS edges are logged against the nearest GPS second; wrap to +/-0.5 s.
    off = (off + 0.5) % 1.0 - 0.5
    # Reject outliers (missed or late PPS interrupts) before interpolating. Each edge is compared
    # with its neighbours, not the whole file: chrony correcting the clock just after it locks moves
    # the offset by milliseconds for good, and those edges must be kept. "reflect" (not "nearest")
    # so that a bad first or last edge is outvoted too.
    dev = np.abs(off - ndimage.median_filter(off, size=5, mode="reflect"))
    good = dev < max(5 * np.median(dev), 1e-4)
    return t_sys - np.interp(t_sys, gps.pps_clock[good], off[good])


def fit_line(x: np.ndarray, y: np.ndarray, late_only: bool = False) -> tuple[float, float, float, int]:
    """Robust fit y = a + b*x. Returns (a, b, rms residual, points used).

    Outliers are dropped iteratively: those far from the line on either side, or
    with late_only, only those far above it (timestamps delayed by interrupt latency).
    With late_only the line is then lowered to the 1st percentile of the residuals,
    i.e. it follows the least-delayed timestamps rather than the typical delay,
    which varies with CPU load.
    """
    x0, y0 = x[0], y[0]
    xc, yc = (x - x0).astype(np.float64), (y - y0).astype(np.float64)
    keep = np.ones(x.size, dtype=bool)
    for _ in range(5):
        b, a = np.polyfit(xc[keep], yc[keep], 1)
        r = yc - (a + b * xc)
        med = np.median(r[keep])
        mad = 1.4826 * np.median(np.abs(r[keep] - med)) + 1e-12
        new = (r <= med + 3 * mad) if late_only else (np.abs(r - med) <= 4 * mad)
        if new.sum() < 3 or (new == keep).all():
            break
        keep = new
    rms = float(np.sqrt(np.mean((r[keep] - r[keep].mean()) ** 2)))
    if late_only:
        a += np.percentile(r[keep], 1)
    return float(y0 + a - b * x0), float(b), rms, int(keep.sum())


def carried_offsets(recs: list[Recording], gps: dict[Recording, GpsInfo] | None = None) -> dict[Recording, float]:
    """System-clock offsets for recordings that have no PPS records of their own.

    For each such recording, use the first PPS offset (system minus GPS, unwrapped)
    of the same unit's next recording in the same deployment folder that has PPS
    records. Recordings with no later PPS are left out.
    """
    gps = gps if gps is not None else {}
    get = lambda r: gps[r] if r in gps else gps.setdefault(r, r.gps())
    out: dict[Recording, float] = {}
    # each deployment folder is one boot of one unit; a clock error doesn't carry across reboots
    by_run: dict[tuple[str, str], list[Recording]] = {}
    for r in recs:
        by_run.setdefault((r.unit, str(r.wav.parent)), []).append(r)
    for unit_recs in by_run.values():
        nxt = None
        for r in sorted(unit_recs, key=lambda r: r.number, reverse=True):
            g = get(r)
            if g.pps_real.size:
                nxt = float(g.clock_offset[0])
            elif nxt is not None:
                out[r] = nxt
    return out


def effective_fs(nominal_fs: int, log: LogInfo, use_ppm: bool = True) -> float:
    if use_ppm and log.freq_ppm is not None:
        return nominal_fs * (1.0 + log.freq_ppm * 1e-6)
    return float(nominal_fs)


def alsa_clock(info: WavInfo, tim: TimInfo, gps: GpsInfo, carried_offset: float | None) -> FileClock | None:
    """Clock from recorder.py's kernel capture timestamps (.tim)."""
    if tim.frame.size < 10:
        return None
    if gps.pps_real.size:
        t, extra = system_to_gps(tim.t_sys, gps), 0.0
    elif carried_offset is not None:
        t, extra = tim.t_sys - carried_offset, 0.05  # oscillator drift since the offset was measured
    else:
        return None  # no way to relate the system clock to GPS
    t0, slope, rms, n = fit_line(tim.frame, t, late_only=True)
    if slope <= 0 or abs(1 / slope / info.fs - 1) > MAX_RATE_ERROR:
        return None
    method = "alsa-ts+carried" if extra else "alsa-ts"
    return FileClock(t0 - ALSA_TS_LATENCY_S, 1 / slope, info.n_frames, method,
                     max(rms / np.sqrt(n), ALSA_TS_UNCERTAINTY_S) + extra, residual_s=rms)


def _pps_from_edges(edges: np.ndarray, seconds: np.ndarray, info: WavInfo) -> FileClock | None:
    """Line fit through (edge sample, GPS second) plus interpolated residuals."""
    t0, slope, _, _ = fit_line(edges, seconds)
    good = np.abs(seconds - (t0 + slope * edges)) < PPS_MAX_RESIDUAL_S
    if good.sum() < 3:
        return None
    e, s = edges[good], seconds[good]
    t0, slope, rms, _ = fit_line(e, s)
    if slope <= 0 or abs(1 / slope / info.fs - 1) > MAX_RATE_ERROR:
        return None
    r = s - (t0 + slope * e)
    # per-edge jitter from second differences, which are insensitive to slow drift (var = 6 sigma^2)
    jitter = float(np.std(np.diff(r, 2)) / np.sqrt(6)) if r.size >= 5 else rms
    expected = info.n_frames / info.fs
    if jitter > PPS_MAX_JITTER_S or e.size < PPS_MIN_EDGE_FRACTION * (expected - 1):
        return None  # not a PPS signal (see PPS_MAX_JITTER_S)
    return FileClock(t0, 1 / slope, info.n_frames, "pps-audio", jitter, residual_s=rms, knots=(e, r))


def _clock_to_dict(c: FileClock) -> dict:
    return {"t0": c.t0, "fs": c.fs, "n_frames": c.n_frames, "uncertainty_s": c.uncertainty_s,
            "residual_s": c.residual_s, "knot_samples": c.knots[0].tolist(), "knot_resid": c.knots[1].tolist()}


def _clock_from_dict(d: dict) -> FileClock:
    knots = (np.asarray(d["knot_samples"], dtype=np.float64), np.asarray(d["knot_resid"], dtype=np.float64))
    return FileClock(d["t0"], d["fs"], d["n_frames"], "pps-audio", d["uncertainty_s"],
                     residual_s=d["residual_s"], knots=knots)


def pps_audio_clock(rec: Recording, info: WavInfo, coarse: FileClock, compute: bool = True):
    """Clock from PPS edges recorded on channel 2, numbered using a coarse clock.

    Returns None when the file has no usable PPS channel. Results (including None) are
    cached on disk; with compute=False only the cache is consulted, and PENDING is
    returned when there is no entry yet.
    """
    if info.channels < 2:
        return None
    hit = cache.load("pps-audio", PPS_CACHE_VERSION, rec.wav)
    # the cached edges were numbered with a coarse clock; reuse them only if this one agrees
    if hit is not None and (hit.get("none") or abs(hit["t0"] - coarse.t0) < 0.3):
        return None if hit.get("none") else _clock_from_dict(hit)
    if not compute:
        return PENDING
    x, _ = rec.read(channel=1)
    edges = find_edges(x, info.fs)
    seconds = label_edges(np.asarray(coarse.time(edges))) if edges.size >= 3 else None
    clock = _pps_from_edges(edges, seconds, info) if seconds is not None else None
    cache.store("pps-audio", PPS_CACHE_VERSION, rec.wav, _clock_to_dict(clock) if clock else {"none": True})
    return clock


def file_clock(rec: Recording, method: str = "best", use_ppm: bool = True,
               info: WavInfo | None = None, log: LogInfo | None = None,
               gps: GpsInfo | None = None, carried_offset: float | None = None,
               tim: TimInfo | None = None, compute_pps: bool = True) -> FileClock:
    """Estimate the sample->GPS-time map for a recording.

    Falls back from the requested anchor along METHODS ("best" starts at the
    top) when the data it needs is missing: no PPS channel, no .tim sidecar,
    or for "mtime" a wav header showing an unclean stop (whose mtime may be a
    late filesystem flush rather than the end of audio).

    carried_offset (from carried_offsets()) is the system clock error to remove
    when the file has no PPS records of its own.

    With compute_pps=False a "pps-audio" clock is only used if it is cached; otherwise
    the fallback clock is returned with pending=True (see pps_audio_clock).
    """
    info = info or rec.info()
    log = log or rec.log()
    gps = gps or rec.gps()
    fs = effective_fs(info.fs, log, use_ppm)
    start = 0 if method == "best" else METHODS.index(method)

    for i, m in enumerate(METHODS[start:], start):
        if m == "pps-audio":
            # the next anchor numbers the PPS edges, and is the fallback if there are none
            coarse = file_clock(rec, METHODS[i + 1], use_ppm, info, log, gps, carried_offset, tim)
            clock = pps_audio_clock(rec, info, coarse, compute=compute_pps)
            if clock is PENDING:
                coarse.pending = True
                return coarse
            return clock or coarse
        if m == "alsa-ts":
            clock = alsa_clock(info, tim or rec.tim(), gps, carried_offset)
            if clock:
                return clock
            continue
        if m == "mtime" and info.header_ok:
            t_sys = os.stat(rec.wav).st_mtime_ns * 1e-9 - info.n_frames / fs
        elif m == "gpsd" and gps.activated:
            t_sys = gps.activated.get("/dev/ttyS0", min(gps.activated.values()))
        elif m == "name":
            t_sys = rec.name_time
        else:
            continue
        if gps.pps_real.size == 0 and carried_offset is not None:
            # clock error measured before the GPS step; allow for oscillator drift since then
            return FileClock(t_sys - carried_offset, fs, info.n_frames, m + "+carried",
                             ANCHOR_UNCERTAINTY_S[m] + 0.05)
        return FileClock(system_to_gps(t_sys, gps), fs, info.n_frames, m, ANCHOR_UNCERTAINTY_S[m])
    raise AssertionError("unreachable: 'name' is always available")
