import json
import threading
from datetime import datetime, timezone

import numpy as np
import pytest

from tdoa.common import protocol as P
from tdoa.common import testcalls as T
from tdoa.drifter.tx import Streamer, synthetic_source

FS = 8820.0
T0 = 1793735000.25


def inst_freq(x, fs):
    """Mean frequency from zero crossings."""
    z = np.flatnonzero(np.diff(np.signbit(x)))
    return (z.size / 2) / (x.size / fs) if z.size > 2 else 0.0


@pytest.mark.parametrize("kind, power", [("upcall", 1.3), ("fin", 1.0), ("chirp", 1.0)])
def test_sweeps_follow_their_frequency_curve(kind, power):
    d, f0, f1 = T.DEFAULTS[kind]
    fs = 44100.0
    t = np.arange(0, d, 1 / fs)
    y = T.waveform(kind, t, d, f0, f1)  # (the upcall's weak 2nd harmonic adds no zero crossings)
    for c in (0.2, 0.5, 0.8):  # window centres, as fractions of the call
        w = (t > (c - 0.1) * d) & (t < (c + 0.1) * d)
        expected = f0 + (f1 - f0) * c ** power
        assert inst_freq(y[w], fs) == pytest.approx(expected, rel=0.05), (kind, c)


def test_levels_tones_and_broadband_gunshot():
    for kind in T.KINDS:
        s = T.TestSchedule(kind, start=T0, level_db=-20)
        t = T0 + np.arange(0, s.duration + 0.1, 1 / 44100.0)
        # clicks peak at up to 15 kHz: sampled at 44.1 kHz, the true peak can fall between samples
        tol = 0.02 if kind in ("sperm_click", "click_train") else 0.005
        assert abs(np.abs(s.render(t)).max() - 0.1) < tol, kind
    t = np.arange(0, 0.5, 1 / FS)
    assert abs(inst_freq(T.waveform("tone", t, 0.5, 600, 600), FS) - 600) < 5
    # humpback: harmonic stack with a ~350 Hz fundamental
    y = T.waveform("humpback", np.arange(0, 1.5, 1 / FS), 1.5, 350, 350)
    spec = np.abs(np.fft.rfft(y))
    f = np.fft.rfftfreq(y.size, 1 / FS)
    assert 300 < f[spec.argmax()] < 400 and spec[(f > 650) & (f < 750)].max() > 0.3 * spec.max()
    # gunshot: energy spread across the band, ~20 ms long
    g = T.waveform("gunshot", np.arange(0, 0.05, 1 / 44100.0), 0.02, 80, 3000)
    G = np.abs(np.fft.rfft(g, 8192)) ** 2
    fg = np.fft.rfftfreq(8192, 1 / 44100.0)
    assert G[(fg > 80) & (fg < 300)].sum() > 0.05 * G.sum() and G[(fg > 1000) & (fg < 3500)].sum() > 0.05 * G.sum()
    assert np.all(g[int(0.02 * 44100) + 1:] == 0)


def test_render_is_continuous_across_packets_and_repeats():
    s = T.TestSchedule("upcall", start=T0 + 0.3, period=2.0, count=3)
    t = T0 + np.arange(0, 10, 1 / FS)
    whole = s.render(t)
    parts = np.concatenate([s.render(t[i:i + 176]) for i in range(0, t.size, 176)])
    assert np.array_equal(whole, parts)
    on = np.abs(whole) > 0
    starts = t[1:][on[1:] & ~on[:-1]]
    assert np.allclose(starts - T0, [0.3, 2.3, 4.3], atol=2 / FS)  # three calls, then stop
    once = T.TestSchedule("tone", start=T0 + 1, duration=0.5)
    assert np.count_nonzero(once.render(t)) == pytest.approx(0.5 * FS, abs=2)


def test_source_position_sets_each_buoys_delay():
    src = (43.66, -70.25)
    north = (43.66 + 1500 / 111195.0, -70.25)  # 1500 m north
    s = T.TestSchedule("gunshot", start=T0 + 1, source=src)
    assert s.delay(north) == pytest.approx(1.0, abs=1e-3)
    assert s.delay(None) is None and not s.render(T0 + np.arange(0, 3, 1 / FS), None).any()
    t = T0 + np.arange(0, 3, 1 / FS)
    first = t[np.flatnonzero(s.render(t, north))[0]]
    assert first - T0 == pytest.approx(2.0, abs=2 / FS)


