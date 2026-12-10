"""Group per-drifter detections into multi-drifter events: the same sound heard on several drifters.

Two detections of the same class on units i and j can be the same sound if

    |t_i - t_j| <= d_ij / c + u_i + u_j + slack

d_ij: distance between the drifters (from the detections' positions; max_spacing_m when a position is
missing), c: sound speed, u: each detection's clock uncertainty, slack: the class's onset jitter
(classes.SoundClass.match_slack_s: 0.05 s for impulses, 0.3 s for tonal calls).

Grouping is greedy, strongest detection first: it seeds an event, then the detection closest in time on
each other unit joins, provided it fits the rule against every member already in the event; at most one
per unit. Detections heard on one unit only become single-unit events, so nothing is dropped.

(A triangle test on onsets would add nothing: onset differences always close exactly. Whether the three
TDOAs of a triplet are consistent is checked later on the cross-correlation TDOAs, see tdoa.analysis.events.)

The chance rate comes from matching again with each unit's detections shifted by a different multiple of
60 s and 90 s (in both directions), which keeps every rate and pattern but breaks real coincidences.
"""

from __future__ import annotations

import bisect
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import numpy as np

from . import classes
from .session import distance_m

if TYPE_CHECKING:
    from .session import Session

SOUND_SPEED = 1500.0
MAX_SPACING_M = 2000.0
CHANCE_SHIFTS_S = (60.0, -60.0, 90.0, -90.0)


@dataclass
class Event:
    id: int
    kind: str
    members: dict[str, dict] = field(default_factory=dict)   # unit -> detection row

    @property
    def units(self) -> list[str]:
        return sorted(self.members, key=lambda u: (len(u), u))

    @property
    def n_units(self) -> int:
        return len(self.members)

    def t(self, unit: str) -> float:
        return float(self.members[unit]["t_onset"])

    @property
    def t_first(self) -> float:
        return min(self.t(u) for u in self.members)


def _float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


def _unit_key(u: str) -> tuple:
    return (len(u), u)


class _Dets:
    """One class's detections as arrays, with per-unit time-sorted indexes."""

    def __init__(self, rows: list[dict], session: "Session | None", shift: dict[str, float] | None):
        self.rows = rows
        self.unit = [str(r["unit"]) for r in rows]
        shift = shift or {}
        self.t = np.array([_float(r["t_onset"]) + shift.get(u, 0.0) for r, u in zip(rows, self.unit)])
        self.score = np.array([_float(r.get("score")) for r in rows])
        self.u = np.nan_to_num(np.array([_float(r.get("clock_uncertainty_s")) for r in rows]), nan=0.05)
        lat = np.array([_float(r.get("lat")) for r in rows])
        lon = np.array([_float(r.get("lon")) for r in rows])
        if session is not None:
            for i in np.flatnonzero(np.isnan(lat) | np.isnan(lon)):
                p = session.position(self.unit[i], _float(rows[i].get("t_peak", rows[i]["t_onset"])))
                if p:
                    lat[i], lon[i] = p
        self.lat, self.lon = lat, lon
        self.by_unit: dict[str, list[int]] = defaultdict(list)
        for i in np.argsort(self.t, kind="stable"):
            self.by_unit[self.unit[i]].append(int(i))
        self.times = {u: [float(self.t[i]) for i in idx] for u, idx in self.by_unit.items()}

    def distance(self, i: int, j: int, max_spacing_m: float) -> float:
        if np.isnan(self.lat[i]) or np.isnan(self.lat[j]) or np.isnan(self.lon[i]) or np.isnan(self.lon[j]):
            return max_spacing_m
        return distance_m((self.lat[i], self.lon[i]), (self.lat[j], self.lon[j]))

    def max_distance(self, max_spacing_m: float) -> float:
        """An upper bound on any pair's distance: the diagonal of all positions' bounding box."""
        ok = ~(np.isnan(self.lat) | np.isnan(self.lon))
        d = 0.0
        if ok.any():
            d = distance_m((self.lat[ok].min(), self.lon[ok].min()), (self.lat[ok].max(), self.lon[ok].max()))
        return max(d, max_spacing_m) if not ok.all() else d


def match(rows: list[dict], kinds: list[str] | None = None, sound_speed: float = SOUND_SPEED,
          max_spacing_m: float = MAX_SPACING_M, session: "Session | None" = None,
          shift: dict[str, float] | None = None) -> list[Event]:
    """Group detection rows (tdoa-detect CSV rows) into events, per class. Every row ends up in one event.

    session: used for positions missing from the rows (each unit's GPS track). shift: seconds added to each
    unit's onsets (for the chance estimate); the rows themselves are not changed."""
    by_kind: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_kind[r["kind"]].append(r)
    events: list[Event] = []
    for kind in kinds or list(by_kind):
        cls = classes.get(kind)
        if cls.train:
            raise ValueError(f"{kind!r} comes in trains of near-identical sounds; matching them needs the "
                             "timing pattern (not implemented yet)")
        if kind in by_kind:
            events += _match_kind(kind, _Dets(by_kind[kind], session, shift), cls.match_slack_s, sound_speed,
                                  max_spacing_m, len(events))
    return events


