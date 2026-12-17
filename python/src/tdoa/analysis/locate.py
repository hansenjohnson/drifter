"""Where did a sound come from? Locate it from its delays between drifters (time differences of arrival).

A search (tdoa.analysis.search.find) gives each drifter's delay: arrival there minus arrival at the selected
drifter. A source at s makes drifter i hear it (|s - p_i| - |s - p_ref|) / c after the reference, so each
delay puts the source on one branch of a hyperbola with the two drifters as foci. Without the emission time,
N drifters give N - 1 independent delays for 2 unknowns (x, y):

  2 drifters: one hyperbola. No fix, but a rough direction.
  3 drifters: two delays, two unknowns: a fix with nothing left over to check it ("no redundancy"). The
              hyperbolas can cross twice (a mirror solution), most often with the source outside the
              triangle: both crossings are reported and the result is marked ambiguous.
  4+ drifters: overdetermined; chi-square says whether the delays agree with one position.

How (solve()):
  1. A chi-square map on a grid around the drifters (half-width max(min_half_width_m, aperture_factor x the
     array's size)). Delays are relative to one reference drifter, so they share its clock error: chi-square
     uses their full covariance (each drifter's arrival-time variance: clock uncertainty^2 + the GPS position
     error along the path / c, squared + half the correlation pick variance; the reference's variance is
     common to every delay). The likelihood exp(-chi2 / 2) is what the map shades.
  2. Its lowest local minima are refined by least squares (scipy), giving each fix a covariance and a 95%
     error ellipse (linearized: fine near the drifters, optimistic far away).
  3. Fixes whose chi-square is within AMBIGUOUS_DCHI2 of the best are reported as alternatives (ambiguous).
  4. The fix is solved again at the slowest and fastest plausible sound speed, to show how much the sound
     speed matters.
  5. A fix whose range isn't known is "unbounded" and shown as a bearing instead: one on the grid's edge, or
     whose 95% ellipse is longer than MAX_RANGE_FRACTION x its distance from the drifters' centroid (or x
     the array's size, for a source among the drifters). Far away, or with poor clocks, the ellipse becomes a
     long thin streak pointing at the drifters: the direction is known, the distance isn't. A plane-wave fit
     gives that direction (delay_i = -(p_i - p_ref) . u / c for a source far away in direction u).

The model is 2-D, with the source and the hydrophones at the same depth. A source a few metres deep and
hydrophones at 2 m change the horizontal ranges by well under a metre beyond ~50 m; closer than that, expect
errors of the order of the depth difference.

With a source at a known position (residuals_at), the residuals measure what's wrong: a sound-speed error
scales every delay alike, a clock offset shifts one drifter's. calibrate() fits both over many sounds from
known positions (struck from 2+ positions to tell them apart).

Results are plain data with as_dict() for a JSON API, like SearchResult:

    res = search.find(src, sel, settings)
    loc = locate.locate(res, src)      # from_search(res, src), then solve()
    print(locate.format_result(loc))

    uv run tdoa-find <recordings> --unit 1 --start ... --length 0.1 --band 100-3000 --locate [--source LAT,LON]
    uv run tdoa-locate calibrate <recordings> strikes.csv
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import itertools
import json
import math
import sys
from dataclasses import dataclass, field

import numpy as np
from scipy import ndimage, optimize

from . import search
from .session import distance_m, to_latlon, to_local

GRADES = ("poor", "fair", "good")
ELLIPSE_95 = math.sqrt(-2 * math.log(0.05))   # 2-D: chi-square(2) at 95% = 5.99, sqrt = 2.45
AMBIGUOUS_DCHI2 = 4.0                          # a second fix this close in chi-square is as plausible
MAX_CANDIDATES = 8                             # grid minima refined
MAX_BEARING_SIGMA_DEG = 60.0                   # a bearing less certain than this isn't shown
MAX_RANGE_FRACTION = 0.5                       # 95% ellipse semi-major / distance, beyond which: a bearing
EPS_M = 1e-3


@dataclass(frozen=True)
class Settings:
    """How to locate (the sound speed comes with the observations, from the search's settings).

    gps_sigma_m: 1-sigma error of each drifter's GPS position along the path to the source.
    pick_floor_s: the smallest correlation pick error assumed (1/(4 x bandwidth) otherwise).
    clock_sigma_s: assume this clock uncertainty for every drifter instead of what its clock says (e.g. for
    simulated recordings, whose mtime clocks are exact but claim the usual +-50 ms).
    min_grade: matches graded below this are left out."""
    gps_sigma_m: float = 3.0
    pick_floor_s: float = 5e-5
    clock_sigma_s: float | None = None
    min_grade: str = "fair"
    grid_n: int = 301
    min_half_width_m: float = 2000.0
    aperture_factor: float = 5.0

    def __post_init__(self):
        if self.min_grade not in GRADES:
            raise ValueError(f"min_grade must be one of {', '.join(GRADES)}, not {self.min_grade!r}")
        if not self.gps_sigma_m >= 0 or not self.pick_floor_s >= 0:
            raise ValueError("gps_sigma_m and pick_floor_s must be >= 0")
        if self.clock_sigma_s is not None and not self.clock_sigma_s >= 0:
            raise ValueError("clock_sigma_s must be >= 0")
        if not 21 <= self.grid_n <= 2001:
            raise ValueError("grid_n must be 21-2001")

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass
class Observations:
    """One sound's delays at the drifters that heard it, and where they were. units[0] is the reference."""
    units: list[str]
    latlon: dict[str, tuple[float, float]]
    delay_s: dict[str, float]          # arrival at the unit minus arrival at units[0] (0 for it)
    var_s2: dict[str, float]           # each unit's arrival-time variance (see module doc)
    t: float = math.nan                # GPS time of the sound
    sound_speed: float = search.SOUND_SPEED
    sound_speed_tol: float = search.SOUND_SPEED_TOL
    grades: dict[str, str] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)  # unit -> why it isn't used

    @property
    def ref(self) -> str:
        return self.units[0]

    def covariance(self) -> np.ndarray:
        """Covariance of the delays of units[1:]: the reference's variance is in every one of them."""
        v = np.array([self.var_s2[u] for u in self.units[1:]])
        return np.diag(v) + self.var_s2[self.ref]

    def as_dict(self) -> dict:
        return {"units": self.units, "reference": self.ref,
                "latlon": {u: list(p) for u, p in self.latlon.items()},
                "delay_s": self.delay_s, "sigma_s": {u: math.sqrt(v) for u, v in self.var_s2.items()},
                "t": _num(self.t), "sound_speed": self.sound_speed, "sound_speed_tol": self.sound_speed_tol,
                "grades": self.grades, "dropped": self.dropped}


