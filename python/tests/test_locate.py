import json
import math

import numpy as np
import pytest

from tdoa.analysis import locate, search, sim
from tdoa.analysis.session import distance_m

from test_search import Memory

O = sim.DEFAULT_ORIGIN


def ll(xy):
    lat, lon = sim.to_latlon(xy, O)
    return float(lat), float(lon)


def obs_for(xy, src, c=1500.0, sigma=1e-4, tol=60.0, errors=None, offsets=None):
    """Observations of a source at src (local m) by drifters at xy, reference first. errors: per-unit
    arrival-time errors; offsets: per-unit clock offsets (both s)."""
    units = [str(i + 1) for i in range(len(xy))]
    toa = np.array([math.dist(p, src) / c for p in xy])
    if errors is not None:
        toa = toa + errors
    if offsets is not None:
        toa = toa + np.array([offsets.get(u, 0.0) for u in units])
    return locate.Observations(units, {u: ll(p) for u, p in zip(units, xy)},
                               {u: float(toa[i] - toa[0]) for i, u in enumerate(units)},
                               {u: sigma ** 2 for u in units}, 0.0, c, tol)


@pytest.mark.parametrize("xy, src", [
    (sim.triangle(300), (20.0, 30.0)),
    (sim.triangle(300), (-150.0, -260.0)),
    (sim.grid(2, 2, 300), (500.0, -200.0)),
    (sim.line(3, 400), (100.0, 350.0)),
])
def test_exact_delays_give_the_source(xy, src):
    loc = locate.solve(obs_for(xy, src))
    assert loc.ok and loc.bounded
    assert loc.dof == len(xy) - 3
    truth = ll(src)
    assert min(distance_m((f.lat, f.lon), truth) for f in loc.fixes) < 1.0
    assert all(abs(v) < 1e-6 for v in loc.fixes[0].residuals_s.values()) or loc.ambiguous
    for h in loc.hyperbolas:  # every pair's hyperbola holds that pair's delay
        a, b = loc.positions[h.a], loc.positions[h.b]
        r = np.hypot(*(h.points - a).T) - np.hypot(*(h.points - b).T)
        assert np.allclose(r / 1500.0, h.delay_s, atol=1e-7)


def test_line_array_reports_its_mirror_image():
    """Drifters in a line can't tell which side the source is on: both fixes, marked ambiguous."""
    loc = locate.solve(obs_for(sim.line(3, 400), (100.0, 350.0)))
    assert loc.ambiguous and len(loc.fixes) == 2
    ys = sorted(f.y for f in loc.fixes)
    assert ys[0] == pytest.approx(-ys[1], abs=1.0)


def test_ellipse_covers_the_truth_95_percent():
    rng = np.random.default_rng(7)
    xy, src, sigma = sim.grid(2, 2, 300), (60.0, -40.0), 2e-4
    inside = 0
    trials = 200
    for _ in range(trials):
        o = obs_for(xy, src, sigma=sigma, errors=rng.normal(0, sigma, 4))
        loc = locate.solve(o, locate.Settings(grid_n=101))
        f = loc.best
        tx, ty = sim.to_local(ll(src), loc.origin)
        e = np.array([tx - f.x, ty - f.y])
        inside += float(e @ np.linalg.inv(f.cov) @ e) <= locate.ELLIPSE_95 ** 2
    assert 0.90 <= inside / trials <= 0.99


def test_far_source_gives_a_bearing_not_a_range():
    src = (8000.0 * math.sin(math.radians(58)), 8000.0 * math.cos(math.radians(58)))
    loc = locate.solve(obs_for(sim.triangle(300), src, sigma=2e-4))
    assert loc.ok and not loc.bounded
    assert loc.bearing_deg == pytest.approx(58.0, abs=2.0)
    assert locate.summary(loc).startswith("Bearing 58°")


def test_two_drifters_give_one_hyperbola():
    loc = locate.solve(obs_for(sim.line(2, 300), (100.0, 400.0)))
    assert loc.ok and loc.fixes == [] and len(loc.hyperbolas) == 1
    assert loc.chi2 is not None
    assert "hyperbola" in locate.summary(loc)
    assert not locate.solve(obs_for([(0.0, 0.0)], (1.0, 1.0))).ok