def _match_kind(kind: str, D: _Dets, slack: float, c: float, max_spacing_m: float, first_id: int) -> list[Event]:
    bound = D.max_distance(max_spacing_m) / c + 2 * float(D.u.max(initial=0)) + slack
    assigned = np.zeros(len(D.rows), dtype=bool)
    order = np.lexsort((D.t, -np.nan_to_num(D.score, nan=-np.inf)))  # strongest first, then earliest

    def fits(i: int, j: int) -> bool:
        return abs(D.t[i] - D.t[j]) <= D.distance(i, j, max_spacing_m) / c + D.u[i] + D.u[j] + slack

    events = []
    for s in order:
        if assigned[s]:
            continue
        members = [int(s)]
        cands = []
        for u, idx in D.by_unit.items():
            if u == D.unit[s]:
                continue
            ts = D.times[u]
            lo, hi = bisect.bisect_left(ts, D.t[s] - bound), bisect.bisect_right(ts, D.t[s] + bound)
            cands += [i for i in idx[lo:hi] if not assigned[i] and fits(s, i)]
        cands.sort(key=lambda i: abs(D.t[i] - D.t[s]))
        have = {D.unit[s]}
        for i in cands:
            if D.unit[i] not in have and all(fits(m, i) for m in members):
                members.append(i)
                have.add(D.unit[i])
        assigned[members] = True
        events.append(Event(first_id + len(events), kind, {D.unit[i]: D.rows[i] for i in members}))
    events.sort(key=lambda e: e.t_first)
    for k, e in enumerate(events):
        e.id = first_id + k
    return events


# --- coincidence against chance ----------------------------------------------------------------------

def _day(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d") if math.isfinite(t) else "?"


def coincidence(events: list[Event]) -> dict[tuple[str, str], tuple[int, int]]:
    """{(kind, day): (detections, of which in multi-unit events)}."""
    out: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for e in events:
        for u in e.members:
            k = (e.kind, _day(e.t(u)))
            out[k][0] += 1
            out[k][1] += e.n_units > 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def chance(rows: list[dict], kinds: list[str] | None = None, shifts: tuple[float, ...] = CHANCE_SHIFTS_S,
           **kw) -> dict[tuple[str, str], float]:
    """{(kind, day): share of detections that match another unit by chance}, averaged over the shifts.

    Unit number k (in sorted order) is shifted by k * shift, so every pair of units is shifted apart."""
    units = sorted({str(r["unit"]) for r in rows}, key=_unit_key)
    acc: dict[tuple[str, str], list[float]] = defaultdict(list)
    for s in shifts:
        ev = match(rows, kinds, shift={u: k * s for k, u in enumerate(units)}, **kw)
        for key, (n, m) in coincidence(ev).items():
            acc[key].append(m / n if n else 0.0)
    return {k: float(np.mean(v)) for k, v in acc.items()}


EVENT_COLUMNS = ["event", "kind", "n_units", "units", "unit", "file", "onset", "utc_onset", "t_onset", "score",
                 "snr_db", "lat", "lon", "clock_method", "clock_uncertainty_s", "t_start", "t_end", "t_peak"]


def read_events(rows: list[dict]) -> list[Event]:
    """Events back from events.csv rows (event_rows' long format)."""
    by_id: dict[int, Event] = {}
    for r in rows:
        e = by_id.setdefault(int(r["event"]), Event(int(r["event"]), r["kind"]))
        e.members[str(r["unit"])] = r
    return [by_id[k] for k in sorted(by_id)]


def event_key(ev: Event) -> frozenset:
    """What identifies an event across re-runs (whose event numbers can change): its detections."""
    return frozenset((u, str(d.get("file", "")), str(d.get("onset", ""))) for u, d in ev.members.items())


def event_rows(events: list[Event]) -> list[dict]:
    """One row per (event, unit): the long format of events.csv."""
    out = []
    for e in events:
        units = ";".join(e.units)
        for u in e.units:
            d = e.members[u]
            out.append({"event": e.id, "kind": e.kind, "n_units": e.n_units, "units": units, "unit": u,
                        **{k: d.get(k, "") for k in EVENT_COLUMNS[5:]}})
    return out