@dataclass
class Fix:
    lat: float
    lon: float
    x: float                           # local metres (east, north) from the result's origin
    y: float
    chi2: float
    cov: np.ndarray                    # 2x2, m^2 (inf where a direction is unconstrained)
    residuals_s: dict[str, float]      # measured minus predicted delay
    semi_major_m: float = math.nan     # 95% ellipse
    semi_minor_m: float = math.nan
    major_bearing_deg: float = math.nan  # compass direction of the major axis

    def ellipse(self, n: int = 72) -> np.ndarray:
        """The 95% ellipse as local (x, y) points, shape (n, 2)."""
        a, b = self.semi_major_m, self.semi_minor_m
        if not (math.isfinite(a) and math.isfinite(b)):
            return np.zeros((0, 2))
        th = math.radians(self.major_bearing_deg)
        ux, uy = math.sin(th), math.cos(th)
        t = np.linspace(0, 2 * np.pi, n)
        return np.column_stack([self.x + a * np.cos(t) * ux - b * np.sin(t) * uy,
                                self.y + a * np.cos(t) * uy + b * np.sin(t) * ux])

    def as_dict(self) -> dict:
        return {"lat": self.lat, "lon": self.lon, "chi2": _num(self.chi2),
                "ellipse_95": {"semi_major_m": _num(self.semi_major_m), "semi_minor_m": _num(self.semi_minor_m),
                               "major_bearing_deg": _num(self.major_bearing_deg)},
                "residuals_s": {u: _num(v) for u, v in self.residuals_s.items()}}


@dataclass
class Hyperbola:
    """Where one pair's delay puts the source: arrival at a minus arrival at b = delay_s."""
    a: str
    b: str
    delay_s: float
    points: np.ndarray                 # (n, 2) local metres; empty if no position gives this delay

    def as_dict(self, origin) -> dict:
        lat, lon = to_latlon((self.points[:, 0], self.points[:, 1]), origin) if self.points.size else ([], [])
        return {"units": [self.a, self.b], "delay_s": self.delay_s,
                "latlon": [[float(a), float(b)] for a, b in zip(lat, lon)]}


