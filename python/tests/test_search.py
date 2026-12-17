import json
import math

import numpy as np
import pytest

from tdoa.analysis import io, search, sim
from tdoa.analysis.session import Session

T0 = 1776705600.0
FS = 8820


class Memory:
    """An AudioSource over arrays in memory: sample 0 at GPS time 0, optional gaps and positions."""

    def __init__(self, audio, fs=FS, pos=None, gaps=None, clock="test", unc=0.0):
        self.audio, self.fs, self.pos = audio, fs, pos or {}
        self.gaps, self.clock, self.unc = gaps or {}, clock, unc

    def units(self):
        return list(self.audio)

    def clip(self, unit, t0, t1):
        x = self.audio[unit]
        i0, n = int(round(t0 * self.fs)), int(round((t1 - t0) * self.fs))
        out, valid = np.zeros(n), np.zeros(n, dtype=bool)
        a, b = max(i0, 0), min(i0 + n, x.size)
        if b > a:
            out[a - i0:b - i0], valid[a - i0:b - i0] = x[a:b], True
        for g0, g1 in self.gaps.get(unit, []):
            j0, j1 = max(0, int(round(g0 * self.fs)) - i0), max(0, int(round(g1 * self.fs)) - i0)
            out[j0:j1], valid[j0:j1] = 0.0, False
        return search.Clip(out, self.fs, i0 / self.fs, valid, self.clock, self.unc) if valid.any() else None

    def position(self, unit, t):
        return self.pos.get(unit)


def scene(delays, snr=1.0, seconds=30.0, seed=0, kind="upcall", t_call=15.0, rng_noise=None):
    """Units hearing one call, unit k delays[k] seconds after t_call, in white noise."""
    rng = np.random.default_rng(seed)
    call = sim.CallShape(kind)
    t = np.arange(int(seconds * FS)) / FS
    audio = {u: snr * call.evaluate(t - t_call - d) + rng.standard_normal(t.size) for u, d in delays.items()}
    return audio, call


def test_finds_the_delays_and_closures():
    delays = {"1": 0.0, "2": 0.0832, "3": -0.0415, "4": 0.21}
    audio, call = scene(delays, snr=1.0)
    res = search.find(Memory(audio), search.Selection("1", 14.9, 16.2, *call.band), search.Settings(max_lag_s=0.4))
    assert res.status == "ok" and res.joint and len(res.closures) == 3
    for u in ("2", "3", "4"):
        m = res.matches[u]
        assert m.ok and m.grade == "good"
        assert m.delay_s == pytest.approx(delays[u], abs=2 / FS)
        assert m.peak > 2 * m.chance and m.beaten == 0 and m.null_blocks >= 2
    assert max(abs(v) for v in res.closures.values()) < 2 / FS
    # the JSON form the base station's API will serve
    d = json.loads(json.dumps(res.as_dict()))
    assert d["selection"]["unit"] == "1" and {m["unit"] for m in d["matches"]} == {"2", "3", "4"}


def test_no_sound_is_graded_poor():
    rng = np.random.default_rng(3)
    audio = {u: rng.standard_normal(30 * FS) for u in "12"}
    for k in range(5):
        res = search.find(Memory(audio), search.Selection("1", 10 + k, 11 + k, 50, 300),
                          search.Settings(max_lag_s=0.3))
        assert res.matches["2"].grade == "poor"


