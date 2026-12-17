"""Read GPX files (a handheld GPS, a watch, a phone app) into time-tagged tracks and waypoints.

Used to put another GPS, such as the base station's or the boat's, on the map next to the drifters'
own tracks. Times are POSIX seconds UTC; points without a time get NaN.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from pathlib import Path

import numpy as np

from .session import Track


@dataclass
class Waypoint:
    name: str
    lat: float
    lon: float
    t: float = float("nan")


@dataclass
class Gpx:
    path: Path
    name: str                      # label: the first track's name, else the file name
    tracks: list[tuple[str, Track]] = field(default_factory=list)   # one per <trk>, segments joined
    waypoints: list[Waypoint] = field(default_factory=list)

    def track(self) -> Track:
        """All tracks joined into one, in time order (points without a time are dropped)."""
        return self._joined

    @cached_property
    def _joined(self) -> Track:
        ts = [tr for _, tr in self.tracks]
        if not ts:
            return Track(np.zeros(0), np.zeros(0), np.zeros(0))
        t = np.concatenate([tr.t for tr in ts])
        lat = np.concatenate([tr.lat for tr in ts])
        lon = np.concatenate([tr.lon for tr in ts])
        ok = np.isfinite(t)
        order = np.argsort(t[ok], kind="stable")
        return Track(t[ok][order], lat[ok][order], lon[ok][order])

    def position(self, t: float, max_gap_s: float = 30.0) -> tuple[float, float] | None:
        """(lat, lon) interpolated at time t, or None if no point is within max_gap_s."""
        tr = self.track()
        if tr.t.size == 0:
            return None
        i = int(np.searchsorted(tr.t, t))
        near = min(abs(tr.t[min(i, tr.t.size - 1)] - t), abs(tr.t[max(i - 1, 0)] - t))
        if near > max_gap_s:
            return None
        return float(np.interp(t, tr.t, tr.lat)), float(np.interp(t, tr.t, tr.lon))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in el if _local(c.tag) == name), None)


def _time(el: ET.Element) -> float:
    c = _child(el, "time")
    if c is None or not (c.text or "").strip():
        return float("nan")
    try:
        return datetime.fromisoformat(c.text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return float("nan")


def read_gpx(path: str | Path) -> Gpx:
    path = Path(path)
    root = ET.parse(path).getroot()
    out = Gpx(path, path.stem)
    for el in root:
        kind = _local(el.tag)
        if kind == "wpt":
            n = _child(el, "name")
            out.waypoints.append(Waypoint((n.text or "").strip() if n is not None else "",
                                          float(el.get("lat")), float(el.get("lon")), _time(el)))
        elif kind in ("trk", "rte"):
            n = _child(el, "name")
            pts = [p for p in el.iter() if _local(p.tag) in ("trkpt", "rtept")]
            if not pts:
                continue
            t = np.array([_time(p) for p in pts])
            lat = np.array([float(p.get("lat")) for p in pts])
            lon = np.array([float(p.get("lon")) for p in pts])
            out.tracks.append(((n.text or "").strip() if n is not None else kind, Track(t, lat, lon)))
    if out.tracks and out.tracks[0][0]:
        out.name = out.tracks[0][0]
    return out