@dataclass
class LocateResult:
    status: str                        # "ok", or why there is nothing to show
    obs: Observations | None = None
    settings: Settings = field(default_factory=Settings)
    origin: tuple[float, float] = (math.nan, math.nan)  # local (0, 0): the drifters' centroid
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)  # local metres
    fixes: list[Fix] = field(default_factory=list)     # best first
    ambiguous: bool = False
    bounded: bool = False
    dof: int = 0                       # N - 1 delays - 2 unknowns
    bearing_deg: float = math.nan      # plane-wave direction the sound came from (compass, from the centroid)
    bearing_sigma_deg: float = math.nan
    speed_shift_m: tuple[float, float] = (math.nan, math.nan)  # fix moves at the slowest, fastest sound speed
    hyperbolas: list[Hyperbola] = field(default_factory=list)
    grid_x: np.ndarray | None = field(default=None, repr=False)  # local metres
    grid_y: np.ndarray | None = field(default=None, repr=False)
    chi2: np.ndarray | None = field(default=None, repr=False)    # [ix, iy]
    half_width_m: float = math.nan
    aperture_m: float = math.nan       # the largest distance between two drifters

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def best(self) -> Fix | None:
        return self.fixes[0] if self.fixes else None

    def likelihood(self) -> np.ndarray | None:
        """exp(-(chi2 - min) / 2) on the grid, 1 at the best grid point."""
        if self.chi2 is None:
            return None
        return np.exp(-0.5 * (self.chi2 - np.nanmin(self.chi2)))

    def latlon(self, x, y):
        return to_latlon((x, y), self.origin)

    def as_dict(self, grid: bool = False) -> dict:
        d = {"status": self.status, "observations": self.obs.as_dict() if self.obs else None,
             "settings": self.settings.as_dict(), "origin": list(self.origin), "dof": self.dof,
             "fixes": [f.as_dict() for f in self.fixes], "ambiguous": self.ambiguous, "bounded": self.bounded,
             "bearing_deg": _num(self.bearing_deg), "bearing_sigma_deg": _num(self.bearing_sigma_deg),
             "speed_shift_m": [_num(v) for v in self.speed_shift_m], "aperture_m": _num(self.aperture_m),
             "hyperbolas": [h.as_dict(self.origin) for h in self.hyperbolas]}
        if grid and self.chi2 is not None:
            d["grid"] = {"x_m": self.grid_x.tolist(), "y_m": self.grid_y.tolist(),
                         "likelihood": np.round(self.likelihood(), 4).tolist()}
        return d


def _num(v):
    return float(v) if v is not None and math.isfinite(v) else None


# --- observations -------------------------------------------------------------------------------------------


def pick_sigma(bandwidth_hz: float, method: str, floor_s: float) -> float:
    """Rough 1-sigma error of a correlation peak's position: a quarter of its main lobe (about 1/B wide),
    the whole lobe for envelopes."""
    b = max(bandwidth_hz, 1.0)
    return max(floor_s, (1.0 if method == "envelope" else 0.25) / b)


def from_search(res: search.SearchResult, source: search.AudioSource,
                settings: Settings | None = None) -> Observations | str:
    """The usable delays of a search, with each drifter's position at the time of the sound. A str says
    why there are none."""
    settings = settings or Settings()
    if res.status != "ok":
        return res.status
    sel = res.selection
    t = 0.5 * (sel.t0 + sel.t1)
    c = res.settings.sound_speed
    pick = pick_sigma(sel.f_high - sel.f_low, res.method, settings.pick_floor_s)
    gps_s = settings.gps_sigma_m / c

    def var(unc: float) -> float:
        if settings.clock_sigma_s is not None:
            unc = settings.clock_sigma_s
        elif not math.isfinite(unc):
            unc = search.DEFAULT_UNCERTAINTY_S
        return unc ** 2 + gps_s ** 2 + 0.5 * pick ** 2

    ref_pos = source.position(sel.unit, t)
    if ref_pos is None:
        return f"no position for unit {sel.unit}"
    obs = Observations([sel.unit], {sel.unit: ref_pos}, {sel.unit: 0.0}, {sel.unit: var(res.uncertainty_s)}, t,
                       c, res.settings.sound_speed_tol)
    need = GRADES.index(settings.min_grade)
    for u, m in res.matches.items():
        if not m.ok:
            obs.dropped[u] = m.status
            continue
        if GRADES.index(m.grade or "poor") < need:
            obs.dropped[u] = f"{m.grade} match"
            continue
        p = source.position(u, t)
        if p is None:
            obs.dropped[u] = "no position"
            continue
        obs.units.append(u)
        obs.latlon[u], obs.delay_s[u], obs.var_s2[u], obs.grades[u] = p, m.delay_s, var(m.uncertainty_s), m.grade
    return obs


# --- solving ------------------------------------------------------------------------------------------------


def _predict(s: np.ndarray, P: np.ndarray, c: float) -> np.ndarray:
    """Delays of units 1.. relative to unit 0 for sources s (..., 2) and drifters P (N, 2): (..., N - 1)."""
    r = np.sqrt(((s[..., None, :] - P) ** 2).sum(-1)) + EPS_M
    return (r[..., 1:] - r[..., :1]) / c


