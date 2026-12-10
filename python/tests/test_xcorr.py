import math

import numpy as np
import pytest

from tdoa.analysis import sim, xcorr

FS = 44100


def delayed_pair(delay_s, kind="chirp", noise=0.0, seed=0, **shape):
    """Two 3 s segments of the same call; a hears it delay_s later than b."""
    call = sim.CallShape(kind, **shape)
    t = np.arange(3 * FS) / FS
    b = call.evaluate(t - 1.0)
    a = call.evaluate(t - 1.0 - delay_s)
    if noise:
        rng = np.random.default_rng(seed)
        a = a + noise * rng.standard_normal(a.size)
        b = b + noise * rng.standard_normal(b.size)
    return a, b, call


@pytest.mark.parametrize("method", ["cc", "phat", "scot"])
@pytest.mark.parametrize("delay", [0.0, 0.0123457, -0.2003, 1.5 / FS])
def test_fractional_delays_noise_free(method, delay):
    a, b, call = delayed_pair(delay, "chirp", duration=1.0, f0=200, f1=2000)
    e = xcorr.pair_tdoa(a, b, FS, 0.3, call.band, method)
    assert e.tdoa == pytest.approx(delay, abs=1e-6)
    assert e.peak == pytest.approx(1.0, abs=0.02)


def test_envelope_is_coarse_but_right():
    a, b, call = delayed_pair(0.0731, "upcall")
    e = xcorr.pair_tdoa(a, b, FS, 0.3, call.band, "envelope")
    assert e.tdoa == pytest.approx(0.0731, abs=2e-3)


def test_sign_matches_simulator_convention():
    rx = sim.receivers_at(sim.line(2, 600))
    sc = sim.simulate(rx, [sim.Source((-100.0, 200.0, 10.0), 1.0, sim.CallShape("chirp", 1.0, 200, 2000))], 4.0, FS)
    e = xcorr.pair_tdoa(sc.audio["1"], sc.audio["2"], FS, 0.5, sc.sources[0].shape.band)
    assert e.tdoa == pytest.approx(sc.tdoa()[0, 1], abs=2e-6)


def test_max_lag_excludes_impossible_peaks():
    # a's copy at +0.4 s is far louder than the true one at +0.05 s; the drifters are only 150 m apart
    call = sim.CallShape("chirp", 0.5, 200, 2000)
    t = np.arange(3 * FS) / FS
    b = call.evaluate(t - 1.0)
    a = 0.3 * call.evaluate(t - 1.05) + call.evaluate(t - 1.4)
    loose = xcorr.pair_tdoa(a, b, FS, 0.6, call.band)
    tight = xcorr.pair_tdoa(a, b, FS, xcorr.max_lag_s((0, 0), (150, 0)), call.band)
    assert loose.tdoa == pytest.approx(0.4, abs=1e-4)
    assert tight.tdoa == pytest.approx(0.05, abs=1e-4)
    assert tight.max_lag == pytest.approx(0.11)


def test_quality_separates_signal_from_noise():
    a, b, call = delayed_pair(0.02, "upcall", noise=0.05, seed=1)
    good = xcorr.pair_tdoa(a, b, FS, 0.3, call.band)
    rng = np.random.default_rng(2)
    bad = xcorr.pair_tdoa(rng.standard_normal(3 * FS), rng.standard_normal(3 * FS), FS, 0.3, call.band)
    assert good.peak > 0.5 and bad.peak < 0.2
    assert good.psr > 1.5 * bad.psr


def test_band_rejects_out_of_band_interference():
    a, b, call = delayed_pair(0.0333, "upcall")
    t = np.arange(a.size) / FS
    hum = 5.0 * np.sin(2 * np.pi * 30 * t)  # loud, identical in both: would pull the lag to 0 unfiltered
    for method in ("cc", "phat", "scot"):
        e = xcorr.pair_tdoa(a + hum, b + hum, FS, 0.3, call.band, method)
        assert e.tdoa == pytest.approx(0.0333, abs=2e-5), method  # scot: ~10 us from the hum leaking into the band


def test_segment_cuts_by_time_and_pads():
    x = np.arange(10.0)
    assert np.array_equal(xcorr.segment(x, 1.0, 100.0, 102.0, 105.0), [2, 3, 4])
    assert np.array_equal(xcorr.segment(x, 1.0, 100.0, 98.0, 101.0), [0, 0, 0])
    assert np.array_equal(xcorr.segment(x, 1.0, 100.0, 108.0, 112.0), [8, 9, 0, 0])


