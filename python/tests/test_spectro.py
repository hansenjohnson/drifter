"""Live spectrograms for the real-time listening page (tdoa.base.spectro)."""

import numpy as np

from tdoa.base import spectro as SP
from tdoa.receive.rx import Block

FS = 8820.0
T0 = 1_800_000_000.0  # a GPS time


def blocks(seconds, unit="2", session=1, start=0, t0=T0, timing=2, freq=500.0, n=353, delay=1.0, valid=True,
           arrival0=None):
    """A tone in packet-sized blocks, starting at sample `start` of `session` (captured at t0 + start/FS)."""
    out = []
    i = start
    while i < start + int(seconds * FS):
        k = np.arange(i, i + n)
        x = (0.5 * np.sin(2 * np.pi * freq * k / FS)).astype(np.float32) if valid else np.zeros(n, np.float32)
        t = t0 + i / FS
        out.append(Block(unit, session, i, t if timing else 0.0, FS, x, valid, timing,
                         arrival=(arrival0 if arrival0 is not None else t) + delay + (i - start) / FS))
        i += n
    return out


def feed(sp, bs):
    times, cols = [], []
    for b in bs:
        r = sp.feed(b)
        if r is not None:
            times.append(r[0])
            cols.append(r[1])
    return (np.concatenate(times), np.concatenate(cols)) if times else (np.zeros(0), np.zeros((0, SP.BINS)))


def test_tone_peaks_in_its_bin_and_columns_follow_gps_time():
    sp = SP.UnitSpectrogram()
    times, cols = feed(sp, blocks(2.0))
    n_samples = len(blocks(2.0)) * 353
    assert abs(len(times) - (n_samples - SP.NFFT) // SP.HOP - 1) <= 1
    assert np.all(np.argmax(cols, axis=1) == round(500 / (FS / SP.NFFT)))
    # a half-scale sine is -6 dB re full scale
    peak_db = SP.DB_MIN + cols.max() * SP.DB_STEP
    assert -8 < peak_db < -5
    # the first column is centred on its frame; then one hop apart
    assert abs(times[0] - (T0 + SP.NFFT / 2 / FS)) < 1e-6
    assert np.allclose(np.diff(times), SP.HOP / FS, rtol=0, atol=1e-6)
    assert sp.clock == "gps"


def test_gap_blocks_make_no_columns_and_sessions_restart():
    sp = SP.UnitSpectrogram()
    a = blocks(1.0)
    gap = blocks(2.0, start=a[-1].sample_index + 353, valid=False)
    b = blocks(1.0, start=gap[-1].sample_index + 353)
    times, _ = feed(sp, a + gap + b)
    t_gap0, t_gap1 = T0 + gap[0].sample_index / FS, T0 + (gap[-1].sample_index + 353) / FS
    inside = (times > t_gap0 + SP.NFFT / FS) & (times < t_gap1 - SP.NFFT / FS)
    assert not inside.any()
    assert (times > t_gap1).any() and (times < t_gap0).any()

    # the drifter restarts: a new session from sample 0, later in time; columns continue at the new time
    t_new = T0 + 100
    times2, _ = feed(sp, blocks(1.0, session=2, t0=t_new))
    assert times2[0] == t_new + SP.NFFT / 2 / FS


def test_a_wrong_clock_falls_back_to_arrival_time():
    sp = SP.UnitSpectrogram()
    wrong = T0 - 200 * 86400  # months off, as one drifter was
    bs = blocks(1.0, t0=wrong, timing=1, arrival0=T0, delay=0.5)
    times, _ = feed(sp, bs)
    assert sp.clock == "arrival"
    assert abs(times[0] - (T0 + 0.5 + SP.NFFT / 2 / FS)) < 0.01

    sp = SP.UnitSpectrogram()
    feed(sp, blocks(1.0, timing=1))  # a believable drifter clock without GPS
    assert sp.clock == "system"


def test_history_is_a_ring_and_ranges_come_in_time_order():
    sp = SP.UnitSpectrogram(history_s=5.0)
    times, _ = feed(sp, blocks(12.0))
    t, d = sp.range(T0, T0 + 100)
    assert len(t) < len(times) and t[-1] == times[-1] and np.all(np.diff(t) > 0)
    assert t[0] > T0 + 5  # the oldest are gone
    t, d = sp.range(times[-10], times[-5])
    assert len(t) == 6 and d.shape == (6, SP.BINS)


def test_pack_round_trip():
    times = T0 + np.arange(3) * 0.03
    data = np.arange(3 * SP.BINS, dtype=np.uint32).reshape(3, SP.BINS).astype(np.uint8)
    unit, t, d = SP.unpack(SP.pack("3", times, data))
    assert unit == "3" and np.array_equal(t, times) and np.array_equal(d, data)
    unit, t, d = SP.unpack(SP.pack("12", np.zeros(0), np.zeros((0, SP.BINS), np.uint8)))
    assert unit == "12" and len(t) == 0 and d.shape == (0, SP.BINS)
