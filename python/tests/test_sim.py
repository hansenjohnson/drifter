import math

import numpy as np
import pytest
import soundfile as sf
from scipy import signal

from tdoa.analysis import sim
from tdoa.common.testcalls import distance_m

FS = 44100


def xcorr_lag(a: np.ndarray, b: np.ndarray, fs: float) -> float:
    """Lag (s) of a relative to b: positive when a arrives later. Parabolic peak refinement."""
    c = signal.correlate(a, b, mode="full", method="fft")
    i = int(np.argmax(c))
    y0, y1, y2 = c[i - 1], c[i], c[i + 1]
    frac = 0.5 * (y0 - y2) / (y0 - 2 * y1 + y2)
    return (i + frac - (b.size - 1)) / fs


def two_units(**kw):
    return [sim.Receiver("1", (0.0, 0.0, 2.0), **kw), sim.Receiver("2", (600.0, 150.0, 2.0))]


def test_noise_free_delay_is_exact():
    rx = two_units()
    src = sim.Source((200.0, -300.0, 10.0), 1.0, sim.CallShape("chirp", 1.0, 200, 2000))
    sc = sim.simulate(rx, [src], 4.0, FS)
    measured = xcorr_lag(sc.audio["2"].astype(np.float64), sc.audio["1"].astype(np.float64), FS)
    expected = sc.tdoa()[1, 0]
    assert abs(expected) > 0.05  # a real, non-trivial delay
    assert measured == pytest.approx(expected, abs=2e-6)
    # geometry: TDOA is the range difference over the sound speed
    r1, r2 = math.dist(src.pos, rx[0].pos), math.dist(src.pos, rx[1].pos)
    assert expected == pytest.approx((r2 - r1) / sim.testcalls.SOUND_SPEED, abs=1e-12)


def test_clip_path_matches_analytic_path():
    call = sim.CallShape("upcall")
    t = np.arange(int(1.2 * FS)) / FS - 0.1
    clip = sim.ClipShape(call.evaluate(t), FS, band=(50, 500))
    rx = [sim.Receiver("1", (0.0, 0.0, 2.0)), sim.Receiver("2", (437.3, 91.1, 2.0))]
    a = sim.simulate(rx, [sim.Source((50.0, 20.0, 5.0), 1.0, call)], 3.0, FS)
    b = sim.simulate(rx, [sim.Source((50.0, 20.0, 5.0), 1.0 - 0.1, clip)], 3.0, FS)
    # the clip starts 0.1 s before the call, so emit it 0.1 s earlier; the waveforms then line up
    for u in ("1", "2"):
        x, y = a.clean[u], b.clean[u]
        x, y = x / np.abs(x).max(), y / np.abs(y).max()
        assert np.max(np.abs(x - y)) < 0.03
        assert xcorr_lag(y, x, FS) == pytest.approx(0, abs=2e-6)


def test_sinc_interp_reproduces_band_limited_signal():
    f = 300.0
    n = np.arange(4000)
    x = np.sin(2 * np.pi * f * n / FS)
    t = (np.arange(1000, 3000) + 0.37) / FS
    assert np.max(np.abs(sim.sinc_interp(x, FS, t) - np.sin(2 * np.pi * f * t))) < 1e-4


def test_clock_offset_shifts_measured_arrival():
    src = sim.Source((100.0, 100.0, 10.0), 1.0, sim.CallShape("chirp", 1.0, 200, 2000))
    a = sim.simulate(two_units(), [src], 4.0, FS)
    b = sim.simulate(two_units(clock_offset_s=0.0123), [src], 4.0, FS)
    lag = xcorr_lag(b.audio["1"].astype(np.float64), a.audio["1"].astype(np.float64), FS)
    assert lag == pytest.approx(0.0123, abs=2e-6)
    arr = b.arrival("1")
    assert arr.toa_unit - arr.toa == pytest.approx(0.0123, abs=1e-9)
    # the true TDOA is unchanged; the apparent one carries the offset
    assert b.tdoa()[1, 0] == pytest.approx(a.tdoa()[1, 0], abs=1e-12)
    assert b.tdoa(apparent=True)[0, 1] - b.tdoa()[0, 1] == pytest.approx(0.0123, abs=1e-9)


