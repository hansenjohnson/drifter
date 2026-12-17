"""A set of loaded recordings with cached clocks and GPS tracks, for interactive viewing.

All times are GPS time in POSIX seconds. Per-unit display offsets (seconds) can be
added to shift one buoy's audio relative to the others when aligning by eye.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from . import extract
from .io import GpsInfo, LogInfo, Recording
from .timing import FileClock, carried_offsets, file_clock

EARTH_R = 6371008.8  # mean Earth radius, m


@dataclass
class Track:
    t: np.ndarray
    lat: np.ndarray
    lon: np.ndarray


class Session:
    def __init__(self, recordings: list[Recording] | None = None, clock_method: str = "best",
                 compute_pps: bool = True):
        self.recordings: list[Recording] = []
        self.clock_method = clock_method
        # False: use PPS-channel clocks only once cached (see timing.pps_audio_clock), so loading
        # stays fast; clocks still waiting for one have pending=True
        self.compute_pps = compute_pps
        self.offsets: dict[str, float] = {}
        self._clocks: dict[tuple[Recording, str], FileClock | None] = {}
        self._gps: dict[Recording, GpsInfo] = {}
        self._logs: dict[Recording, LogInfo] = {}
        self._fs: dict[Recording, int] = {}
        self._tracks: dict[str, Track] = {}
        self._carried: dict[Recording, float] | None = None
        if recordings:
            self.add(recordings)

    # --- contents --------------------------------------------------------------

    def add(self, recordings: list[Recording]) -> None:
        have = set(self.recordings)
        self.recordings += [r for r in recordings if r not in have]
        self.recordings.sort(key=lambda r: r.sort_key)
        self._tracks.clear()
        self._clocks.clear()
        self._carried = None

    def clear(self) -> None:
        self.recordings = []
        self.offsets.clear()
        self._clocks.clear()
        self._gps.clear()
        self._logs.clear()
        self._fs.clear()
        self._tracks.clear()
        self._carried = None

    def by_stem(self, stem: str) -> Recording | None:
        return next((r for r in self.recordings if r.stem == stem), None)

    @property
    def units(self) -> list[str]:
        return sorted({r.unit for r in self.recordings}, key=lambda u: (len(u), u))

    def unit_recordings(self, unit: str) -> list[Recording]:
        return [r for r in self.recordings if r.unit == unit]

    # --- timing ----------------------------------------------------------------

    def clock(self, rec: Recording) -> FileClock | None:
        key = (rec, self.clock_method)
        if key not in self._clocks:
            try:
                self._clocks[key] = (file_clock(rec, self.clock_method, gps=self.gps(rec),
                                                carried_offset=self.carried_offsets().get(rec),
                                                compute_pps=self.compute_pps)
                                     if rec.has_audio else None)
            except (OSError, ValueError):
                self._clocks[key] = None
        return self._clocks[key]

    def pending(self) -> list[Recording]:
        """Recordings whose clock is waiting for a PPS-channel clock to be computed."""
        return [r for r in self.recordings if (c := self.clock(r)) is not None and c.pending]

    def forget_clock(self, rec: Recording) -> None:
        """Drop cached clocks for one recording (e.g. once its PPS clock has been computed)."""
        for key in [k for k in self._clocks if k[0] == rec]:
            del self._clocks[key]

    def carried_offsets(self) -> dict[Recording, float]:
        if self._carried is None:
            self._carried = carried_offsets(self.recordings, self._gps)
        return self._carried

    def methods_in_window(self, unit: str, t0: float, t1: float) -> list[str]:
        """Clock methods of the unit's recordings overlapping [t0, t1], in time order."""
        off = self.offsets.get(unit, 0.0)
        out = []
        for r in self.unit_recordings(unit):
            c = self.clock(r)
            if c and c.t0 + off < t1 and c.t_end + off > t0 and c.method not in out:
                out.append(c.method)
        return out

    def span(self, recs: list[Recording] | None = None) -> tuple[float, float] | None:
        """GPS time covered by the given (default: all) recordings' audio."""
        cs = [c for c in (self.clock(r) for r in (recs or self.recordings)) if c]
        return (min(c.t0 for c in cs), max(c.t_end for c in cs)) if cs else None

    def read_window(self, unit: str, t0: float, t1: float, fs_out: float | None = None) -> tuple[np.ndarray, float]:
        """Audio for one unit between GPS times t0 and t1, with the unit's offset applied.

        Returns (samples, fs). Samples follow the nominal sample rate on a regular grid
        starting at t0; gaps with no recording are zero.
        """
        x, fs, _ = extract.segment(self, unit, t0, t1, offset=self.offsets.get(unit, 0.0))
        return x, fs

    def nominal_fs(self, rec: Recording) -> int:
        """The sample rate in the wav header (the clock's fs includes the oscillator's ppm error)."""
        if rec not in self._fs:
            self._fs[rec] = rec.info().fs
        return self._fs[rec]

    def log(self, rec: Recording) -> LogInfo:
        if rec not in self._logs:
            self._logs[rec] = rec.log()
        return self._logs[rec]

    # --- positions -------------------------------------------------------------

    def gps(self, rec: Recording) -> GpsInfo:
        if rec not in self._gps:
            self._gps[rec] = rec.gps()
        return self._gps[rec]

    def track(self, unit: str) -> Track:
        if unit not in self._tracks:
            parts = [self.gps(r) for r in self.unit_recordings(unit)]
            t = np.concatenate([g.fix_t for g in parts]) if parts else np.zeros(0)
            lat = np.concatenate([g.fix_lat for g in parts]) if parts else np.zeros(0)
            lon = np.concatenate([g.fix_lon for g in parts]) if parts else np.zeros(0)
            order = np.argsort(t, kind="stable")
            self._tracks[unit] = Track(t[order], lat[order], lon[order])
        return self._tracks[unit]

    def position(self, unit: str, t: float, max_gap_s: float = 30.0) -> tuple[float, float] | None:
        """(lat, lon) of a unit at GPS time t, or None if there is no fix within max_gap_s."""
        tr = self.track(unit)
        if tr.t.size == 0:
            return None
        i = np.searchsorted(tr.t, t)
        near = min(abs(tr.t[min(i, tr.t.size - 1)] - t), abs(tr.t[max(i - 1, 0)] - t))
        if near > max_gap_s:
            return None
        return float(np.interp(t, tr.t, tr.lat)), float(np.interp(t, tr.t, tr.lon))


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between (lat, lon) points in metres."""
    la1, lo1, la2, lo2 = map(np.radians, (*a, *b))
    h = np.sin((la2 - la1) / 2) ** 2 + np.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2
    return float(2 * EARTH_R * np.arcsin(np.sqrt(h)))


def to_local(latlon: tuple[float, float], origin: tuple[float, float]) -> tuple[float, float]:
    """(lat, lon) -> (x east, y north) metres from origin (equirectangular; fine over a few km). lat and lon
    may be arrays."""
    lat0 = math.radians(origin[0])
    x = EARTH_R * math.cos(lat0) * np.radians(np.subtract(latlon[1], origin[1]))
    y = EARTH_R * np.radians(np.subtract(latlon[0], origin[0]))
    return x, y


def to_latlon(xy: tuple[float, float], origin: tuple[float, float]) -> tuple[float, float]:
    """Inverse of to_local."""
    lat0 = math.radians(origin[0])
    lat = origin[0] + np.degrees(np.divide(xy[1], EARTH_R))
    lon = origin[1] + np.degrees(np.divide(xy[0], EARTH_R * math.cos(lat0)))
    return lat, lon