def _jacobian(s: np.ndarray, P: np.ndarray, c: float) -> np.ndarray:
    """d(predicted delays)/d(x, y) at one source position: (N - 1, 2)."""
    d = s - P
    u = d / (np.sqrt((d ** 2).sum(-1))[:, None] + EPS_M)
    return (u[1:] - u[:1]) / c


def _ellipse(cov: np.ndarray) -> tuple[float, float, float]:
    """95% semi-axes and the major axis's compass bearing from a 2x2 covariance."""
    if not np.all(np.isfinite(cov)):
        return math.inf, math.inf, math.nan
    w, v = np.linalg.eigh(cov)
    w = np.maximum(w, 0.0)
    major = v[:, 1]
    return (ELLIPSE_95 * math.sqrt(w[1]), ELLIPSE_95 * math.sqrt(w[0]),
            math.degrees(math.atan2(major[0], major[1])) % 180.0)


def _refine(s0, P, d, W, c, half) -> tuple[np.ndarray, float, np.ndarray]:
    """Least-squares fix from s0: (position, chi2, covariance)."""
    def fun(s):
        return W @ (d - _predict(s, P, c))

    def jac(s):
        return -W @ _jacobian(s, P, c)

    lim = 3 * half
    r = optimize.least_squares(fun, np.clip(s0, -lim + 1, lim - 1), jac=jac, bounds=([-lim, -lim], [lim, lim]),
                               x_scale=max(half / 100, 1.0), xtol=1e-10, ftol=1e-12, gtol=1e-12)
    J = jac(r.x)
    jtj = J.T @ J
    if np.linalg.cond(jtj) > 1e12:
        cov = np.full((2, 2), math.inf)
    else:
        cov = np.linalg.inv(jtj)
    return r.x, float(np.sum(r.fun ** 2)), cov


def _hyperbola(pa, pb, k_m: float, reach: float, n: int = 241) -> np.ndarray:
    """Points with |s - pa| - |s - pb| = k_m, out to about reach from the foci's midpoint."""
    pa, pb = np.asarray(pa, float), np.asarray(pb, float)
    D = float(np.hypot(*(pa - pb)))
    if D < EPS_M or abs(k_m) >= D:
        return np.zeros((0, 2))
    e = (pa - pb) / D
    w_dir = np.array([-e[1], e[0]])
    f, a = D / 2, k_m / 2
    b = math.sqrt(f * f - a * a)
    s_max = math.asinh(max(reach, 1.0) / max(b, 1e-6))
    s = np.linspace(-s_max, s_max, n)
    u, w = -a * np.cosh(s), b * np.sinh(s)
    return (pa + pb) / 2 + u[:, None] * e + w[:, None] * w_dir


def bearing(P: np.ndarray, d: np.ndarray, cov: np.ndarray, c: float) -> tuple[float, float]:
    """Plane-wave direction the sound came from (compass degrees) and its 1-sigma, from delays d of units
    1.. relative to unit 0. Needs 2+ delays from drifters not all in a line."""
    A = -(P[1:] - P[0])  # d = A @ v, v = u / c (slowness toward the source)
    if A.shape[0] < 2 or np.linalg.matrix_rank(A, tol=1e-3) < 2:
        return math.nan, math.nan
    Ci = np.linalg.inv(cov)
    N = A.T @ Ci @ A
    v = np.linalg.solve(N, A.T @ Ci @ d)
    cv = np.linalg.inv(N)
    th = math.atan2(v[0], v[1])
    g = np.array([v[1], -v[0]]) / max(float(v @ v), 1e-30)  # d(theta)/d(v)
    return math.degrees(th) % 360.0, math.degrees(math.sqrt(max(float(g @ cv @ g), 0.0)))


