import os

import numpy as np
import pytest

from tdoa.analysis import extract, io, sim
from tdoa.analysis.session import Session

T0 = 1776705600.0  # 2026-04-20 17:20:00 UTC
FS = 8000


@pytest.fixture()
def scene_dir(tmp_path):
    rx = sim.receivers_at(sim.line(2, 300), names=["1", "2"])
    rx[1].clock_offset_s = 0.02
    sc = sim.simulate(rx, [], 12.0, FS, t0=T0, noise=sim.WhiteNoise(0.05), seed=1)
    sc.save_drifter(tmp_path, file_s=4.0)
    return sc, tmp_path


def test_window_across_files_equals_the_recording(scene_dir):
    sc, d = scene_dir
    s = Session(io.scan(d))
    assert len(s.unit_recordings("2")) == 3
    x, fs, info = extract.segment(s, "2", T0 + 3.0, T0 + 9.0)  # crosses two boundaries
    ref = sc.audio["2"][int(3 * FS):int(9 * FS)]
    assert fs == FS and np.max(np.abs(x - ref)) < 1e-4  # 16-bit quantization
    assert info.crosses_boundary and len(info.files) == 3 and info.methods == ["mtime"]
    assert info.gaps == [] and info.coverage == 1.0 and info.max_jump_s < 1e-6
    assert info.uncertainty_s == 0.05


def test_gap_is_zero_filled_and_reported(scene_dir):
    sc, d = scene_dir
    os.remove(next(d.glob("unit2/dep_01/002-*.wav")))  # the middle 4 s
    s = Session(io.scan(d))
    x, fs, info = extract.segment(s, "2", T0 + 2.0, T0 + 10.0)
    assert len(info.gaps) == 1
    a, b = info.gaps[0]
    assert abs(a - (T0 + 4)) < 1e-3 and abs(b - (T0 + 8)) < 1e-3
    assert np.all(x[int(2.1 * FS):int(5.9 * FS)] == 0) and abs(info.coverage - 0.5) < 1e-3
    assert info.boundary_jumps_s and abs(info.boundary_jumps_s[0] - 4.0) < 1e-6  # the clocks say 4 s missing


def test_snap_puts_the_window_on_the_unit_sample_grid(scene_dir):
    sc, d = scene_dir
    s = Session(io.scan(d))
    t = T0 + 5.0 + 0.37 / FS
    x, fs, info = extract.segment(s, "1", t, t + 1.0, snap_to_samples=True)
    k = (info.t0 - T0) * FS
    assert abs(k - round(k)) < 1e-6 and abs(info.t0 - t) <= 0.5 / FS
    assert np.max(np.abs(x - sc.audio["1"][round(k):round(k) + FS])) < 1e-4


def test_noise_stretch_skips_detections_and_gaps(scene_dir):
    sc, d = scene_dir
    s = Session(io.scan(d))
    onset = T0 + 11.0
    x, fs, start = extract.noise(s, "1", onset, 2.0)
    assert abs(start - (onset - 0.5 - 2.0)) < 1e-9 and x.size == 2 * FS
    busy = extract.busy_intervals([{"unit": "1", "t_start": T0 + 9.0, "t_end": T0 + 9.5},
                                   {"unit": "2", "t_start": T0 + 6.0, "t_end": T0 + 10.0}], "1")
    x, fs, start = extract.noise(s, "1", onset, 2.0, avoid=busy)
    assert start + 2.0 <= T0 + 9.0 - 0.5  # ends a guard before the detection on unit 1
    assert extract.noise(s, "1", T0 + 1.0, 2.0) is None  # nothing recorded before the start
