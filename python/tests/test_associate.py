import math

import numpy as np
import pytest

from tdoa.analysis import associate, sim

ORIGIN = sim.DEFAULT_ORIGIN
T0 = 1776705600.0


def det(unit, t, pos, kind="upcall", score=5.0, u=0.05):
    lat, lon = sim.to_latlon(pos, ORIGIN)
    return {"unit": unit, "kind": kind, "t_onset": t, "t_start": t, "t_end": t + 1, "score": score,
            "clock_uncertainty_s": u, "lat": lat, "lon": lon, "file": f"f{unit}", "onset": 0}


UNITS = {"1": (0.0, 0.0), "2": (500.0, 0.0), "3": (250.0, 433.0), "4": (250.0, -433.0)}


def arrivals(src, t, units=UNITS, c=1500.0):
    return {u: t + math.dist(src, p) / c for u, p in units.items()}


def test_events_from_known_sources_and_missing_units():
    rng = np.random.default_rng(0)
    rows, truth = [], []
    for k in range(30):
        src = (rng.uniform(-300, 800), rng.uniform(-600, 600))
        t = T0 + 20.0 * k
        heard = [u for u in UNITS if rng.random() > 0.2] or ["1"]
        for u, ta in arrivals(src, t).items():
            if u in heard:
                rows.append(det(u, ta + rng.normal(0, 0.05), UNITS[u], score=rng.uniform(4, 15)))
        truth.append(set(heard))
    ev = associate.match(rows)
    assert len(ev) == 30 and [set(e.members) for e in ev] == truth
    assert sum(e.n_units for e in ev) == len(rows)  # nothing dropped


def test_close_sources_are_split_when_geometry_rules_it_out():
    # two calls 0.3 s apart from sources near unit 1 and near unit 2: each drifter hears both
    a, b = arrivals((0, 0), T0), arrivals((500, 0), T0 + 0.3)
    rows = [det(u, a[u], UNITS[u], score=9) for u in ("1", "2")] + \
           [det(u, b[u], UNITS[u], score=8) for u in ("1", "2")]
    ev = associate.match(rows, kinds=["upcall"], sound_speed=1500.0)
    # with slack 0.3 s the 1-2 window is 0.333 + 0.1 + 0.3 s: the near arrivals pair up, not the far ones
    assert sorted(e.n_units for e in ev) == [2, 2]
    for e in ev:
        assert abs(e.t("1") - e.t("2")) < 0.34
    # transients have a 50 ms slack: the same timing still matches (it's within d/c)
    rows_t = [dict(r, kind="transient") for r in rows]
    assert sorted(e.n_units for e in associate.match(rows_t)) == [2, 2]


def test_lag_rule_uses_positions_and_falls_back_to_max_spacing():
    r1 = det("1", T0, (0, 0), kind="transient", u=0.0)
    r2 = det("2", T0 + 0.30, (100, 0), kind="transient", u=0.0)  # 100 m apart: at most 67 + 50 ms
    assert [e.n_units for e in associate.match([r1, r2])] == [1, 1]
    r2["lat"] = r2["lon"] = "nan"  # no position: assume 2000 m
    assert [e.n_units for e in associate.match([r1, r2])] == [2]


def test_chance_rate_of_independent_detections():
    rng = np.random.default_rng(1)
    rate, span = 1 / 30.0, 6 * 3600.0  # one detection per 30 s per unit, independent
    rows = [det(u, T0 + t, UNITS[u], kind="transient", u=0.0) for u in ("1", "2")
            for t in rng.uniform(0, span, int(rate * span))]
    w = 500 / 1500 + 0.05  # the allowed |dt| between the two units
    expected = 1 - math.exp(-rate * 2 * w)
    real = associate.coincidence(associate.match(rows))
    (n, m), = real.values()
    ch = associate.chance(rows)
    assert abs(m / n - expected) < 0.01
    assert abs(next(iter(ch.values())) - expected) < 0.01


def test_train_classes_are_refused():
    with pytest.raises(ValueError, match="timing pattern"):
        associate.match([det("1", T0, (0, 0), kind="sperm_click")])


def test_event_rows_long_format():
    a = arrivals((100, 100), T0)
    ev = associate.match([det(u, t, UNITS[u]) for u, t in a.items()])
    rows = associate.event_rows(ev)
    assert len(rows) == 4 and {r["unit"] for r in rows} == set(UNITS)
    assert all(r["n_units"] == 4 and r["units"] == "1;2;3;4" for r in rows)