def test_all_pairs_and_closure_on_a_scene():
    rx = sim.receivers_at(sim.triangle(500))
    src = sim.Source((120.0, -60.0, 10.0), 2.0, sim.CallShape("upcall"), snr_db=15.0)
    sc = sim.simulate(rx, [src], 6.0, FS, noise=sim.WhiteNoise(0.01), seed=5)
    segs = {r.name: sc.audio[r.name] for r in rx}
    est = xcorr.all_pairs(segs, FS, sc.reported_pos, src.shape.band)
    truth = sc.tdoa()
    for (i, j), e in est.items():
        assert e.tdoa == pytest.approx(truth[int(i) - 1, int(j) - 1], abs=1e-4)
        assert e.max_lag == pytest.approx(500 / 1500 + 0.01)
    (k, v), = xcorr.closure(est).items()
    assert k == ("1", "2", "3") and abs(v) < 1e-4


def test_closure_flags_a_bad_pair():
    E = lambda t: xcorr.TdoaEstimate(t, 1.0, math.inf, math.nan, "cc", 1.0)
    est = {("a", "b"): E(0.1), ("b", "c"): E(0.2), ("a", "c"): E(0.35)}
    assert xcorr.closure(est)[("a", "b", "c")] == pytest.approx(-0.05)


def test_unknown_method():
    with pytest.raises(ValueError):
        xcorr.pair_tdoa(np.zeros(100), np.zeros(100), FS, 0.001, method="nope")


BOAT_TONES = (67.0, 85.0, 89.25, 102.0, 178.5, 238.25)  # lines all units heard on 2026-04-20 (files ~040)


def toned_pair(delay_s, tone_amp=1.0, white=0.02, seed=0):
    """Upcall a hears delay_s later than b, both over steady boat-like tones (independent phases per unit).

    Returns (a, b, noise_a, noise_b, call): 3 s segments, and the 6 s of noise just before them."""
    rng = np.random.default_rng(seed)
    call = sim.CallShape("upcall")
    t = np.arange(9 * FS) / FS
    out = []
    for d in (delay_s, 0.0):
        x = call.evaluate(t - 7.0 - d) + white * rng.standard_normal(t.size)
        x += sum(tone_amp * np.sin(2 * np.pi * f * t + rng.uniform(0, 2 * np.pi)) for f in BOAT_TONES)
        out.append(x)
    a, b = out
    return a[6 * FS:], b[6 * FS:], a[:6 * FS], b[:6 * FS], call


def test_prewhitening_rejects_steady_tones():
    a, b, na, nb, call = toned_pair(0.0731)
    cc = xcorr.pair_tdoa(a, b, FS, 0.3, call.band, "cc")
    assert abs(cc.tdoa - 0.0731) > 1e-3  # the tones really do capture plain cross-correlation
    for method in ("whiten", "ml"):
        e = xcorr.pair_tdoa(a, b, FS, 0.3, call.band, method, noise_a=na, noise_b=nb)
        assert e.tdoa == pytest.approx(0.0731, abs=1e-4), method
        assert e.peak > 0.5, method


@pytest.mark.parametrize("method", ["whiten", "ml"])
def test_prewhitening_keeps_accuracy_in_white_noise(method):
    call = sim.CallShape("chirp", 1.0, 200, 2000)
    rng = np.random.default_rng(3)
    t = np.arange(3 * FS) / FS
    a = call.evaluate(t - 1.0 - 0.0123457) + 0.01 * rng.standard_normal(t.size)
    b = call.evaluate(t - 1.0) + 0.01 * rng.standard_normal(t.size)
    na, nb = 0.01 * rng.standard_normal(6 * FS), 0.01 * rng.standard_normal(6 * FS)
    e = xcorr.pair_tdoa(a, b, FS, 0.3, call.band, method, noise_a=na, noise_b=nb)
    assert e.tdoa == pytest.approx(0.0123457, abs=5e-6)


@pytest.mark.parametrize("method", ["whiten", "ml"])
def test_prewhitening_needs_noise(method):
    with pytest.raises(ValueError, match="noise"):
        xcorr.pair_tdoa(np.ones(1000), np.ones(1000), FS, 0.01, (100, 200), method)


def test_noise_psd_resolves_a_tone():
    t = np.arange(6 * FS) / FS
    x = np.sin(2 * np.pi * 89.25 * t) + 0.01 * np.random.default_rng(0).standard_normal(t.size)
    f, p = xcorr.noise_psd(x, FS, 2 * FS)
    assert f[1] - f[0] == pytest.approx(0.5)
    assert f[np.argmax(p)] == pytest.approx(89.25, abs=0.5)


def test_all_pairs_passes_noise_per_unit():
    rx = sim.receivers_at(sim.triangle(500))
    src = sim.Source((120.0, -60.0, 10.0), 8.0, sim.CallShape("upcall"), snr_db=15.0)
    sc = sim.simulate(rx, [src], 12.0, FS, noise=sim.WhiteNoise(0.01), seed=5)
    segs = {r.name: xcorr.segment(sc.audio[r.name], FS, sc.t0, 7.5, 10.5) for r in rx}
    noise = {r.name: xcorr.segment(sc.audio[r.name], FS, sc.t0, 1.0, 7.0) for r in rx}
    est = xcorr.all_pairs(segs, FS, sc.reported_pos, src.shape.band, "ml", noise=noise)
    truth = sc.tdoa()
    for (i, j), e in est.items():
        assert e.tdoa == pytest.approx(truth[int(i) - 1, int(j) - 1], abs=1e-4)


