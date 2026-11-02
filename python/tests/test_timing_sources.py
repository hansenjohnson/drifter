import os

import numpy as np
import soundfile as sf
from scipy import signal
from scipy.special import sici

from tdoa.io import Recording, parse_stem, parse_tim
from tdoa.ppsdetect import find_edges, label_edges
from tdoa.timing import file_clock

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
    t_gps = t0 + frame / fs_true + late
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
