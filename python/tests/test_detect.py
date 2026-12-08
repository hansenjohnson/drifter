import numpy as np
import pytest
from scipy import signal

from tdoa.analysis.detect import detect_transients, detect_upcalls

FS = 44100


def upcall(f0=90.0, f1=190.0, dur=0.9, amp=0.05):
    t = np.arange(int(dur * FS)) / FS
    return amp * np.hanning(t.size) * signal.chirp(t, f0, dur, f1, method="quadratic", vertex_zero=True)


@pytest.fixture(scope="module")
def scene():
    rng = np.random.default_rng(0)
    x = 0.002 * rng.standard_normal(40 * FS)
    calls = [5.0, 17.3, 31.6]
    for t0 in calls:
        c = upcall()
        i = int(t0 * FS)
        x[i:i + c.size] += c
    # broadband knocks (exponentially decaying noise bursts)
    knocks = [9.20000, 12.48000, 24.71234]
    for t0 in knocks:
        n = int(0.03 * FS)
        burst = 0.2 * rng.standard_normal(n) * np.exp(-np.arange(n) / (0.004 * FS))
        i = int(round(t0 * FS))
        x[i:i + n] += burst
    # flat harmonic tone that should not be called an upcall
    t = np.arange(int(2.0 * FS)) / FS
    tone = sum(0.03 / k * np.sin(2 * np.pi * 120 * k * t) for k in (1, 2, 3)) * np.hanning(t.size)
    i = int(36.0 * FS)
    x[i:i + t.size] += tone
    return x.astype(np.float32), calls, knocks


def test_upcalls_found_and_tone_and_knocks_rejected(scene):
    x, calls, knocks = scene
    dets = detect_upcalls(x, FS)
    starts = sorted(d.start / FS for d in dets)
    assert len(dets) == len(calls), starts
    for t0, s in zip(calls, starts):
        assert abs(s - t0) < 0.15
    for d in dets:
        assert 70 <= d.f_low <= 120 and 160 <= d.f_high <= 220


def test_transient_onsets_are_sample_accurate(scene):
    x, _, knocks = scene
    dets = detect_transients(x, FS)
    for t0 in knocks:
        near = [d for d in dets if abs(d.onset / FS - t0) < 0.05]
        assert near, f"knock at {t0} not detected"
        assert abs(near[0].onset / FS - t0) < 0.5e-3