def test_chance_model_matches_white_noise():
    """chance_peak is the median highest noise peak over the searched lags (module doc: 0.9-1.0 x)."""
    rng = np.random.default_rng(1)
    peaks = []
    for _ in range(30):
        a, b = rng.standard_normal(4 * FS), rng.standard_normal(4 * FS)
        ya = search._prefilter(a, FS, (200, 1000), "band", None, FS // 2, 0)
        yb = search._prefilter(b, FS, (200, 1000), "band", None, FS // 2, 0)
        c, _ = search.ncc(ya[FS:FS + FS // 2], yb[int(1.25 * FS - 0.2 * FS):int(1.75 * FS + 0.2 * FS)])
        peaks.append(c.max())
    assert np.median(peaks) / search.chance_peak(800, 0.5, 0.2) == pytest.approx(0.95, abs=0.1)


def test_lag_limit_comes_from_positions_clocks_and_the_slowest_sound_speed():
    audio, call = scene({"1": 0.0, "2": 0.05})
    pos = {"1": (43.67, -70.24), "2": (43.67, -70.24 + 300 / 80600)}  # ~300 m east
    sel = search.Selection("1", 14.9, 16.2, *call.band)
    m = search.find(Memory(audio, pos=pos, unc=0.02), sel).matches["2"]
    assert m.distance_m == pytest.approx(300, rel=0.02)
    slowest = search.SOUND_SPEED - search.SOUND_SPEED_TOL
    assert m.max_lag_s == pytest.approx(m.distance_m / slowest + 0.02 + 0.02 + search.LAG_MARGIN_S)
    assert m.delay_s == pytest.approx(0.05, abs=2 / FS)
    # a sound speed measured on site narrows the search
    res = search.find(Memory(audio, pos=pos, unc=0.02), sel, search.Settings(sound_speed=1480, sound_speed_tol=5))
    m2 = res.matches["2"]
    assert m2.max_lag_s == pytest.approx(m.distance_m / 1475 + 0.02 + 0.02 + search.LAG_MARGIN_S)
    assert res.as_dict()["settings"]["sound_speed"] == 1480
    # unknown positions: assume max_spacing_m
    m = search.find(Memory(audio, unc=0.02), sel, search.Settings(max_spacing_m=1000)).matches["2"]
    assert math.isnan(m.distance_m) and m.max_lag_s == pytest.approx(1000 / slowest + 0.04 + search.LAG_MARGIN_S)


def test_slow_water_at_endfire_stays_inside_the_search():
    """2 km apart, source in line with both, water at 1445 m/s, perfect clocks: the delay is 1.384 s, more
    than 2000 / 1500 + 10 ms. The search must still reach it."""
    delay = 2000 / 1445
    assert delay > 2000 / 1500 + search.LAG_MARGIN_S
    audio, call = scene({"1": 0.0, "2": delay}, snr=1.0)
    pos = {"1": (43.67, -70.24), "2": (43.67, -70.24 + 2000 / 80600)}
    res = search.find(Memory(audio, pos=pos, unc=0.0), search.Selection("1", 14.9, 16.2, *call.band))
    m = res.matches["2"]
    assert m.max_lag_s > delay
    assert m.delay_s == pytest.approx(delay * m.distance_m / 2000, abs=0.01)  # (the test positions are approximate)


def test_settings_validate_and_round_trip():
    s = search.Settings.from_dict({"sound_speed": "1487", "sound_speed_tol": 4, "joint": "false"})
    assert s.sound_speed == 1487.0 and s.slowest_sound_speed == 1483.0 and s.joint is False
    assert search.Settings.from_dict(json.loads(json.dumps(s.as_dict()))) == s
    assert search.Settings.from_dict({"max_lag_s": ""}, base=s) == s  # empty field = not set
    for bad in ({"sound_speed": 150}, {"sound_speed": "fast"}, {"sound_speed_tol": -1}, {"method": "magic"},
                {"max_lag_s": 0}, {"colour": "blue"}):
        with pytest.raises(ValueError):
            search.Settings.from_dict(bad)


def test_gaps_and_missing_audio():
    audio, call = scene({"1": 0.0, "2": 0.05, "3": 0.0})
    audio["3"] = audio["3"][:5 * FS]  # unit 3 stopped recording long before
    src = Memory(audio, gaps={"2": [(14.0, 17.0)]})
    res = search.find(src, search.Selection("1", 14.9, 16.2, *call.band), search.Settings(max_lag_s=0.3))
    assert res.matches["2"].status == "gap" and res.matches["3"].status == "no audio"
    assert res.closures == {}
    res = search.find(Memory(audio, gaps={"1": [(15.0, 16.0)]}), search.Selection("1", 14.9, 16.2, 50, 300))
    assert "gap" in res.status
    assert "between" in search.find(Memory(audio), search.Selection("1", 15, 15.001, 50, 300)).status


def test_whitening_ignores_a_shared_tone():
    """A loud steady tone on both units (a boat's engine line) shouldn't decide the match."""
    audio, call = scene({"1": 0.0, "2": 0.12}, snr=1.0)
    t = np.arange(audio["1"].size) / FS
    for u, ph in (("1", 0.0), ("2", 1.3)):
        audio[u] = audio[u] + 20 * np.sin(2 * np.pi * 120.0 * t + ph)
    sel = search.Selection("1", 14.9, 16.2, *call.band)
    m = search.find(Memory(audio), sel, search.Settings("whiten", max_lag_s=0.3)).matches["2"]
    assert m.method == "whiten" and m.delay_s == pytest.approx(0.12, abs=2 / FS)


def test_envelope_method_is_coarse_but_close():
    audio, call = scene({"1": 0.0, "2": -0.07}, snr=2.0)
    m = search.find(Memory(audio), search.Selection("1", 14.9, 16.2, *call.band),
                    search.Settings("envelope", max_lag_s=0.3)).matches["2"]
    assert m.delay_s == pytest.approx(-0.07, abs=0.005)


def test_resamples_a_unit_at_another_rate():
    call = sim.CallShape("upcall")
    rng = np.random.default_rng(0)
    t1, t2 = np.arange(30 * FS) / FS, np.arange(30 * 2 * FS) / (2 * FS)
    audio = {"1": call.evaluate(t1 - 15) + 0.5 * rng.standard_normal(t1.size),
             "2": call.evaluate(t2 - 15.03) + 0.5 * rng.standard_normal(t2.size)}

    class TwoRates(Memory):
        def clip(self, unit, t0, t1):
            self.fs = FS if unit == "1" else 2 * FS
            return super().clip(unit, t0, t1)

    m = search.find(TwoRates(audio), search.Selection("1", 14.9, 16.2, *call.band),
                    search.Settings(max_lag_s=0.2)).matches["2"]
    assert m.delay_s == pytest.approx(0.03, abs=2 / FS)


def test_session_source_on_simulated_recordings(tmp_path):
    rx = sim.receivers_at(sim.grid(2, 2, 400), names=["1", "2", "3", "4"])
    src = sim.Source((50, 80, 10), T0 + 8.0, sim.CallShape("upcall"), snr_db=10)
    sc = sim.simulate(rx, [src], 16.0, 44100, t0=T0, noise=sim.WhiteNoise(0.01), seed=4)
    sc.save_drifter(tmp_path / "rec", file_s=5.0)  # the call crosses file boundaries
    a = sc.arrival("2")
    res = search.find(search.SessionSource(Session(io.scan(tmp_path / "rec"))),
                      search.Selection("2", a.toa_unit - 0.05, a.toa_unit + 1.05, 50, 300))
    truth = sc.tdoa(0, apparent=True)
    for u, m in res.matches.items():
        assert m.ok and m.clock == "mtime"
        assert m.distance_m == pytest.approx(math.dist(rx[int(u) - 1].pos[:2], rx[1].pos[:2]), rel=0.01)
        assert m.delay_s == pytest.approx(truth[int(u) - 1, 1], abs=3e-4)


def test_cli(tmp_path, capsys):
    rx = sim.receivers_at(sim.line(2, 300), names=["1", "2"])
    sc = sim.simulate(rx, [sim.Source((100, 50, 10), T0 + 5.0, sim.CallShape("upcall"), snr_db=10)], 10.0, 44100,
                      t0=T0, noise=sim.WhiteNoise(0.01), seed=1)
    sc.save_drifter(tmp_path / "rec")
    a = sc.arrival("1")
    assert search.main([str(tmp_path / "rec"), "--unit", "1", "--start", str(a.toa_unit - 0.05), "--length", "1.1",
                        "--band", "50-300", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["matches"][0]["delay_s"] == pytest.approx(sc.tdoa(0, apparent=True)[1, 0], abs=3e-4)
    assert search.parse_time("2026-04-20 17:20:00") == T0


def tone_scene(delay=0.12):
    """Two units hearing an upcall and a loud shared 115 Hz engine line, in the call's band."""
    audio, call = scene({"1": 0.0, "2": delay}, snr=1.0)
    t = np.arange(audio["1"].size) / FS
    for u, ph in (("1", 0.0), ("2", 1.3)):
        audio[u] = audio[u] + 20 * np.sin(2 * np.pi * 115.0 * t + ph)
    return audio, call


def test_a_gap_in_the_noise_stretch_steps_back_instead_of_dropping_whitening():
    """CCB 2026-04-20 17:25:01: a file-boundary gap where unit 1's noise stretch would be made it fall back to
    band-pass only, against a whitened template: correlation ~0 everywhere, and the call was missed."""
    audio, call = tone_scene()
    sel = search.Selection("1", 14.9, 16.2, *call.band)
    settings = search.Settings(max_lag_s=0.3)
    # unit 2's search stretch starts ~11.85 s, so its first-choice noise stretch is ~9.0-11.6 s: put a gap in it
    res = search.find(Memory(audio, gaps={"2": [(10.0, 10.2)]}), sel, settings)
    m = res.matches["2"]
    assert m.method == "whiten" and m.noise == "before"
    assert m.delay_s == pytest.approx(0.12, abs=2 / FS) and m.grade == "good"


def test_noise_from_the_search_stretch_when_there_is_none_before():
    audio, call = tone_scene()
    audio["2"][:12 * FS] = 0.0
    res = search.find(Memory(audio, gaps={"2": [(0.0, 12.0)]}), search.Selection("1", 14.9, 16.2, *call.band),
                      search.Settings(max_lag_s=0.3))
    m = res.matches["2"]
    assert m.method == "whiten" and m.noise == "search stretch"
    assert m.delay_s == pytest.approx(0.12, abs=2 / FS)


def test_every_unit_is_filtered_like_the_template():
    """No noise for the template: nobody is whitened (a whitened template against unwhitened audio, or the
    other way round, correlates where one has energy and the other had it removed)."""
    audio, call = scene({"1": 0.0, "2": 0.12}, snr=2.0)
    src = Memory(audio, gaps={"1": [(0.0, 14.7)]})  # the selected unit's audio starts just before the call
    res = search.find(src, search.Selection("1", 14.9, 16.2, *call.band), search.Settings(max_lag_s=0.3))
    assert res.method == "band" and res.settings.method == "whiten"
    assert res.matches["2"].method == "band" and res.matches["2"].delay_s == pytest.approx(0.12, abs=2 / FS)
    assert "every unit band" in search.format_result(res)


def knock_scene(delays, fs=44100, seconds=6.0, t_knock=3.0, seed=7, clip_at=None, snr_db=40.0):
    """Units hearing a struck pipe, unit k delays[k] after t_knock: a sharp onset, then ringing whose frequency
    and phase differ by unit (as on 2026-12-17, where the ringing was incoherent between hydrophones), a
    weaker echo 12 ms later and the next strike 1.5 s later; in white noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * fs)) / fs
    out = {}
    for i, (u, d) in enumerate(delays.items()):
        x = rng.standard_normal(t.size)
        amp = 10 ** (snr_db / 20)
        f_ring = 2500 + 400 * i
        for t_hit, a in ((t_knock + d, 1.0), (t_knock + d + 0.012, 0.3), (t_knock + 1.5 + d, 0.8)):
            tt = t - t_hit
            on = tt >= 0
            x[on] += a * amp * np.exp(-tt[on] / 0.004) * np.sin(2 * np.pi * f_ring * tt[on] + 0.7 * i)
        if clip_at is not None:
            x = np.clip(x, -clip_at, clip_at)
        out[u] = x
    return out


def test_onset_method_times_impulses_by_their_first_arrival():
    delays = {"1": 0.0, "2": 0.0412, "3": -0.0233, "4": 0.0871}
    fs = 44100
    audio = knock_scene(delays, fs)
    src = Memory(audio, fs=fs, pos={"1": (43.67, -70.24), "2": (43.6705, -70.24), "3": (43.67, -70.2406),
                                    "4": (43.671, -70.2405)})
    res = search.find(src, search.Selection("1", 2.99, 3.05, 500, 5000), search.Settings("onset", 1481, 10))
    assert res.status == "ok" and res.method == "onset" and not res.joint
    assert res.ref_onset_t == pytest.approx(3.0, abs=2e-4)  # a little up the rise: the same on every unit
    for u in ("2", "3", "4"):
        m = res.matches[u]
        assert m.ok and m.grade == "good" and m.method == "onset"
        # the ringing's phase differs by unit, which moves the threshold crossing a little (as in the field)
        assert m.delay_s == pytest.approx(delays[u], abs=1e-4)
        assert m.peak > m.chance + search.ONSET_GOOD_DB
        assert not any(abs(t - delays[u] - 0.012) < 0.002 for t, _ in m.alternatives)  # its echo isn't another
    json.dumps(res.as_dict())
    # a hydrophone that clips: the rise is still where it was
    clipped = knock_scene(delays, fs, clip_at=30.0)
    res = search.find(Memory(clipped, fs=fs, pos=src.pos), search.Selection("1", 2.99, 3.05, 500, 5000),
                      search.Settings("onset", 1481, 10))
    for u in ("2", "3", "4"):
        assert res.matches[u].delay_s == pytest.approx(delays[u], abs=1e-4)


def test_onset_method_on_noise_is_poor():
    rng = np.random.default_rng(4)
    fs = 44100
    audio = {u: rng.standard_normal(6 * fs) for u in "12"}
    res = search.find(Memory(audio, fs=fs), search.Selection("1", 3.0, 3.06, 500, 5000),
                      search.Settings("onset", max_lag_s=0.2))
    assert res.status == "ok" and res.matches["2"].grade == "poor"
