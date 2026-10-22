"""Map wav sample indices to GPS (UTC) time.

The drifters do not record a timing reference in the audio, so the time of
sample 0 has to be inferred from metadata written by deploy.sh. The available
anchors, all read from the Pi's system clock, are:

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

from .io import GpsInfo, LogInfo, Recording, WavInfo

# Rough 1-sigma uncertainty of each anchor for sample 0, in seconds.
ANCHOR_UNCERTAINTY_S = {"mtime": 0.05, "gpsd": 0.2, "name": 1.0}


@dataclass
class FileClock:
    """Linear map from sample index to GPS time (POSIX seconds) for one wav file."""
    t0: float              # GPS time of sample 0
    fs: float              # effective sample rate (samples per GPS second)
    n_frames: int
    method: str
    uncertainty_s: float   # 1-sigma uncertainty of t0
    offset_s: float = 0.0  # extra calibration offset added to t0 (e.g. from a cross-unit sync)

    def time(self, sample: np.ndarray | float) -> np.ndarray | float:
        return self.t0 + self.offset_s + np.asarray(sample) / self.fs

    def sample(self, t: np.ndarray | float) -> np.ndarray | float:
        return (np.asarray(t) - self.t0 - self.offset_s) * self.fs

    @property
    def t_end(self) -> float:
        return self.time(self.n_frames)


def system_to_gps(t_sys: float, gps: GpsInfo) -> float:
    """Convert a system-clock time to GPS time using the PPS offsets in a .gps file."""
    if gps.pps_real.size == 0:
        return t_sys
    off = gps.clock_offset
    # PPS edges are logged against the nearest GPS second; wrap to +/-0.5 s.
    off = (off + 0.5) % 1.0 - 0.5
    # Reject outliers (missed or late PPS interrupts) before interpolating.
    med = np.median(off)
    good = np.abs(off - med) < max(5 * np.median(np.abs(off - med)), 1e-4)
    return t_sys - float(np.interp(t_sys, gps.pps_clock[good], off[good]))


def carried_offsets(recs: list[Recording], gps: dict[Recording, GpsInfo] | None = None) -> dict[Recording, float]:
    """System-clock offsets for recordings that have no PPS records of their own.

    For each such recording, use the first PPS offset (system minus GPS, unwrapped)
    of the same unit's next recording that has PPS records. Recordings with no
    later PPS are left out.
    """
    gps = gps if gps is not None else {}
    get = lambda r: gps[r] if r in gps else gps.setdefault(r, r.gps())
    out: dict[Recording, float] = {}
    by_unit: dict[str, list[Recording]] = {}
    for r in recs:
        by_unit.setdefault(r.unit, []).append(r)
    for unit_recs in by_unit.values():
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


def file_clock(rec: Recording, method: str = "mtime", use_ppm: bool = True,
               info: WavInfo | None = None, log: LogInfo | None = None,
               gps: GpsInfo | None = None, carried_offset: float | None = None) -> FileClock:
    """Estimate the sample->GPS-time map for a recording.

    Falls back from the requested anchor to the next one ("mtime" -> "gpsd" -> "name")
    when the needed metadata is missing or the wav header shows an unclean stop
    (whose mtime may be a late filesystem flush rather than the end of audio).

    carried_offset (from carried_offsets()) is the system clock error to remove
    when the file has no PPS records of its own.
    """
    info = info or rec.info()
    log = log or rec.log()
    gps = gps or rec.gps()
    fs = effective_fs(info.fs, log, use_ppm)

    order = ["mtime", "gpsd", "name"]
    for m in order[order.index(method):]:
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
