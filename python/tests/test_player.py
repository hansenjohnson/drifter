import numpy as np
import pytest

pytest.importorskip("PySide6.QtMultimedia")
from tdoa.gui.player import prepare  # noqa: E402


def test_prepare_speed_changes_duration_and_pitch():
    fs, out = 44100, 48000
    t = np.arange(fs) / fs
    x = np.sin(2 * np.pi * 100 * t)
    y = prepare(x, fs, out, speed=4)
    assert abs(y.size - out / 4) <= 2  # 1 s of audio lasts 0.25 s at 4x
    f = np.fft.rfftfreq(y.size, 1 / out)[np.argmax(np.abs(np.fft.rfft(y)))]
    assert abs(f - 400) < 8  # and 100 Hz is heard at 400 Hz
    assert np.abs(y).max() <= 1


def test_prepare_lowpass_and_robust_normalisation():
    fs = 44100
    rng = np.random.default_rng(1)
    x = 0.01 * rng.standard_normal(fs)
    x[1000] = 1.0  # one loud click should not set the level
    y = prepare(x, fs, fs, lowpass=500)
    P = np.abs(np.fft.rfft(y)) ** 2
    f = np.fft.rfftfreq(y.size, 1 / fs)
    assert P[f > 1000].sum() < 0.01 * P[f < 500].sum()
    assert np.percentile(np.abs(y), 99.9) == pytest.approx(0.5, rel=0.05)