def test_streamer_mixes_calls_at_their_gps_times_and_flags_packets():
    sched = T.TestSchedule("tone", start=T0 + 4.0, duration=1.0, f0=500, f1=500, level_db=-12)
    s = Streamer(testcall=sched)
    quiet = lambda t: (np.zeros_like(t), np.zeros_like(t))
    cs = list(synthetic_source("7", threading.Event(), t0=T0, realtime=False, n_chunks=int(8 * 44100 / 1024),
                               signal=quiet))
    pkts = [p for c in cs for p in s.push(c)]
    flagged = [p for p in pkts if p.flags & P.FLAG_TEST]
    assert flagged and all(T0 + 3.97 < p.t_first < T0 + 5.0 for p in flagged)
    amp = 10 ** (-12 / 20)
    inner = [p for p in flagged if p.t_first > T0 + 4.05 and p.t_first + p.n / p.fs < T0 + 4.95]  # past the fades
    assert len(inner) > 40
    for p in inner:
        x = np.frombuffer(p.payload, "<i2") / 32768.0
        t = p.t_first + np.arange(x.size) / p.fs
        assert np.abs(x - amp * np.sin(2 * np.pi * 500 * (t - (T0 + 4.0)))).max() < 2e-3
    assert not any(np.frombuffer(p.payload, "<i2").any() for p in pkts if not p.flags & P.FLAG_TEST)
    raw = P.pack_audio(flagged[0])
    assert P.parse(raw).flags == P.FLAG_TEST


def test_schedule_file_and_times(tmp_path):
    f = str(tmp_path / "testcall.json")
    assert T.load_schedule(f) is None
    s = T.TestSchedule("upcall", start=T0, period=60, source=(43.6, -70.2))
    T.save_schedule(f, s)
    assert T.load_schedule(f) == s and json.load(open(f))["kind"] == "upcall"
    T.save_schedule(f, None)
    assert T.load_schedule(f) is None
    now = datetime(2026, 11, 4, 16, 0, 0, 400000, tzinfo=timezone.utc).timestamp()
    assert T.parse_when("+10", now) == now - 0.4 + 11
    assert T.parse_when("16:30", now) - now == pytest.approx(1799.6)
    assert T.parse_when("15:00", now) - now == pytest.approx(23 * 3600 - 0.4)  # passed today: tomorrow
    assert T.parse_when("2026-11-04T17:00:00", now) - now == pytest.approx(3599.6)
    assert T.next_start(s, T0 + 61) == T0 + 120 and T.next_start(T.TestSchedule(start=T0), T0 + 5) is None
    with pytest.raises(ValueError):
        T.TestSchedule("upcall", period=0.5)  # shorter than the call
    with pytest.raises(ValueError):
        T.TestSchedule("whistle")


def test_cli_writes_schedule_and_runs_on_hosts(tmp_path, monkeypatch, capsys):
    f = str(tmp_path / "tc.json")
    assert T.main(["tone", "--freq", "600", "--duration", "0.3", "--every", "1", "--at", "+5", "--file", f]) == 0
    s = T.load_schedule(f)
    assert (s.kind, s.f0, s.f1, s.duration, s.period) == ("tone", 600, 600, 0.3, 1.0)
    calls = []

    class R:
        returncode, stdout, stderr = 0, "scheduled", ""

    def fake_run(argv, **kw):
        calls.append(argv)
        return R()

    monkeypatch.setattr(T.subprocess, "run", fake_run)
    monkeypatch.setattr(T, "_ssh_target", lambda h: f"admin@{h}.local")
    assert T.main(["upcall", "--every", "60", "--at", "2026-11-04T17:00:00", "--hosts", "drifter2,drifter3"]) == 0
    assert [c[-2] for c in calls] == ["admin@drifter2.local", "admin@drifter3.local"]
    assert calls[0][-1] == calls[1][-1]  # same command, same absolute start, on every buoy
    assert "tdoa.common.testcalls" in calls[0][-1] and "--at 1793811600.000" in calls[0][-1]
    # and that command works on a buoy: run its arguments locally
    import shlex
    remote = shlex.split(calls[0][-1].split("tdoa.common.testcalls ", 1)[1])
    monkeypatch.undo()
    remote[remote.index("--file") + 1] = f
    assert T.main(remote) == 0
    s = T.load_schedule(f)
    assert (s.kind, s.start, s.period) == ("upcall", 1793811600.0, 60.0)
