"""The sounds picked out on the real-time listening page, and where they came from.

A sound is a box drawn on one drifter's spectrogram: a stretch of time and a band. localize() looks for it on
the other drifters (tdoa.analysis.search, over the last hour's audio) and works out where it was made
(tdoa.analysis.locate). The box can be changed, and localized again, for as long as the audio is in memory.

The list belongs to the base station, so every browser sees the same one. It is kept in sounds.json next to the
recordings; sounds of the simulated feed are not, and go with it.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from .hub import Hub

MAX_SOUNDS = 500
MIN_S, MAX_S = 0.02, 30.0        # as search.MIN_SELECTION_S, MAX_SELECTION_S
MIN_BAND_HZ = 1.0
CLOCK_SIGMA_S = {"gps": 50e-6, "system": 0.05, "arrival": 1.0}  # how far off each clock (spectro.py) may be
VERSION = 1


class SoundError(Exception):
    """Something the user can do something about."""


class HubSource:
    """search.AudioSource over the audio in memory: the real drifters', or the simulated feed's."""

    def __init__(self, hub: Hub, sim=None):
        self.hub, self.sim = hub, sim
        self.audio = dict((sim or hub).audio)
        self._units = [u for u in (list(sim.units) if sim else hub.units()) if u in self.audio]

    def units(self) -> list[str]:
        return self._units

    def clip(self, unit: str, t0: float, t1: float):
        from ..analysis.search import Clip
        c = self.audio[unit].clip(t0, t1) if unit in self._units else None
        if c is None:
            return None
        x, valid, start, fs, clocks = c
        worst = max(clocks, key=CLOCK_SIGMA_S.get)
        return Clip(x, fs, start, valid, worst, CLOCK_SIGMA_S[worst])

    def position(self, unit: str, t: float) -> tuple[float, float] | None:
        return (self.sim or self.hub).position(unit, t)


@dataclass
class Sound:
    id: int
    unit: str
    t0: float
    t1: float
    f_low: float
    f_high: float
    created: float
    result: dict | None = None        # of localize(): see _result
    sim: object = field(default=None, repr=False)  # the Simulator it was heard on, if any

    def box(self) -> dict:
        return {k: getattr(self, k) for k in ("unit", "t0", "t1", "f_low", "f_high")}


def _clean(v):
    """JSON has no nan or infinity, and numpy's numbers are not its numbers."""
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, np.ndarray)):
        return [_clean(x) for x in v]
    if isinstance(v, (float, np.floating)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, np.integer):
        return int(v)
    return v