def test_clock_ppm_stretches_spacing():
    ppm = 100.0
    rx = [sim.Receiver("1", (0.0, 0.0, 2.0), clock_ppm=ppm)]
    shape = sim.CallShape("chirp", 0.5, 300, 3000)
    srcs = [sim.Source((50.0, 0.0, 5.0), 1.0, shape), sim.Source((50.0, 0.0, 5.0), 11.0, shape)]
    sc = sim.simulate(rx, srcs, 13.0, FS)
    a0, a1 = sc.arrival("1", 0), sc.arrival("1", 1)
    assert a1.sample - a0.sample == pytest.approx(10.0 * FS * (1 + ppm * 1e-6), abs=1e-6)
    # and the audio agrees: find both calls by matched filtering against the call itself
    tpl = shape.evaluate(np.arange(int(0.5 * FS)) / FS)
    m = signal.correlate(sc.clean["1"], tpl, mode="valid", method="fft")
    half = m.size // 2
    p0, p1 = int(np.argmax(m[:half])), half + int(np.argmax(m[half:]))
    assert p1 - p0 == pytest.approx(10.0 * FS * (1 + ppm * 1e-6), abs=1)


def test_surface_reflection_is_inverted_echo():
    rx = [sim.Receiver("1", (0.0, 0.0, 5.0))]
    shape = sim.CallShape("gunshot")
    prop = sim.Propagation(surface=True)
    sc = sim.simulate(rx, [sim.Source((50.0, 0.0, 10.0), 1.0, shape)], 2.0, FS, propagation=prop)
    d, s = sc.arrival("1", path="direct"), sc.arrival("1", path="surface")
    assert s.range_m == pytest.approx(math.hypot(50, 15))
    assert s.gain / d.gain == pytest.approx(-0.95 * d.range_m / s.range_m)
    tpl = shape.evaluate(np.arange(int(0.02 * FS)) / FS)
    m = signal.correlate(sc.clean["1"], tpl, mode="valid", method="fft")
    assert m[int(round(d.sample))] > 0
    assert m[int(round(s.sample))] < 0
    assert abs(m[int(round(s.sample))]) > 0.5 * m[int(round(d.sample))]


def in_band_snr(sc, unit, src=0):
    a = sc.arrival(unit, src)
    band = sc.sources[src].shape.band
    s = sim.bandpass(sc.clean[unit], FS, band)
    n = sim.bandpass(sc.audio[unit].astype(np.float64) - sc.clean[unit], FS, band)
    i0, i1 = int(a.sample), int(a.sample + sc.sources[src].shape.duration * FS)
    return 10 * np.log10(np.mean(s[i0:i1] ** 2) / np.mean(n ** 2))


def test_snr_with_white_noise():
    src = sim.Source((50.0, 50.0, 10.0), 2.0, sim.CallShape("upcall"), snr_db=6.0)
    sc = sim.simulate(two_units(), [src], 6.0, FS, noise=sim.WhiteNoise(0.01), seed=3)
    assert in_band_snr(sc, "1") == pytest.approx(6.0, abs=0.5)  # unit 1 is the nearest
    assert in_band_snr(sc, "2") < 6.0  # farther, so quieter


def write_drifter_wav(path, seconds, seed=0):
    rng = np.random.default_rng(seed)
    x = signal.lfilter([1.0], [1.0, -0.95], rng.standard_normal(int(seconds * FS)))  # red-ish noise
    x = 0.05 * x / np.std(x)
    sf.write(path, x, FS, subtype="PCM_16")
    return x


def test_snr_with_field_noise(tmp_path):
    write_drifter_wav(tmp_path / "001-UNIT1-2026-04-20_160447.wav", 20)
    noise = sim.FieldNoise.from_dir(tmp_path)
    src = sim.Source((50.0, 50.0, 10.0), 2.0, sim.CallShape("upcall"), snr_db=0.0)
    sc = sim.simulate(two_units(), [src], 6.0, FS, noise=noise, seed=4)
    assert in_band_snr(sc, "1") == pytest.approx(0.0, abs=0.5)
    assert sc.noise_info["1"][0]["type"] == "field"


