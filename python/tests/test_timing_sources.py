import os

import numpy as np
import soundfile as sf
from scipy import signal
from scipy.special import sici

from tdoa.analysis.io import Recording, parse_stem, parse_tim
from tdoa.analysis.ppsdetect import find_edges, label_edges
from tdoa.analysis.timing import ALSA_TS_LATENCY_S, file_clock, system_to_gps

FS = 44100
STEM = "001-UNIT1-2026-04-20_172000"


def make_rec(tmp_path, data):
    sf.write(tmp_path / f"{STEM}.wav", data, FS, subtype="PCM_16")
    return Recording(tmp_path / f"{STEM}.wav", *parse_stem(STEM))


def test_alsa_timestamps_recover_start_and_rate(tmp_path):
    rng = np.random.default_rng(2)
    dur, ppm, t0 = 120, 7.0, 1776705600.123456
    fs_true = FS * (1 + ppm * 1e-6)
    rec = make_rec(tmp_path, np.zeros(dur * FS, dtype=np.int16))
    # kernel timestamps every period, late by interrupt latency (exponential, mean 50 us),
    # with a few badly delayed ones
    periods = np.arange(1024, dur * FS, 1024)
    frame = periods + rng.integers(0, 300, periods.size)  # frames available beyond the period read
    late = rng.exponential(50e-6, frame.size)
    late[rng.choice(frame.size, 20, replace=False)] += 5e-3
    # timestamps also run a fixed latency behind the audio (ADC filter + DMA), which file_clock removes
    t_gps = t0 + frame / fs_true + ALSA_TS_LATENCY_S + late
    clock_fast = 300e-6  # system clock reads 300 us ahead of GPS
    t_sys = t_gps + clock_fast
    with open(rec.tim_path, "w") as f:
        f.write("# unit=1\n# rate=44100\nframe,sec,nsec,avail\n")
        for fr, t in zip(frame, t_sys):
            f.write(f"{fr},{int(t)},{int(round((t % 1) * 1e9))},0\n")
        f.write("12345,17767")  # line cut short by a power loss
    with open(rec.gps_path, "w") as f:
        for s in range(int(t0) - 2, int(t0) + dur + 3):
            ns = int(round(clock_fast * 1e9))
            f.write(f'{{"class":"PPS","real_sec":{s},"real_nsec":0,"clock_sec":{s},"clock_nsec":{ns}}}\n')

    tim = parse_tim(rec.tim_path)
    assert tim.frame.size == frame.size and tim.header["rate"] == "44100"
    c = file_clock(rec)  # "best": mono wav, so falls through pps-audio to alsa-ts
    assert c.method == "alsa-ts"
    assert abs(c.t0 - t0) < 20e-6
    assert abs(c.fs / fs_true - 1) < 0.1e-6


def write_pps(path, first_second, offsets):
    """A .gps file of PPS records, one per second, with the given system-minus-GPS offsets (seconds)."""
    with open(path, "w") as f:
        for s, off in enumerate(offsets, first_second):
            ns = s * 10**9 + int(round(off * 1e9))
            f.write(f'{{"class":"PPS","real_sec":{s},"real_nsec":0,'
                    f'"clock_sec":{ns // 10**9},"clock_nsec":{ns % 10**9}}}\n')


def test_alsa_clock_survives_chrony_correcting_the_clock(tmp_path):
    """The clock was 2.8 ms slow when the file started, and chrony pulled it in over ~3 s.

    PPS offsets as logged by drifter 2 on 2026-12-11 (dep_105, file 001). Rejecting the first
    ones as outliers put the whole file 0.8 ms off, with a claimed uncertainty of 20 us.
    """
    rng = np.random.default_rng(3)
    dur, t0 = 120, 1776705600.4
    offsets = np.full(dur + 3, -1e-6)
    offsets[:8] = [-2845e-6, -2824e-6, -1761e-6, -5e-6, -4e-6, -8e-6, -8e-6, -10e-6]
    first = int(t0)
    rec = make_rec(tmp_path, np.zeros(dur * FS, dtype=np.int16))
    write_pps(rec.gps_path, first, offsets)
    frame = np.arange(1024, dur * FS, 1024)
    t_gps = t0 + frame / FS
    t_sys = t_gps + np.interp(t_gps, first + np.arange(offsets.size), offsets)
    t_sys += ALSA_TS_LATENCY_S + rng.exponential(10e-6, frame.size)
    with open(rec.tim_path, "w") as f:
        f.write("# unit=1\n# rate=44100\nframe,sec,nsec,avail\n")
        for fr, t in zip(frame, t_sys):
            f.write(f"{fr},{int(t)},{int(round((t % 1) * 1e9))},0\n")

    c = file_clock(rec)
    assert c.method == "alsa-ts"
    assert np.abs(c.time(frame) - t_gps).max() < 20e-6