def test_sound_speed_sensitivity_and_residuals_at_a_known_source():
    xy, src = sim.triangle(300), (400.0, 250.0)
    o = obs_for(xy, src, c=1480.0)
    loc = locate.solve(o)
    assert max(loc.speed_shift_m) > 10  # outside the triangle the range depends on c
    assert all(abs(v) < 1e-5 for v in locate.residuals_at(o, ll(src)).values())
    r = locate.residuals_at(o, ll(src), sound_speed=1500.0)  # wrong c: delays scale
    assert max(abs(v) for v in r.values()) > 1e-4


def test_calibrate_recovers_sound_speed_and_clock_offsets():
    rng = np.random.default_rng(1)
    xy, c = sim.triangle(300), 1478.0
    offsets = {"2": 0.003, "3": -0.002}
    obs, srcs = [], []
    for src in [(20.0, 30.0), (400.0, 250.0), (-300.0, -100.0)]:
        for _ in range(10):
            obs.append(obs_for(xy, src, c=c, sigma=5e-5, errors=rng.normal(0, 5e-5, 3), offsets=offsets))
            srcs.append(ll(src))
    cal = locate.calibrate(obs, srcs)
    assert cal.status == "ok"
    assert cal.sound_speed == pytest.approx(c, abs=3 * cal.sound_speed_sigma + 0.5)
    for u, v in offsets.items():
        assert cal.offsets_s[u] == pytest.approx(v, abs=5e-5)
    assert cal.rms_s < 1.5e-4
    json.dumps(cal.as_dict())
    # one position: c and the offsets can't be told apart, but c alone can be fitted
    one = [o for o, s in zip(obs, srcs) if s == ll((20.0, 30.0))]
    assert locate.calibrate(one, [ll((20.0, 30.0))] * len(one)).status != "ok"
    # ... even when its sounds were selected on different drifters (each with its own local frame)
    o1 = obs_for(xy, (400.0, 250.0), c=c, offsets=offsets)
    o2 = obs_for(xy[1:] + xy[:1], (400.0, 250.0), c=c)  # unit names follow the order: rename to match o1
    names = {"1": "2", "2": "3", "3": "1"}
    o2 = locate.Observations([names[u] for u in o2.units], {names[u]: v for u, v in o2.latlon.items()},
                             {names[u]: v for u, v in o2.delay_s.items()}, {names[u]: v for u, v in o2.var_s2.items()},
                             0.0, c, 60.0)
    assert locate.calibrate([o1, o2], [ll((400.0, 250.0))] * 2).status != "ok"
    no_off = [obs_for(xy, (20.0, 30.0), c=c, sigma=5e-5, errors=rng.normal(0, 5e-5, 3)) for _ in range(10)]
    cal1 = locate.calibrate(no_off, [ll((20.0, 30.0))] * 10, fit_offsets=False)
    assert cal1.status == "ok" and cal1.sound_speed == pytest.approx(c, rel=0.02)


def test_calibrate_leaves_out_wrong_matches():
    # field strikes (2026-12-17): ~1-4 ms of position error per delay, plus a few wrong matches 30-150 ms off
    rng = np.random.default_rng(2)
    xy, c = sim.triangle(300), 1481.0
    obs, srcs = [], []
    for src in [(20.0, 30.0), (400.0, 250.0), (-300.0, -100.0), (100.0, -350.0)]:
        for _ in range(10):
            obs.append(obs_for(xy, src, c=c, sigma=1e-3, errors=rng.normal(0, 1e-3, 3)))
            srcs.append(ll(src))
    bad = [(3, "2", 0.075), (17, "3", -0.042), (28, "2", 0.146)]
    for k, u, err in bad:
        obs[k].delay_s[u] += err
    kept = locate.calibrate(obs, srcs, fit_offsets=False, reject_sigma=None)
    cal = locate.calibrate(obs, srcs, fit_offsets=False)
    assert sorted(cal.rejected) == sorted((k, u) for k, u, _ in bad)
    assert cal.n_delays == 2 * len(obs) - len(bad) and kept.n_delays == 2 * len(obs)
    assert abs(cal.sound_speed - c) < abs(kept.sound_speed - c)
    assert cal.sound_speed == pytest.approx(c, abs=3 * cal.sound_speed_sigma + 1)
    assert cal.rms_s < 2e-3 < kept.rms_s
    assert cal.residuals_s[3]["2"] == pytest.approx(0.075, abs=0.005)  # rejected delays keep their residual
    json.dumps(cal.as_dict())