def solve(obs: Observations, settings: Settings | None = None) -> LocateResult:
    """Locate one sound (see the module doc)."""
    settings = settings or Settings()
    n = len(obs.units)
    if n < 2:
        return LocateResult(f"heard on {n} drifter{'s' if n != 1 else ''}: need 2+", obs, settings)
    lats = [obs.latlon[u][0] for u in obs.units]
    lons = [obs.latlon[u][1] for u in obs.units]
    origin = (float(np.mean(lats)), float(np.mean(lons)))
    P = np.array([to_local(obs.latlon[u], origin) for u in obs.units], float)
    d = np.array([obs.delay_s[u] for u in obs.units[1:]], float)
    C = obs.covariance()
    W = np.linalg.inv(np.linalg.cholesky(C))  # whitening: W @ r has unit covariance
    c = obs.sound_speed
    aperture = max(distance_m(obs.latlon[a], obs.latlon[b]) for a, b in itertools.combinations(obs.units, 2))
    half = max(settings.min_half_width_m, settings.aperture_factor * aperture)
    res = LocateResult("ok", obs, settings, origin, {u: tuple(p) for u, p in zip(obs.units, P)},
                       dof=n - 3, half_width_m=half, aperture_m=aperture)

    # every pair's hyperbola
    for i, j in itertools.combinations(range(n), 2):
        dij = obs.delay_s[obs.units[i]] - obs.delay_s[obs.units[j]]
        res.hyperbolas.append(Hyperbola(obs.units[i], obs.units[j], dij, _hyperbola(P[i], P[j], dij * c, 1.5 * half)))

    # chi-square map
    g = np.linspace(-half, half, settings.grid_n)
    X, Y = np.meshgrid(g, g, indexing="ij")
    S = np.stack([X, Y], -1)
    R = (d - _predict(S, P, c)) @ W.T
    chi2 = (R ** 2).sum(-1)
    res.grid_x, res.grid_y, res.chi2 = g, g, chi2
    if n == 2:
        return res  # one hyperbola: no fix

    # refine the lowest local minima
    mins = (ndimage.minimum_filter(chi2, size=5, mode="nearest") == chi2)
    idx = np.argwhere(mins)
    idx = idx[np.argsort(chi2[mins])][:MAX_CANDIDATES]
    cell = g[1] - g[0]
    found: list[tuple[np.ndarray, float, np.ndarray]] = []
    for ix, iy in idx:
        s, x2, cov = _refine(np.array([g[ix], g[iy]]), P, d, W, c, half)
        if any(np.hypot(*(s - f[0])) < max(2 * cell, 1.0) for f in found):
            continue
        found.append((s, x2, cov))
    found.sort(key=lambda f: f[1])
    best_x2 = found[0][1]
    # alternatives must lie on the grid: least squares can run far off it along a flat valley
    alts = [f for f in found[1:] if f[1] - best_x2 < AMBIGUOUS_DCHI2 and np.all(np.abs(f[0]) <= half)]
    for s, x2, cov in [found[0]] + alts:
        lat, lon = to_latlon(s, origin)
        a, b, th = _ellipse(cov)
        pred = _predict(s, P, c)
        resid = {u: float(r) for u, r in zip(obs.units[1:], d - pred)}
        res.fixes.append(Fix(float(lat), float(lon), float(s[0]), float(s[1]), x2, cov, resid, a, b, th))
    res.ambiguous = len(res.fixes) > 1

    best = res.fixes[0]
    edge = 0.98 * half
    scale = max(math.hypot(best.x, best.y), aperture)  # the origin is the drifters' centroid
    res.bounded = (abs(best.x) < edge and abs(best.y) < edge and math.isfinite(best.semi_major_m)
                   and best.semi_major_m <= MAX_RANGE_FRACTION * scale)
    res.bearing_deg, res.bearing_sigma_deg = bearing(P, d, C, c)

    # how far the fix moves at the slowest and fastest plausible sound speed
    sb = np.array([best.x, best.y])
    shifts = []
    for cc in (c - obs.sound_speed_tol, c + obs.sound_speed_tol):
        if obs.sound_speed_tol <= 0:
            shifts.append(0.0)
            continue
        s, _, _ = _refine(sb, P, d, W, cc, half)
        shifts.append(float(np.hypot(*(s - sb))))
    res.speed_shift_m = (shifts[0], shifts[1])
    return res


def locate(res: search.SearchResult, source: search.AudioSource, settings: Settings | None = None) -> LocateResult:
    """from_search, then solve."""
    obs = from_search(res, source, settings)
    if isinstance(obs, str):
        return LocateResult(obs, None, settings or Settings())
    return solve(obs, settings)


def residuals_at(obs: Observations, latlon: tuple[float, float], sound_speed: float | None = None) -> dict[str, float]:
    """Measured minus predicted delay for each non-reference unit, with the source at latlon (e.g. where a
    test sound was made)."""
    c = sound_speed or obs.sound_speed
    origin = obs.latlon[obs.ref]
    P = np.array([to_local(obs.latlon[u], origin) for u in obs.units], float)
    s = np.array(to_local(latlon, origin), float)
    pred = _predict(s, P, c)
    return {u: obs.delay_s[u] - float(p) for u, p in zip(obs.units[1:], pred)}


# --- calibration from sounds at known positions -------------------------------------------------------------

REJECT_SIGMA = 5.0  # calibrate(): drop delays this many robust standard deviations out