def test_late_pps_interrupts_are_rejected(tmp_path):
    """Isolated late edges are dropped wherever they fall, including first and last."""
    rec = make_rec(tmp_path, np.zeros(FS, dtype=np.int16))
    first, offsets = 1776705600, np.full(60, 50e-6)
    offsets[[0, 20, 21, 59]] += 5e-3
    write_pps(rec.gps_path, first, offsets)
    t = first + np.linspace(0.5, 58.5, 200)
    assert np.abs(system_to_gps(t, rec.gps()) - (t - 50e-6)).max() < 1e-6


def pps_channel(n, t0, fs_true, amp=0.03, width_s=0.1):
    """Band-limited PPS pulses (rising edge at each whole second) through a 5 Hz ADC high-pass."""
    k = np.arange(n)
    x = np.zeros(n)
    for sec in range(int(np.ceil(t0)), int(t0 + n / fs_true) + 1):
        e = (sec - t0) * fs_true          # fractional sample of the rising edge
        f = e + width_s * fs_true         # falling edge
        for pos, sign in ((e, 1), (f, -1)):
            m = (k > pos - 200) & (k < pos + 200)
            x[m] += sign * amp * (0.5 + sici(0.9 * np.pi * (k[m] - pos))[0] / np.pi)
            x[k >= pos + 200] += sign * amp
    b, a = signal.butter(1, 5, "highpass", fs=FS)
    return signal.lfilter(b, a, x)


def test_pps_channel_recovers_start_and_rate(tmp_path):
    rng = np.random.default_rng(3)
    dur, ppm, t0 = 20, -5.0, 1776705600.3721
    fs_true = FS * (1 + ppm * 1e-6)
    n = dur * FS
    hydro = 0.01 * rng.standard_normal(n)
    pps = pps_channel(n, t0, fs_true) + 1e-4 * rng.standard_normal(n)
    rec = make_rec(tmp_path, np.stack([hydro, pps], axis=1))
    # metadata anchor (mtime) off by 0.2 s: good enough to number the PPS pulses
    end = t0 + n / FS + 0.2
    os.utime(rec.wav, ns=(int(end * 1e9), int(end * 1e9)))

    edges = find_edges(pps, FS)
    assert edges.size == dur
    assert np.array_equal(label_edges(t0 + 0.2 + edges / FS), np.arange(np.ceil(t0), np.ceil(t0) + dur))

    c = file_clock(rec)
    assert c.method == "pps-audio"
    assert abs(c.t0 - t0) < 20e-6
    assert abs(c.fs / fs_true - 1) < 0.1e-6


def test_label_edges_refuses_ambiguous_coarse_time():
    assert label_edges(np.array([10.5, 11.5, 12.5])) is None
    assert np.array_equal(label_edges(np.array([10.2, 11.2, 12.2])), [10, 11, 12])


def pps_recording(tmp_path, dur, t0, fs_of_t, stem=STEM):
    """Two-channel recording whose ADC rate follows fs_of_t(seconds into file); PPS on channel 2."""
    rng = np.random.default_rng(4)
    # sample index of each instant: integrate the instantaneous rate
    tt = np.linspace(0, dur, 2001)
    rate = fs_of_t(tt)
    samples = np.concatenate([[0], np.cumsum(0.5 * (rate[1:] + rate[:-1]) * np.diff(tt))])
    n = int(samples[-1])
    k = np.arange(n)
    pps = np.zeros(n)
    for sec in range(int(np.ceil(t0)), int(t0 + dur)):
        e = np.interp(sec - t0, tt, samples)  # fractional sample of the edge
        m = (k > e - 200) & (k < e + 200)
        pps[m] += 0.03 * (0.5 + sici(0.9 * np.pi * (k[m] - e))[0] / np.pi)
        pps[k >= e + 200] += 0.03
        f = np.interp(sec - t0 + 0.1, tt, samples)
        m = (k > f - 200) & (k < f + 200)
        pps[m] -= 0.03 * (0.5 + sici(0.9 * np.pi * (k[m] - f))[0] / np.pi)
        pps[k >= f + 200] -= 0.03
    b, a = signal.butter(1, 5, "highpass", fs=FS)
    pps = signal.lfilter(b, a, pps) + 1e-4 * rng.standard_normal(n)
    data = np.stack([0.01 * rng.standard_normal(n), pps], axis=1)
    sf.write(tmp_path / f"{stem}.wav", data, FS, subtype="PCM_16")
    rec = Recording(tmp_path / f"{stem}.wav", *parse_stem(stem))
    end = t0 + n / FS + 0.2  # coarse metadata anchor, 0.2 s off
    os.utime(rec.wav, ns=(int(end * 1e9), int(end * 1e9)))
    return rec, tt, samples


