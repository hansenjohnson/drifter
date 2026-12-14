"""The last hour's audio for the real-time listening page (tdoa.base.audio)."""

import numpy as np

from tdoa.base import audio as AU
from tdoa.base import spectro as SP
from tdoa.receive.rx import Block

FS = 8820.0
N = 353
T0 = 1_800_000_000.0


def ramp(i, n):  # every sample tells its index
    return ((np.arange(i, i + n) % 30000) + 1).astype(np.float32) / 32768


def blocks(count, session=1, start=0, t0=T0, valid=True, fs=FS, jitter=None):
    """count blocks of N samples from block number `start`; t0 is the time of sample 0."""
    out = []
    for k in range(start, start + count):
        i = k * N
        t = t0 + i / fs + (jitter[k] if jitter is not None else 0.0)
        out.append(Block("2", session, i, t, FS, ramp(i, N) if valid else np.zeros(N, np.float32), valid, 2, arrival=t + 1))
    return out


def fill(bs, **kw):
    a = AU.UnitAudio(**kw)
    for b in bs:
        a.add(b.t_first, b)
    return a


def test_pieces_tile_without_missing_or_repeating_samples():
    rng = np.random.default_rng(1)
    # times that wander by a fraction of a millisecond, from a drifter whose sample rate is 80 ppm off
    bs = blocks(600, fs=FS * (1 + 80e-6), jitter=rng.normal(0, 2e-4, 600))
    a = fill(bs)
    at, got = T0 + 0.5, []
    while at < a.latest - 1:
        p = a.range(at, at + rng.uniform(0.05, 3.0))
        assert p.start == at and p.valid == p.pcm.size
        got.append(p.pcm)
        at = p.end
    x = np.concatenate(got).astype(int)
    assert x.size > 15 * FS
    assert np.all(np.diff(x)[x[:-1] < 30000] == 1)
    assert abs(x[0] - 1 - 0.5 * FS) < 20


def test_pieces_tile_while_audio_is_still_arriving():
    a, at, got = AU.UnitAudio(), T0, []
    for k, b in enumerate(blocks(400)):
        a.add(b.t_first, b)
        if k % 7 == 3:
            p = a.range(at, at + 10)
            assert p.end == a.latest
            got.append(p.pcm)
            at = p.end
    x = np.concatenate(got).astype(int)
    assert x[0] == 1 and np.all(np.diff(x)[x[:-1] < 30000] == 1)


def test_dropouts_are_silence_of_the_right_length():
    a = fill(blocks(50) + blocks(25, start=50, valid=False) + blocks(50, start=75))
    p = a.range(T0, T0 + 100)
    assert p.end == a.latest and abs(p.pcm.size - 125 * N) <= 2
    assert p.valid == 100 * N
    assert np.all(p.pcm[50 * N + 2:75 * N - 2] == 0) and np.all(p.pcm[:50 * N] > 0) and np.all(p.pcm[75 * N + 2:] > 0)
    assert abs(int(p.pcm[75 * N + 100]) - (75 * N + 101)) <= 2  # what follows is at its own time


def test_latest_clips_and_a_dropout_moves_it_on():
    a = fill(blocks(50))
    assert abs(a.latest - (T0 + 50 * N / FS)) < 1e-6
    p = a.range(a.latest + 1, a.latest + 2)
    assert p.pcm.size == 0 and p.end == p.start and p.latest == a.latest
    before = a.latest
    b = blocks(10, start=50, valid=False)[-1]
    a.add(b.t_first, b)
    assert a.latest > before + 0.3 and a.range(before, before + 10).valid == 0


def test_ring_forgets_the_oldest_and_wraps():
    a = fill(blocks(500), history_s=5.0)  # 20 s of audio
    p = a.range(T0, T0 + 5)
    assert p.valid == 0 and abs(p.pcm.size - 5 * FS) <= 1
    p = a.range(a.latest - 4, a.latest)
    x = p.pcm.astype(int)
    assert p.valid == x.size and abs(x.size - 4 * FS) <= 1 and np.all(np.diff(x)[x[:-1] < 30000] == 1)
    assert len(a.entries) < 15


def test_restart_and_a_clock_that_steps_back():
    a = fill(blocks(50) + blocks(50, session=2, t0=T0 + 10))
    p = a.range(T0 + 10, T0 + 11)
    assert p.pcm[0] == 1 and p.valid == p.pcm.size
    # the clock is set 1 s back part way: what overlaps is played once
    a = fill(blocks(100) + blocks(100, start=100, t0=T0 - 1))
    p = a.range(T0, T0 + 100)
    assert abs(p.pcm.size - (200 * N - FS)) <= 2


def test_same_time_axis_as_the_spectrogram():
    # no drifter clock: both are timed by arrival
    sp, a = SP.UnitSpectrogram(), AU.UnitAudio()
    times = []
    for b in blocks(100):
        b.timing, b.t_first = 0, 0.0
        cols = sp.feed(b)
        a.add(sp.block_time, b)
        if cols is not None:
            times.extend(cols[0])
    assert sp.clock == "arrival"
    assert abs(times[0] - SP.NFFT / 2 / FS - a.entries[0].t0) < 1e-6 and 0 <= a.latest - times[-1] < 0.2


def test_pack_round_trip():
    p = fill(blocks(20)).range(T0, T0 + 0.5)
    q = AU.unpack(AU.pack(p))
    assert (q.start, q.end, q.latest, q.fs, q.valid) == (p.start, p.end, p.latest, 8820, p.valid)
    assert np.array_equal(q.pcm, p.pcm)