@dataclass
class Calibration:
    status: str
    sound_speed: float = math.nan
    sound_speed_sigma: float = math.nan
    reference: str = ""                # offsets are relative to this unit's clock
    offsets_s: dict[str, float] = field(default_factory=dict)       # unit clock minus the reference's
    offsets_sigma_s: dict[str, float] = field(default_factory=dict)
    n_delays: int = 0
    rms_s: float = math.nan            # residual after the fit (delays kept)
    residuals_s: list[dict[str, float]] = field(default_factory=list)  # per sound, per unit (rejected ones too)
    rejected: list[tuple[int, str]] = field(default_factory=list)      # (sound index, unit) left out of the fit

    def as_dict(self) -> dict:
        return {"status": self.status, "sound_speed": _num(self.sound_speed),
                "sound_speed_sigma": _num(self.sound_speed_sigma), "reference": self.reference,
                "offsets_s": self.offsets_s, "offsets_sigma_s": self.offsets_sigma_s, "n_delays": self.n_delays,
                "rms_s": _num(self.rms_s), "residuals_s": self.residuals_s,
                "rejected": [{"sound": k, "unit": u} for k, u in self.rejected]}


def calibrate(observations: list[Observations], sources: list[tuple[float, float]],
              fit_offsets: bool = True, reference: str | None = None,
              reject_sigma: float | None = REJECT_SIGMA) -> Calibration:
    """Fit the sound speed and (if fit_offsets) a constant clock offset per unit to sounds made at known
    positions. Each delay is modelled as (r_i - r_ref) / c + o_i - o_ref, which is linear in 1 / c and the
    offsets. Offsets are relative to `reference` (default: the first unit, sorted). Sigmas are scaled by the
    fit's reduced chi-square when there are spare degrees of freedom.

    Strikes from one position can't tell a sound-speed error from clock offsets (with 3 drifters): strike
    from 2+ positions, or fit_offsets=False.

    Outliers (a wrong match, a mislabelled position) are left out: after each fit, delays whose residual over
    their sigma is more than reject_sigma robust standard deviations (1.4826 x the median absolute residual
    over sigma) from zero are dropped and the fit repeated, until none are. None or 0 keeps every delay."""
    units = sorted({u for o in observations for u in o.units})
    if not observations or len(units) < 2:
        return Calibration("need sounds heard on 2+ drifters")
    reference = reference or units[0]
    free = [u for u in units if u != reference] if fit_offsets else []
    rows, ys, ws, keys = [], [], [], []
    for k, (o, src) in enumerate(zip(observations, sources)):
        r = {u: distance_m(o.latlon[u], src) for u in o.units}  # the same in every sound's frame
        for u in o.units[1:]:
            row = np.zeros(1 + len(free))
            row[0] = r[u] - r[o.ref]
            if u in free:
                row[1 + free.index(u)] += 1.0
            if o.ref in free:
                row[1 + free.index(o.ref)] -= 1.0
            rows.append(row)
            ys.append(o.delay_s[u])
            ws.append(1.0 / math.sqrt(o.var_s2[u] + o.var_s2[o.ref]))
            keys.append((k, u))
    A_all, y_all, w_all = np.array(rows), np.array(ys), np.array(ws)
    keep = np.ones(len(y_all), bool)
    cal = Calibration("ok", reference=reference)
    for _ in range(20):
        A, y, w = A_all[keep], y_all[keep], w_all[keep]
        Aw, yw = A * w[:, None], y * w
        sv = np.linalg.svd(Aw / np.maximum(np.linalg.norm(Aw, axis=0), 1e-300), compute_uv=False)
        if sv[-1] < 1e-6 * sv[0]:  # scale-free: columns normalized
            cal.status = ("can't separate the sound speed from the clock offsets: use sounds from 2+ positions, "
                          "or fit the sound speed only" if fit_offsets else
                          "the sounds don't constrain the sound speed")
            return cal
        p, *_ = np.linalg.lstsq(Aw, yw, rcond=None)
        z = (y_all - A_all @ p) * w_all
        if not reject_sigma:
            break
        scale = 1.4826 * float(np.median(np.abs(z[keep])))
        new = np.abs(z) <= reject_sigma * scale if scale > 0 else keep
        new &= keep  # once out, stays out
        if new.sum() == keep.sum() or new.sum() <= A_all.shape[1]:
            break
        keep = new
    r_all = y_all - A_all @ p
    r = r_all[keep]
    cal.n_delays = int(keep.sum())
    cal.rejected = [keys[i] for i in np.flatnonzero(~keep)]
    dof = len(y) - A.shape[1]
    chi2 = float(np.sum((r * w) ** 2))
    cov = np.linalg.inv(Aw.T @ Aw) * (chi2 / dof if dof > 0 else 1.0)
    slow, slow_sigma = p[0], math.sqrt(cov[0, 0])
    cal.sound_speed = 1.0 / slow
    cal.sound_speed_sigma = slow_sigma / slow ** 2
    cal.offsets_s = {reference: 0.0} | {u: float(v) for u, v in zip(free, p[1:])}
    cal.offsets_sigma_s = {reference: 0.0} | {u: math.sqrt(cov[1 + i, 1 + i]) for i, u in enumerate(free)}
    cal.rms_s = float(np.sqrt(np.mean(r ** 2)))
    cal.residuals_s = [{} for _ in observations]
    for (k, u), v in zip(keys, r_all):
        cal.residuals_s[k][u] = float(v)
    return cal