def test_onset_aligned_windows_give_the_full_tdoa():
    """Segments cut around each drifter's own onset: pair_tdoa adds the offset back and keeps |TDOA| <= max_lag."""
    fs = 44100
    rng = np.random.default_rng(5)
    x = rng.normal(0, 0.05, 3 * fs)
    y = rng.normal(0, 0.05, 3 * fs)
    click = np.hanning(64) * np.sin(2 * np.pi * 3000 * np.arange(64) / fs)
    ta, tb = 1.2000, 0.9123  # true arrival times: TDOA = 0.2877 s
    for z, t in ((x, ta), (y, tb)):
        i = int(round(t * fs))
        z[i:i + 64] += click
    # detector onsets a few ms off; 0.1 s windows starting 20 ms before them, on the sample grid
    sa = round((ta + 0.003 - 0.02) * fs) / fs
    sb = round((tb - 0.002 - 0.02) * fs) / fs
    a = x[round(sa * fs):round(sa * fs) + int(0.1 * fs)]
    b = y[round(sb * fs):round(sb * fs) + int(0.1 * fs)]
    e = xcorr.pair_tdoa(a, b, fs, max_lag=0.4, band=(1000, 6000), offset=sa - sb, search=0.02)
    assert abs(e.tdoa - (ta - tb)) < 2e-5 and e.peak > 0.5
    # the physical limit applies to the full TDOA, not the residual lag
    e = xcorr.pair_tdoa(a, b, fs, max_lag=0.2875, band=(1000, 6000), offset=sa - sb, search=0.02)
    assert e.tdoa <= 0.2875 + 1e-9


def _fringes(true_tdoa, slip=0, f=150.0, max_lag=0.4, fs=44100):
    """A narrowband pair's correlation: fringes 1/f apart under an envelope centred on the truth. slip moves
    the envelope's centre by that many cycles, so the highest fringe is the wrong one (a cycle slip)."""
    t = np.arange(-max_lag, max_lag, 1 / fs)
    env = np.exp(-0.5 * ((t - true_tdoa - slip / f) / 0.01) ** 2)
    c = 0.6 * env * np.cos(2 * np.pi * f * (t - true_tdoa))
    return xcorr.PairCorrelation(t, c, np.abs(t) <= max_lag, fs, "cc", max_lag)


def test_joint_selection_fixes_a_cycle_slip():
    toa = {"1": 0.0, "2": 0.1234, "3": -0.0567, "4": 0.2011}
    names = list(toa)
    corrs = {(i, j): _fringes(toa[i] - toa[j], slip=0.6 if (i, j) == ("1", "2") else 0)
             for k, i in enumerate(names) for j in names[k + 1:]}
    indep = {p: c.estimate() for p, c in corrs.items()}
    assert abs(indep[("1", "2")].tdoa - (toa["1"] - toa["2"]) - 1 / 150) < 1e-4  # one cycle off on its own
    joint, score = xcorr.joint_tdoas(corrs)
    # the right fringe (a wrong one is 6.7 ms off); the off-centre envelope pulls the slipped pair's fringe ~45 us
    for (i, j), e in joint.items():
        assert abs(e.tdoa - (toa[i] - toa[j])) < 1e-4, (i, j)
    assert all(abs(v) < 1e-4 for v in xcorr.closure(joint).values())
    assert 0 < score <= 0.6


def test_joint_selection_with_three_drifters_and_with_two():
    toa = {"a": 0.0, "b": -0.21, "c": 0.05}
    corrs = {("a", "b"): _fringes(0.21), ("a", "c"): _fringes(-0.05, slip=-0.6), ("b", "c"): _fringes(-0.26)}
    joint, _ = xcorr.joint_tdoas(corrs)
    assert abs(joint[("a", "c")].tdoa + 0.05) < 1e-4
    two = {("a", "b"): _fringes(0.21, slip=0.6)}
    est, _ = xcorr.joint_tdoas(two)  # nothing to cross-check: the highest peak
    assert abs(est[("a", "b")].tdoa - two[("a", "b")].estimate().tdoa) < 1e-12


def test_pair_tdoa_is_the_highest_peak_of_pair_correlation():
    rng = np.random.default_rng(2)
    fs = 8000
    x = rng.normal(size=fs)
    a, b = x[100:4100], x[80:4080]  # a lags b by 20 samples... b leads: toa_a - toa_b = -20 / fs
    pc = xcorr.pair_correlation(a, b, fs, 0.01)
    e = xcorr.pair_tdoa(a, b, fs, 0.01)
    assert e == pc.estimate() and abs(e.tdoa + 20 / fs) < 1e-5
    assert pc.peaks(3)[0][0] == e.tdoa and len(pc.peaks(3)) == 3