class Sounds:
    def __init__(self, hub: Hub, path: str | None = None):
        self.hub, self.path = hub, path
        self.sounds: dict[int, Sound] = {}
        self.next_id = 1
        self._rev = 1
        self.lock = threading.RLock()
        self.searching = threading.Lock()  # one search at a time: receiving and recording come first
        self._load()

    # --- the list ---------------------------------------------------------------------

    @property
    def rev(self) -> int:
        """Changes whenever the list does."""
        with self.lock:
            gone = [s.id for s in self.sounds.values() if s.sim is not None and s.sim is not self.hub.sim]
            for i in gone:  # the simulated feed they were heard on has been switched off
                del self.sounds[i]
            if gone:
                self._rev += 1
            return self._rev

    def list(self) -> dict:
        rev = self.rev
        with self.lock:
            return {"rev": rev, "sounds": [self._brief(s) for s in sorted(self.sounds.values(), key=lambda s: -s.t0)]}

    def get(self, sound_id: int) -> dict:
        """One sound with all there is to draw of it on the map."""
        s = self._find(sound_id)
        return {**self._brief(s), "detail": s.result["detail"] if s.result else None}

    def _find(self, sound_id: int) -> Sound:
        self.rev  # drops what is gone
        with self.lock:
            s = self.sounds.get(sound_id)
        if s is None:
            raise KeyError(sound_id)
        return s

    def _brief(self, s: Sound) -> dict:
        r = s.result
        return {"id": s.id, **s.box(), "simulated": s.sim is not None, "audio": self._has_audio(s),
                "localized": r is not None, "matches": r["matches"] if r else [], "where": r["where"] if r else None}

    def _has_audio(self, s: Sound) -> bool:
        """Is it (still) there to be seen, heard and searched for?"""
        if s.sim is not None and s.unit not in s.sim.units:
            return False
        au = (s.sim or self.hub).audio.get(s.unit)
        return au is not None and au.range(s.t0, s.t1).valid > 0

    # --- changes ------------------------------------------------------------------------

    def add(self, box: dict) -> dict:
        unit = str(box.get("unit"))
        sim = self.hub.sim if self.hub.simulated(unit) else None
        if unit not in self.hub.units():
            raise SoundError(f"no drifter {unit}")
        with self.lock:
            s = self._check(Sound(self.next_id, unit, *self._numbers(box), time.time(), sim=sim))
            self.next_id += 1
            self.sounds[s.id] = s
            for old in sorted(self.sounds.values(), key=lambda x: x.created)[:-MAX_SOUNDS]:
                del self.sounds[old.id]
            self._changed(s)
            return self._brief(s)

    def edit(self, sound_id: int, box: dict) -> dict:
        """Change its box: what was found with the old one goes."""
        s = self._find(sound_id)
        with self.lock:
            new = self._check(Sound(s.id, s.unit, *self._numbers({**s.box(), **box}), s.created, sim=s.sim))
            if new.box() != s.box():
                s.t0, s.t1, s.f_low, s.f_high, s.result = new.t0, new.t1, new.f_low, new.f_high, None
                self._changed(s)
            return self._brief(s)

    def remove(self, sound_id: int) -> None:
        s = self._find(sound_id)
        with self.lock:
            self.sounds.pop(sound_id, None)
            self._changed(s)

    @staticmethod
    def _numbers(box: dict) -> list[float]:
        try:
            v = [float(box[k]) for k in ("t0", "t1", "f_low", "f_high")]
        except (KeyError, TypeError, ValueError):
            raise SoundError("a sound needs t0, t1, f_low and f_high") from None
        if not all(map(math.isfinite, v)):
            raise SoundError("t0, t1, f_low and f_high must be numbers")
        return [min(v[0], v[1]), max(v[0], v[1]), max(0.0, min(v[2], v[3])), max(v[2], v[3])]

    def _check(self, s: Sound) -> Sound:
        if not MIN_S <= s.t1 - s.t0 <= MAX_S:
            raise SoundError(f"select between {1e3 * MIN_S:.0f} ms and {MAX_S:.0f} s")
        if s.f_high - s.f_low < MIN_BAND_HZ:
            raise SoundError(f"select a band at least {MIN_BAND_HZ:.0f} Hz wide")
        if not self._has_audio(s):
            raise SoundError(f"no audio from drifter {s.unit} there")
        return s

    # --- where it came from -----------------------------------------------------------------

    def localize(self, sound_id: int) -> dict:
        """Find it on the other drifters and locate it. Takes up to a few seconds: not for the event loop."""
        from ..analysis import locate, search  # (scipy: a second or two the first time, and only needed here)
        s = self._find(sound_id)
        with self.searching:
            box = s.box()
            if not self._has_audio(s):
                raise SoundError("its audio is no longer in memory, so it can't be searched for")
            source = HubSource(self.hub, s.sim)
            sel = search.Selection(s.unit, s.t0, s.t1, s.f_low, s.f_high)
            found = search.find(source, sel)
            loc = locate.locate(found, source)
            truth = s.sim.truth(s.unit, s.t0, s.t1) if s.sim else None
            result = _clean(_result(found, loc, truth))
        with self.lock:
            if self.sounds.get(sound_id) is not s:
                raise KeyError(sound_id)
            if s.box() != box:
                raise SoundError("the box was changed meanwhile: localize it again")
            s.result = result
            self._changed(s)
            return self._brief(s)

    # --- sounds.json ----------------------------------------------------------------------------

    def _changed(self, s: Sound) -> None:
        self._rev += 1
        if s.sim is None:
            self._save()

    def _save(self) -> None:
        if not self.path:
            return
        keep = [{"id": s.id, **s.box(), "created": s.created, "result": s.result}
                for s in self.sounds.values() if s.sim is None]
        tmp = f"{self.path}.tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"version": VERSION, "next_id": self.next_id, "sounds": keep}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"sounds.json: {e}", flush=True)

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                d = json.load(f)
            if d["version"] != VERSION:
                raise ValueError(f"version {d['version']}")
            self.sounds = {s["id"]: Sound(**s) for s in d["sounds"]}
            self.next_id = max([int(d["next_id"]), *(i + 1 for i in self.sounds)])
        except (OSError, ValueError, KeyError, TypeError) as e:  # keep it, and start a new one
            print(f"sounds.json could not be read ({e!r}): set aside", flush=True)
            self.sounds = {}
            try:
                os.replace(self.path, f"{self.path}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
            except OSError:
                pass


def _result(found, loc, truth) -> dict:
    """What the pages need of a search and its location.

    matches: each other drifter's {unit, status, delay_s, peak, grade, used (in the location)}.
    where:   {kind, ...}: "fix" (lat, lon and its 95% ellipse), "bearing" (too far for a range), "curve" (two
             drifters: somewhere on a hyperbola) or "none" (reason says why).
    detail:  for the map: where the drifters were, each pair's hyperbola, each fix's ellipse."""
    from ..analysis import locate
    from ..analysis.session import distance_m
    obs = loc.obs
    used = obs.units if obs else []
    where = {"kind": "none", "units": used, "dropped": obs.dropped if obs else {}}
    best = loc.best
    curves = [h for h in loc.hyperbolas if h.points.size]
    if found.status != "ok":
        where["reason"] = found.status
    elif not loc.ok:
        where["reason"] = loc.status
    elif best is None:
        if curves:
            where["kind"] = "curve"
        else:
            where["reason"] = "the delay is longer than sound takes between the two drifters"
    elif loc.bounded:
        where |= {"kind": "fix", "lat": best.lat, "lon": best.lon, "semi_major_m": best.semi_major_m,
                  "semi_minor_m": best.semi_minor_m, "ambiguous": loc.ambiguous, "dof": loc.dof,
                  "chi2": best.chi2, "speed_shift_m": max(loc.speed_shift_m),
                  "speed_tol": obs.sound_speed_tol}
        if truth:
            where["truth_m"] = distance_m(truth, (best.lat, best.lon))
    elif math.isfinite(loc.bearing_deg) and loc.bearing_sigma_deg <= locate.MAX_BEARING_SIGMA_DEG:
        where |= {"kind": "bearing", "bearing_deg": loc.bearing_deg, "bearing_sigma_deg": loc.bearing_sigma_deg}
    else:
        where["reason"] = "the delays are too uncertain for where the drifters were"
    detail = None
    if where["kind"] != "none":
        def ring(f):
            e = f.ellipse()
            return np.column_stack(loc.latlon(e[:, 0], e[:, 1])) if len(e) else []
        detail = {"reference": obs.ref, "origin": loc.origin, "aperture_m": loc.aperture_m, "truth": truth,
                  "sound_speed": obs.sound_speed, "sound_speed_tol": obs.sound_speed_tol,
                  "drifters": [{"unit": u, "lat": p[0], "lon": p[1], "grade": obs.grades.get(u)}
                               for u, p in obs.latlon.items()],
                  "fixes": [{"lat": f.lat, "lon": f.lon, "ellipse": ring(f)} for f in loc.fixes] if loc.bounded else [],
                  "hyperbolas": [h.as_dict(loc.origin) for h in curves]}
    return {"at": time.time(), "where": where, "detail": detail,
            "matches": [{"unit": m.unit, "status": m.status, "delay_s": m.delay_s, "peak": m.peak, "psr": m.psr,
                         "grade": m.grade, "used": m.unit in used} for m in found.matches.values()]}