# --- text ---------------------------------------------------------------------------------------------------


def _m(v: float) -> str:
    return f"{v:.1f}" if v < 10 else f"{v:.0f}"


def summary(loc: LocateResult) -> str:
    """One line for the GUI and the command line."""
    if not loc.ok:
        return f"Locate: {loc.status}"
    o = loc.obs
    n = len(o.units)
    if n == 2:
        return (f"Locate: only U{o.units[0]} and U{o.units[1]} heard it: the source is on their hyperbola "
                f"({o.delay_s[o.units[1]] * 1e3:+.1f} ms)")
    best = loc.best
    if not loc.bounded:
        if math.isfinite(loc.bearing_deg) and loc.bearing_sigma_deg <= MAX_BEARING_SIGMA_DEG:
            txt = (f"Bearing {loc.bearing_deg:.0f}° ± {loc.bearing_sigma_deg:.0f}° from the drifters "
                   f"(range unknown: too far, or too uncertain for these drifters and clocks)")
        else:
            txt = ("Locate: no range or direction (the delays' uncertainty is too large for these drifter "
                   "positions)")
        if o.dropped:
            txt += " · not used: " + ", ".join(f"U{u} ({why})" for u, why in o.dropped.items())
        return txt
    txt = f"Fix {best.lat:.5f}, {best.lon:.5f} ± {_m(best.semi_major_m)} × {_m(best.semi_minor_m)} m (95%)"
    if loc.ambiguous:
        alts = "; ".join(f"{f.lat:.5f}, {f.lon:.5f}" for f in loc.fixes[1:])
        txt += f" · ⚠ also fits: {alts}"
    txt += " · no redundancy (3 drifters)" if loc.dof == 0 else f" · χ² {best.chi2:.1f} on {loc.dof} dof"
    lo, hi = loc.speed_shift_m
    if math.isfinite(lo):
        txt += f" · ±{o.sound_speed_tol:.0f} m/s moves it {_m(max(lo, hi))} m"
    if o.dropped:
        txt += " · not used: " + ", ".join(f"U{u} ({why})" for u, why in o.dropped.items())
    return txt


def format_result(loc: LocateResult, known: tuple[float, float] | None = None) -> str:
    lines = [summary(loc)]
    if loc.obs is not None and loc.ok:
        o = loc.obs
        lines.append(f"  reference U{o.ref}; sound speed {o.sound_speed:.0f} ± {o.sound_speed_tol:.0f} m/s; "
                     f"delay sigmas " + ", ".join(f"U{u} {math.sqrt(o.var_s2[u] + o.var_s2[o.ref]) * 1e3:.2f} ms"
                                                  for u in o.units[1:]))
        for k, f in enumerate(loc.fixes):
            res = ", ".join(f"U{u} {v * 1e3:+.3f} ms" for u, v in f.residuals_s.items())
            lines.append(f"  {'fix' if k == 0 else 'alt'} {f.lat:.6f}, {f.lon:.6f}  chi2 {f.chi2:.2f}  "
                         f"ellipse {f.semi_major_m:.1f} x {f.semi_minor_m:.1f} m @ {f.major_bearing_deg:.0f}°  "
                         f"residuals {res}")
        if math.isfinite(loc.bearing_deg):
            lines.append(f"  plane-wave bearing {loc.bearing_deg:.1f}° ± {loc.bearing_sigma_deg:.1f}°")
        if known is not None:
            r = residuals_at(o, known)
            lines.append(f"  at the known source {known[0]:.6f}, {known[1]:.6f}: residuals "
                         + ", ".join(f"U{u} {v * 1e3:+.3f} ms" for u, v in r.items()))
            if loc.best is not None:
                lines.append(f"  fix is {distance_m((loc.best.lat, loc.best.lon), known):.1f} m from it")
    return "\n".join(lines)


# --- command line -------------------------------------------------------------------------------------------


def parse_latlon(s: str) -> tuple[float, float]:
    lat, lon = (float(v) for v in s.replace(" ", "").split(","))
    return lat, lon


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--gps-sigma", type=float, default=Settings.gps_sigma_m, help="m, 1 sigma (default %(default)g)")
    ap.add_argument("--clock-sigma", type=float,
                    help="s: assume this clock uncertainty for every drifter (default: what each clock says)")
    ap.add_argument("--min-grade", choices=GRADES, default=Settings.min_grade,
                    help="leave out matches graded below this (default %(default)s)")