def test_field_noise_avoids_detections(tmp_path):
    p = tmp_path / "001-UNIT2-2026-04-20_160447.wav"
    write_drifter_wav(p, 30)
    x, _ = sim.read_wav(p)
    dets = [{"file": p.stem, "kind": "upcall", "start": "0", "end": str(20 * FS)}]
    noise = sim.FieldNoise(sim.scan(tmp_path), dets, pad_s=0.0)
    for seed in range(10):
        seg, info = noise("2", 5 * FS, FS, np.random.default_rng(seed))
        assert info["start"] >= 20 * FS
        ref = x[info["start"]:info["start"] + 5 * FS]
        assert np.allclose(seg, ref - ref.mean())


def test_field_noise_level_normalization(tmp_path):
    write_drifter_wav(tmp_path / "001-UNIT1-2026-04-20_160447.wav", 10)
    noise = sim.FieldNoise.from_dir(tmp_path, level_db=-50.0)
    seg, info = noise("1", 2 * FS, FS, np.random.default_rng(0))
    assert 10 * np.log10(np.mean(seg ** 2)) == pytest.approx(-50.0, abs=0.01)
    assert info["rms_db"] == pytest.approx(-26.0, abs=1.0)  # the file's own level, 0.05 RMS
    banded = sim.FieldNoise.from_dir(tmp_path, level_db=-70.0, level_band=(100, 300))
    seg, _ = banded("1", 2 * FS, FS, np.random.default_rng(0))
    assert 10 * np.log10(np.mean(sim.bandpass(seg, FS, (100, 300)) ** 2)) == pytest.approx(-70.0, abs=0.01)


def test_field_noise_excludes_units(tmp_path):
    write_drifter_wav(tmp_path / "001-UNIT1-2026-04-20_160447.wav", 10)
    write_drifter_wav(tmp_path / "001-UNIT2-2026-04-20_160447.wav", 10, seed=1)
    noise = sim.FieldNoise.from_dir(tmp_path, exclude_units=("1",))
    assert [r.unit for r in noise.recordings] == ["2"]
    _, info = noise("1", FS, FS, np.random.default_rng(0))  # falls back to the other units' files
    assert "UNIT2" in info["file"]
    with pytest.raises(ValueError, match="excluding"):
        sim.FieldNoise.from_dir(tmp_path, exclude_units=("1", "2"))


def test_field_noise_falls_back_to_other_units(tmp_path):
    write_drifter_wav(tmp_path / "001-UNIT4-2026-04-20_160447.wav", 10)
    seg, info = sim.FieldNoise.from_dir(tmp_path)("7", FS, FS, np.random.default_rng(0))
    assert seg.size == FS and "UNIT4" in info["file"]


def test_same_seed_same_scene():
    rx = sim.receivers_at(sim.triangle(400), gps_sigma_m=3.0)
    src = sim.Source((100.0, 50.0, 10.0), 1.0, snr_db=10.0)
    a = sim.simulate(rx, [src], 4.0, FS, noise=sim.WhiteNoise(), seed=11)
    b = sim.simulate(rx, [src], 4.0, FS, noise=sim.WhiteNoise(), seed=11)
    c = sim.simulate(rx, [src], 4.0, FS, noise=sim.WhiteNoise(), seed=12)
    for u in a.audio:
        assert np.array_equal(a.audio[u], b.audio[u])
        assert not np.array_equal(a.audio[u], c.audio[u])
    assert a.reported_pos == b.reported_pos != c.reported_pos


def test_latlon_round_trip_and_distance():
    origin = (43.6722, -70.2423)
    ll = sim.to_latlon((1234.5, -987.6), origin)
    x, y = sim.to_local(ll, origin)
    assert (x, y) == pytest.approx((1234.5, -987.6), abs=0.01)
    assert math.hypot(x, y) == pytest.approx(distance_m(origin, ll), rel=1e-3)


def test_layouts():
    tri = sim.triangle(500)
    for i in range(3):
        assert math.dist(tri[i], tri[(i + 1) % 3]) == pytest.approx(500)
    assert sim.line(3, 100) == [(-100, 0), (0, 0), (100, 0)]
    assert len(sim.grid(2, 3, 50)) == 6
    pts = sim.random_drift(50, 300, np.random.default_rng(0))
    assert max(math.hypot(*p) for p in pts) <= 300