def test_pps_clock_follows_drift_within_file(tmp_path):
    # oscillator warming up: rate drifts by 1.5 ppm over the file, i.e. ~25 us of timing curvature
    dur, t0 = 60, 1776705600.25
    rec, tt, samples = pps_recording(tmp_path, dur, t0, lambda t: FS * (1 + (5 + 1.5 * t / dur) * 1e-6))
    c = file_clock(rec)
    assert c.method == "pps-audio" and c.knots is not None
    # check midway between PPS edges, where only interpolation can be right
    t_true = np.arange(2.5, dur - 2, 1.0)
    s = np.interp(t_true, tt, samples)
    assert np.abs(c.time(s) - (t0 + t_true)).max() < 2e-6
    line = c.t0 + s / c.fs
    assert np.abs(line - (t0 + t_true)).max() > 4e-6  # a single line could not have done this
    assert np.allclose(c.sample(c.time(s)), s, atol=0.02)


def test_pps_clock_is_cached_and_pending_until_computed(tmp_path, cache_dir):
    dur, t0 = 10, 1776705600.6
    rec, _, _ = pps_recording(tmp_path, dur, t0, lambda t: FS * (1 + 3e-6) + 0 * t)
    fast = file_clock(rec, compute_pps=False)
    assert fast.method == "mtime" and fast.pending
    c = file_clock(rec)
    assert c.method == "pps-audio" and not c.pending
    assert any(cache_dir.rglob("*.json"))
    cached = file_clock(rec, compute_pps=False)
    assert cached.method == "pps-audio" and not cached.pending
    assert cached.t0 == c.t0 and np.array_equal(cached.knots[1], c.knots[1])
    # a changed file invalidates the entry
    os.utime(rec.wav, ns=(1, 1))
    assert file_clock(rec, compute_pps=False).pending


def test_mono_recording_is_never_pending(tmp_path):
    rec = make_rec(tmp_path, np.zeros(FS, dtype=np.int16))
    c = file_clock(rec, compute_pps=False)
    assert not c.pending and c.method != "pps-audio"


def test_carried_offsets_stay_within_a_deployment_folder(tmp_path):
    from tdoa.analysis.timing import carried_offsets
    recs = []
    for dep, offsets in (("dep_01", [None, 3.0]), ("dep_02", [None, None])):
        d = tmp_path / dep
        d.mkdir()
        for i, off in enumerate(offsets, 1):
            stem = f"{i:03d}-UNIT1-2026-04-20_17{i:02d}00"
            sf.write(d / f"{stem}.wav", np.zeros(100, dtype=np.int16), FS, subtype="PCM_16")
            if off is not None:
                (d / f"{stem}.gps").write_text(
                    f'{{"class":"PPS","real_sec":100,"real_nsec":0,"clock_sec":{100 + int(off)},"clock_nsec":0}}\n')
            recs.append(Recording(d / f"{stem}.wav", *parse_stem(stem)))
    out = {r.wav.parent.name + "/" + r.stem[:3]: v for r, v in carried_offsets(recs).items()}
    # dep_01/001 takes the offset from dep_01/002; dep_02 has no PPS, and must not borrow dep_01's
    assert out == {"dep_01/001": 3.0}


def test_unwired_pps_channel_with_a_1hz_disturbance_is_not_a_clock(tmp_path):
    # drifters 1 and 4 (2026-12-17): channel 2 recorded with nothing wired to it, but a 1 Hz burst
    # (likely the GPS module's NMEA output) shows up ~0.2 s after the second in about half the
    # seconds, with tens of us of jitter. Fitting it gave clocks 0.2-0.34 s off.
    rng = np.random.default_rng(5)
    dur, t0 = 60, 1776705600.37
    n = dur * FS
    k = np.arange(n)
    x = 1e-4 * rng.standard_normal(n)
    for sec in range(int(np.ceil(t0)), int(t0 + dur)):
        if rng.random() < 0.5:
            continue
        e = (sec + 0.2 + 70e-6 * rng.standard_normal() - t0) * FS
        m = (k > e) & (k < e + 400)
        x[m] += 0.02 * np.exp(-(k[m] - e) / 80)
    rec = make_rec(tmp_path, np.stack([0.01 * rng.standard_normal(n), x], axis=1))
    end = t0 + n / FS + 0.02
    os.utime(rec.wav, ns=(int(end * 1e9), int(end * 1e9)))
    assert find_edges(x, FS).size > 10  # the detector does see something ...
    assert file_clock(rec).method == "mtime"  # ... but it is not taken as a clock