def settings_from(a: argparse.Namespace) -> Settings:
    return Settings(gps_sigma_m=a.gps_sigma, clock_sigma_s=a.clock_sigma, min_grade=a.min_grade)


def main(argv: list[str] | None = None) -> int:
    from .io import DEFAULT_UNIT, scan
    from .session import Session
    ap = argparse.ArgumentParser(prog="tdoa-locate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    cal = sub.add_parser("calibrate", help="fit the sound speed and clock offsets to sounds at known positions")
    cal.add_argument("recordings", help="deployment folder(s), comma-separated")
    cal.add_argument("strikes", help="CSV with columns unit, start, length, f_low, f_high, lat, lon (one row "
                                     "per sound: the unit to select it on, its start (POSIX s or ISO UTC), and "
                                     "where it was made)")
    cal.add_argument("--speed-only", action="store_true", help="fit the sound speed only (trust the clocks)")
    cal.add_argument("--reference", help="unit the clock offsets are relative to (default: first)")
    cal.add_argument("--reject", type=float, default=REJECT_SIGMA,
                     help="leave out delays this many robust standard deviations out (default %(default)g; 0 keeps all)")
    cal.add_argument("--method", choices=search.METHODS, default="whiten")
    cal.add_argument("--sound-speed", type=float, default=search.SOUND_SPEED,
                     help="m/s, for the search window (default %(default)g)")
    cal.add_argument("--sound-speed-tol", type=float, default=search.SOUND_SPEED_TOL)
    cal.add_argument("--clock", default="best", help="clock method (see tdoa-detect --clock)")
    cal.add_argument("--default-unit", default=DEFAULT_UNIT)
    cal.add_argument("--json", action="store_true")
    add_arguments(cal)
    a = ap.parse_args(argv)

    recs = []
    for root in a.recordings.split(","):
        recs += scan(root, default_unit=a.default_unit)
    if not recs:
        ap.error("no recordings found")
    src = search.SessionSource(Session(recs, clock_method=a.clock))
    sset = search.Settings(a.method, a.sound_speed, a.sound_speed_tol)
    lset = settings_from(a)
    obs_list, sources, out = [], [], []
    with open(a.strikes, newline="") as f:
        for row in csv.DictReader(f):
            if not (row.get("lat") or "").strip() or not (row.get("lon") or "").strip():
                out.append({"start": row["start"], "unit": row["unit"].strip(), "status": "no known position"})
                if not a.json:
                    print(f"{row['start']} U{row['unit'].strip()}: no known position, skipped")
                continue
            t0 = search.parse_time(row["start"])
            sel = search.Selection(row["unit"].strip(), t0, t0 + float(row["length"]), float(row["f_low"]),
                                   float(row["f_high"]))
            known = (float(row["lat"]), float(row["lon"]))
            res = search.find(src, sel, sset)
            obs = from_search(res, src, lset)
            if isinstance(obs, str) or len(obs.units) < 2:
                why = obs if isinstance(obs, str) else "found on no other drifter"
                out.append({"start": row["start"], "unit": sel.unit, "status": why})
                if not a.json:
                    print(f"{row['start']} U{sel.unit}: {why}")
                continue
            obs_list.append(obs)
            sources.append(known)
            r = residuals_at(obs, known)
            out.append({"start": row["start"], "unit": sel.unit, "status": "ok", "observations": obs.as_dict(),
                        "residuals_at_source_s": r})
            if not a.json:
                print(f"{row['start']} U{sel.unit}: " + ", ".join(
                    f"U{u} {obs.delay_s[u] * 1e3:+.3f} ms (resid {r[u] * 1e3:+.3f})" for u in obs.units[1:]))
    c = calibrate(obs_list, sources, fit_offsets=not a.speed_only, reference=a.reference, reject_sigma=a.reject)
    if a.json:
        print(json.dumps({"sounds": out, "calibration": c.as_dict()}, indent=2))
    elif c.status != "ok":
        print(c.status)
    else:
        print(f"sound speed {c.sound_speed:.1f} ± {c.sound_speed_sigma:.1f} m/s from {c.n_delays} delays, "
              f"residual rms {c.rms_s * 1e3:.3f} ms")
        if c.rejected:
            starts = [o["start"] for o in out if o["status"] == "ok"]
            print(f"  left out {len(c.rejected)} outlying delays: " + ", ".join(
                f"{starts[k]} U{u} ({c.residuals_s[k][u] * 1e3:+.1f} ms)" for k, u in c.rejected))
        for u, v in c.offsets_s.items():
            if u != c.reference:
                print(f"  U{u} clock minus U{c.reference}: {v * 1e3:+.3f} ± {c.offsets_sigma_s[u] * 1e3:.3f} ms")
    return 0 if c.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