def test_from_a_search_on_simulated_recordings():
    """A knock outside a 3-drifter triangle, through search.find and from_search, lands on the source."""
    rx = sim.receivers_at(sim.triangle(300), names=["1", "2", "3"])
    src = sim.Source((400, 250, 3), 6.0, sim.CallShape("gunshot"), snr_db=15)
    fs = 44100
    sc = sim.simulate(rx, [src], 12.0, fs, noise=sim.WhiteNoise(0.01), seed=4)
    pos = {r.name: ll(sc.reported_pos[r.name][:2]) for r in rx}
    audio = {u: x.astype(float) for u, x in sc.audio.items()}
    mem = Memory(audio, fs=fs, pos=pos, unc=1e-5)
    a = sc.arrival("1").toa_unit
    res = search.find(mem, search.Selection("1", a - 0.01, a + 0.04, 100, 3000))
    assert res.status == "ok"
    loc = locate.locate(res, mem, locate.Settings(gps_sigma_m=0.5))
    assert loc.ok and loc.bounded and loc.obs.units == ["1", "2", "3"]
    assert distance_m((loc.best.lat, loc.best.lon), ll(src.pos[:2])) < 3.0
    d = json.loads(json.dumps(loc.as_dict(grid=True)))
    assert d["fixes"][0]["lat"] == pytest.approx(loc.best.lat)
    assert len(d["hyperbolas"]) == 3 and "grid" in d
    # a poor match is left out; a unit without a position too
    res.matches["3"].grade = "poor"
    o = locate.from_search(res, mem)
    assert o.units == ["1", "2"] and o.dropped == {"3": "poor match"}
    o = locate.from_search(res, mem, locate.Settings(min_grade="poor"))
    assert o.units == ["1", "2", "3"]
    del mem.pos["2"]
    o = locate.from_search(res, mem, locate.Settings(min_grade="poor"))
    assert o.dropped == {"2": "no position"}


def test_alternatives_stay_on_the_grid_and_vague_bearings_are_not_shown():
    """CCB 2026-04-20 event 115 (mtime clocks): least squares ran ~70 km off the grid along a flat valley and
    came back as an 'also fits' fix."""
    o = locate.Observations(["1", "2", "4"], {"1": (41.79254667, -70.27617718), "2": (41.83232748, -70.28299966),
                                              "4": (41.82630167, -70.275785)},
                            {"1": 0.0, "2": -2.6014134, "4": -2.0447394}, {u: 0.05 ** 2 for u in "124"})
    loc = locate.solve(o)
    for f in loc.fixes[1:]:
        assert max(abs(f.x), abs(f.y)) <= loc.half_width_m
    far = locate.solve(obs_for(sim.triangle(100), (8000.0, 5000.0), sigma=0.05))
    assert not far.bounded and far.bearing_sigma_deg > locate.MAX_BEARING_SIGMA_DEG
    assert "°" not in locate.summary(far)


def test_a_long_thin_ellipse_is_a_bearing():
    """Poor clocks on a small array, source 1 km out: the ellipse is a streak far longer than half the
    distance, so it is reported as a bearing; with good clocks the same source is a fix."""
    xy, src = sim.triangle(300), (600.0, 800.0)
    good = locate.solve(obs_for(xy, src, sigma=1e-4))
    assert good.bounded and good.best.semi_major_m <= locate.MAX_RANGE_FRACTION * 1000
    poor = locate.solve(obs_for(xy, src, sigma=0.02))
    assert not poor.bounded and poor.fixes  # the least-squares point is kept, but not called a fix
    assert poor.best.semi_major_m > locate.MAX_RANGE_FRACTION * math.hypot(poor.best.x, poor.best.y)
    assert locate.summary(poor).startswith("Bearing")
    assert poor.bearing_deg == pytest.approx(math.degrees(math.atan2(600, 800)), abs=5)