def test_save_and_load_truth(tmp_path):
    rx = sim.receivers_at(sim.line(3, 300))
    src = sim.Source((0.0, 200.0, 10.0), 1.0, snr_db=10.0)
    sc = sim.simulate(rx, [src], 3.0, FS, noise=sim.WhiteNoise(), seed=1)
    paths = sc.save(tmp_path)
    assert [p.name for p in paths] == ["unit1.wav", "unit2.wav", "unit3.wav", "truth.json"]
    t = sim.load_truth(tmp_path / "truth.json")
    assert t == sc.truth() | {"receivers": t["receivers"], "sources": t["sources"]}  # tuples become lists
    assert np.allclose(t["tdoa"][0], sc.tdoa())
    y, fs = sf.read(tmp_path / "unit2.wav")
    assert fs == FS and np.max(np.abs(y - sc.audio["2"])) < 1e-4


def test_cli(tmp_path, capsys):
    sim.main(["--layout", "line", "--n", "2", "--spacing", "400", "--source", "100,300,10",
              "--snr", "10", "--surface", "--seed", "1", "--duration", "8", "--out", str(tmp_path), "--plot"])
    out = capsys.readouterr().out
    assert "true TDOA" in out
    assert (tmp_path / "truth.json").exists() and (tmp_path / "spectrograms.png").exists()


@pytest.mark.parametrize("kind", ["rw_downsweep", "rw_moan", "sperm_click", "click_train"])
def test_new_call_shapes(kind):
    from tdoa.common import testcalls
    d, f0, f1 = testcalls.DEFAULTS[kind]
    fs = 44100
    t = np.arange(-0.1, d + 0.1, 1 / fs)
    y = testcalls.waveform(kind, t, d, f0, f1)
    assert np.all(y[(t < 0) | (t >= d)] == 0) and 0.5 < np.abs(y).max() <= 1.0 + 1e-6
    f, p = signal.welch(y, fs, nperseg=4096)
    lo, hi = sim.CallShape(kind).band
    assert p[(f >= lo) & (f <= hi)].sum() > 0.55 * p.sum()  # energy where the shape's band says (clicks spread)
    if kind == "rw_downsweep":  # falls: more energy near f0 early than late
        e = [np.abs(signal.stft(y[i:i + fs // 4], fs, nperseg=1024)[2]).mean(axis=1) for i in (0, int(0.7 * fs))]
        f_ = signal.stft(y[:1024], fs, nperseg=1024)[0]
        assert f_[np.argmax(e[0])] > f_[np.argmax(e[1])]
    if kind == "click_train":  # several clicks, ~0.7 s apart
        env = np.abs(y) > 0.3
        starts = t[np.flatnonzero(np.diff(env.astype(int)) == 1) + 1]
        starts = starts[np.concatenate([[True], np.diff(starts) > 0.1])]
        assert len(starts) >= 5 and np.allclose(np.diff(starts), testcalls.CLICK_INTERVAL_S, atol=0.05)


def test_save_drifter_round_trips_through_scan_and_clocks(tmp_path):
    from tdoa.analysis import io
    from tdoa.analysis.session import Session
    t0 = 1776705600.0
    rx = sim.receivers_at(sim.line(2, 400), names=["1", "7"])
    rx[1].clock_offset_s = 0.03
    sc = sim.simulate(rx, [], 7.0, 8000, t0=t0, noise=sim.WhiteNoise(0.01), seed=0)
    sc.save_drifter(tmp_path, file_s=3.0)
    recs = io.scan(tmp_path)
    assert [(r.unit, r.number) for r in recs] == [("1", 1), ("1", 2), ("1", 3), ("7", 1), ("7", 2), ("7", 3)]
    s = Session(recs)
    c = s.clock(recs[4])
    assert c.method == "mtime" and abs(c.t0 - (t0 + 3.0)) < 1e-6  # the unit's own clock, as named
    p = s.position("7", t0 + 2.0)
    assert abs(sim.to_local(p, sim.DEFAULT_ORIGIN)[0] - 200.0) < 0.01  # line(2, 400) is at x = -200, 200
    assert (tmp_path / "truth.json").exists()
