"""End to end on simulated drifter files: detect -> match -> per-class TDOA, against the simulator's truth."""
import csv

import numpy as np

from tdoa.analysis import cli, events, sim

T0 = 1776705600.0
NAMES = ["1", "2", "3"]


def _scene(tmp_path):
    rx = sim.receivers_at(sim.triangle(500), names=NAMES)
    for r, off in zip(rx, (0.0, 0.03, -0.02)):  # clock errors: TDOAs include them, closures don't
        r.clock_offset_s = off
    srcs = [sim.Source((150, 80, 10), T0 + 4.0, sim.CallShape("upcall"), snr_db=20),
            sim.Source((-200, 300, 10), T0 + 12.0, sim.CallShape("gunshot"), snr_db=25)]
    sc = sim.simulate(rx, srcs, 20.0, 44100, t0=T0, noise=sim.WhiteNoise(0.01), seed=3)
    sc.save_drifter(tmp_path / "rec", file_s=10.0)
    return sc


def _read(p):
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def test_detect_match_and_tdoa_end_to_end(tmp_path, capsys):
    sc = _scene(tmp_path)
    det = tmp_path / "det.csv"
    assert cli.main([str(tmp_path / "rec"), "-o", str(det), "-j", "1"]) == 0
    events.main([str(det), "--recordings", str(tmp_path / "rec"), "-o", str(tmp_path / "ev")])
    ev = _read(tmp_path / "ev" / "events.csv")
    multi = {(r["kind"], r["event"]) for r in ev if r["n_units"] == "3"}
    kinds = sorted(k for k, _ in multi)
    assert "upcall" in kinds and "transient" in kinds  # the gunshot is found as a transient

    tdoas = _read(tmp_path / "ev" / "event_tdoas.csv")
    truth = {k: np.array(sc.tdoa(k, apparent=True)) for k in range(2)}
    checked = set()
    for r in tdoas:
        kind = r["kind"]
        ev_t = min(float(x["t_onset"]) for x in ev if x["event"] == r["event"])
        src = int(np.argmin([abs(ev_t - s.t_emit) for s in sc.sources]))  # the source it came from
        if kind == "transient" and src != 1:
            continue  # a transient detected on the upcall
        true = truth[src][NAMES.index(r["unit_a"]), NAMES.index(r["unit_b"])]
        tol = 2e-4 if kind == "upcall" else 2e-5
        assert abs(float(r["tdoa_s"]) - true) < tol, r
        checked.add(kind)
    assert checked == {"upcall", "transient"}
    for r in _read(tmp_path / "ev" / "event_closures.csv"):
        assert abs(float(r["closure_s"])) < 2e-4
    out = capsys.readouterr().out
    assert "matching" in out and "closure" in out


def test_matching_only_without_recordings(tmp_path, capsys):
    rows = [{"unit": u, "kind": "upcall", "t_onset": T0 + dt, "t_start": T0, "t_end": T0 + 1, "score": 5,
             "clock_uncertainty_s": 0.05, "lat": "nan", "lon": "nan"} for u, dt in (("1", 0), ("2", 0.2))]
    p = tmp_path / "d.csv"
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    events.main([str(p), "-o", str(tmp_path / "ev"), "--no-chance"])
    ev = _read(tmp_path / "ev" / "events.csv")
    assert len(ev) == 2 and {r["n_units"] for r in ev} == {"2"}
    assert not (tmp_path / "ev" / "event_tdoas.csv").exists()


def test_missing_recordings_folder_is_an_error(tmp_path):
    import pytest
    p = tmp_path / "d.csv"
    p.write_text("unit,kind,t_onset\n1,upcall,1776705600\n")
    with pytest.raises(SystemExit):
        events.main([str(p), "--recordings", str(tmp_path / "not-mounted"), "-o", str(tmp_path / "ev")])
    assert not (tmp_path / "ev").exists()
