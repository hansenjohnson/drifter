import ast
import json
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from tdoa import timing
from tdoa.stream import protocol as P
from tdoa.stream.clock import ALSA_TS_LATENCY_S, CaptureClock
from tdoa.stream.dsp import Decimator
from tdoa.stream.rx import Receiver, UnitStream
from tdoa.stream.tx import Streamer, synthetic_source

FS = 44100
T0 = 1793735000.25


def chunks(signal, seconds, t0=T0, **kw):
    n = int(seconds * FS / 1024)
    return list(synthetic_source("7", threading.Event(), t0=t0, realtime=False, n_chunks=n, signal=signal, **kw))


def tone(f, amp=0.5):
    return lambda t: (amp * np.sin(2 * np.pi * f * (t % 1000.0)), np.zeros_like(t))


# --- protocol --------------------------------------------------------------------

def test_protocol_round_trips():
    c = P.TapChunk("north", 2, FS, 300 * FS, 12, 345, 6789, 7000, T0 + 0.123456789, 3, 1, 2, b"\x01\x00" * 8)
    d = P.parse_tap(P.pack_tap(c))
    assert d == P.TapChunk(**{**c.__dict__, "ts": d.ts}) and abs(d.ts - c.ts) < 1e-6 and d.n_frames == 4
    a = P.AudioPacket("3", 41, 7, 1000, T0, 8820.0389, P.TIMING_GPS, 5, 12345, b"\x02\x00" * 176)
    raw = P.pack_audio(a)
    assert len(raw) <= P.MAX_DATAGRAM and P.parse(raw) == a and P.parse(raw).n == 176
    s = P.parse(P.pack_status("3", 9, {"gps": {"lat": 43.67}, "chrony": {"locked": True}}))
    assert isinstance(s, P.StatusPacket) and s.unit == "3" and s.status["chrony"]["locked"]


def test_protocol_rejects_bad_input():
    assert P.parse(b"junk") is None and P.parse_tap(b"DRTP") is None
    raw = bytearray(P.pack_audio(P.AudioPacket("3", 1, 1, 0, T0, 8820.0, 2, 1, 0, b"\0\0" * 10)))
    raw[4] = P.VERSION + 1
    assert P.parse(bytes(raw)) is None
    assert P.parse(P.pack_audio(P.AudioPacket("3", 1, 1, 0, T0, 8820.0, 2, 1, 0, b"\0\0" * 10))[:-2]) is None
    with pytest.raises(ValueError):
        P.pack_audio(P.AudioPacket("3", 1, 1, 0, T0, 8820.0, 2, 1, 0, b"\0\0" * 800))
    with pytest.raises(ValueError):
        P.pack_status("toolongunit", 1, {})


# --- dsp / clock ------------------------------------------------------------------

def test_decimator_passband_stopband_and_chunking():
    t = np.arange(4 * FS) / FS
    for f, lo, hi in ((1000.0, -0.1, 0.1), (3500.0, -0.5, 0.2), (5500.0, -200, -60), (12000.0, -200, -60)):
        y = Decimator(5).push(np.sin(2 * np.pi * f * t))[2000:]
        gain_db = 20 * np.log10(np.std(y) * np.sqrt(2))
        assert lo < gain_db < hi, (f, gain_db)
    x = np.random.default_rng(1).standard_normal(20000)
    whole = Decimator(5).push(x)
    d, parts, i = Decimator(5), [], 0
    for n in (1, 7, 1024, 333, 5000, 13635):
        parts.append(d.push(x[i:i + n]))
        i += n
    assert np.allclose(np.concatenate(parts), whole)


def test_capture_clock_follows_least_delayed_timestamps():
    rng = np.random.default_rng(2)
    rate, t0 = FS * (1 + 5e-6), T0
    c = CaptureClock(FS)
    for k in range(1, 3000):
        frame = k * 1024
        c.add(frame, t0 + frame / rate + ALSA_TS_LATENCY_S + rng.exponential(30e-6))
    assert abs(c.time(3000 * 1024) - (t0 + 3000 * 1024 / rate)) < 5e-6
    assert abs(c.rate / rate - 1) < 0.05e-6


def test_latency_constant_is_shared_with_offline_timing():
    assert timing.ALSA_TS_LATENCY_S == ALSA_TS_LATENCY_S


# --- tx ---------------------------------------------------------------------------

def test_streamer_timestamps_and_samples_are_exact():
    f = 1000.0
    s = Streamer(out_rate=8820)
    pkts = [p for c in chunks(tone(f), 30) for p in s.push(c)]
    assert len(pkts) > 1400 and all(p.timing == P.TIMING_GPS for p in pkts[50:])
    assert [p.seq for p in pkts] == list(range(len(pkts)))
    assert all(b.sample_index == a.sample_index + a.n for a, b in zip(pkts, pkts[1:]))
    for p in pkts[100:]:  # after the clock has seen enough timestamps
        x = np.frombuffer(p.payload, "<i2") / 32768.0
        t = p.t_first + np.arange(x.size) / p.fs
        # the tone at the stamped times: an error of 1 us would be 0.3% of the amplitude here
        assert np.abs(x - 0.5 * np.sin(2 * np.pi * f * (t % 1000.0))).max() < 2e-3
        assert P.AUDIO_HEADER.size + len(p.payload) <= P.MAX_DATAGRAM
    assert abs(pkts[-1].fs - 8820.0) < 1e-3


def test_streamer_maps_packets_to_recorded_files():
    s = Streamer()
    pkts = [p for c in chunks(tone(300), 3, frames_per_file=FS) for p in s.push(c)]
    for p in pkts[10:]:
        frame = p.sample_index * 5 - s.dec.delay  # capture frame of the first sample
        assert (p.file_number, p.frame_in_file) == (1 + frame // FS, frame % FS)


def test_streamer_starts_new_session_on_overrun_or_restart():
    cs = chunks(tone(300), 2)
    s = Streamer()
    first = [p for c in cs[:40] for p in s.push(c)]
    for c in cs[40:60]:
        c.xruns = 1  # an overrun before chunk 40; the recorder keeps counting it
    after_xrun = [p for c in cs[40:60] for p in s.push(c)]
    for i, c in enumerate(cs[60:]):
        c.stream_frame = i * 1024  # recorder restarted: frames count from 0 again
    after_restart = [p for c in cs[60:] for p in s.push(c)]
    starts = {}  # first packet of each session
    for p in first + after_xrun + after_restart:
        starts.setdefault(p.session, p)
    assert len(starts) == 3 and all(p.sample_index == 0 for p in starts.values())
    # the old session's buffered audio is flushed when the new one starts, so nothing is lost
    old = [p for p in first + after_xrun if p.session == first[0].session]
    assert sum(p.n for p in old) >= 40 * 1024 // 5 - 2 * first[0].n


# --- rx ---------------------------------------------------------------------------

def packets(seconds=3.0):
    s = Streamer()
    return [p for c in chunks(tone(500), seconds) for p in s.push(c)]


def test_unit_stream_in_order_is_contiguous():
    u = UnitStream("7")
    blocks = [b for p in packets() for b in u.handle(p, 0.0)]
    assert all(b.valid for b in blocks)
    assert all(b.sample_index == a.sample_index + a.samples.size for a, b in zip(blocks, blocks[1:]))
    assert u.stats.lost == u.stats.late == u.stats.duplicate == 0


def test_unit_stream_fills_gaps_and_tolerates_reordering():
    ps = packets()
    lost = {10, 11, 40}
    order = [p for i, p in enumerate(ps) if i not in lost]
    order[20], order[21] = order[21], order[20]  # reordered within the jitter buffer
    u = UnitStream("7", latency_s=0.5)
    blocks, now = [], 0.0
    for p in order:
        now += 0.02
        blocks += u.handle(p, now)
        if p.seq == order[25].seq:
            blocks += u.handle(p, now)  # a duplicate
    blocks += u.drain(now + 1)
    total = sum(b.samples.size for b in blocks)
    assert total == ps[-1].sample_index + ps[-1].n - ps[0].sample_index
    gaps = [b for b in blocks if not b.valid]
    assert [g.samples.size for g in gaps] == [2 * ps[0].n, ps[0].n]
    assert all(b.sample_index == a.sample_index + a.samples.size for a, b in zip(blocks, blocks[1:]))
    g = gaps[0]  # gap blocks carry the right time too
    assert abs(g.t_first - ps[10].t_first) < 1e-9
    assert u.stats.lost == 3 and u.stats.duplicate == 1 and u.stats.late == 0


def test_unit_stream_counts_late_packets_and_session_changes():
    ps = packets()
    u = UnitStream("7", latency_s=0.1)
    u.handle(ps[0], 0.0)
    u.handle(ps[2], 0.0)
    u.release(1.0)            # ps[1] declared lost: slot zero-filled
    u.handle(ps[1], 1.1)      # ...then it turns up
    assert u.stats.late == 1 and u.stats.lost == 0
    other = P.AudioPacket("7", 999, ps[0].session + 1, 0, ps[3].t_first, ps[3].fs, 2, 1, 0, ps[3].payload)
    out = u.handle(other, 1.2)
    assert out[-1].session == other.session and u.stats.sessions == 2


def test_receiver_over_udp():
    got, statuses = [], []
    rx = Receiver(port=0, bind="127.0.0.1", latency_s=0.2, on_block=got.append,
                  on_status=lambda u, s, t: statuses.append((u, s))).start()
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ps = packets(1.0)
    for p in ps:
        tx.sendto(P.pack_audio(p), ("127.0.0.1", rx.port))
    tx.sendto(P.pack_status("7", 0, {"pi": {"volts": 1.35}}), ("127.0.0.1", rx.port))
    deadline = time.time() + 5
    while sum(b.samples.size for b in got) < sum(p.n for p in ps) and time.time() < deadline:
        time.sleep(0.05)
    rx.stop()
    assert sum(b.samples.size for b in got if b.valid) == sum(p.n for p in ps)
    assert statuses == [("7", {"pi": {"volts": 1.35}})] and rx.status["7"][0]["pi"]["volts"] == 1.35


def test_rx_command_line_writes_files(tmp_path):
    from tdoa.stream import rx
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    ps = packets(1.0)

    def send():
        time.sleep(0.3)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.sendto(P.pack_status("7", 0, {"gps": {"mode": 3, "sats": [9, 12]}}), ("127.0.0.1", port))
        for p in ps:
            tx.sendto(P.pack_audio(p), ("127.0.0.1", port))

    threading.Thread(target=send, daemon=True).start()
    assert rx.main(["--port", str(port), "--bind", "127.0.0.1", "--out", str(tmp_path), "--duration", "1.5",
                    "--latency", "0.2"]) == 0
    wavs = list((tmp_path / "unit7").glob("stream-*.wav"))
    assert len(wavs) == 1
    from tdoa.io import wav_info
    assert wav_info(wavs[0]).n_frames == sum(p.n for p in ps)
    assert (tmp_path / "stats.csv").read_text().count("\n") >= 2
    assert json.loads((tmp_path / "status.jsonl").read_text().splitlines()[0])["gps"]["sats"] == [9, 12]


# --- the Pi side must run without the rest of the package or scipy -----------------

def test_stream_package_imports_only_stdlib_and_numpy():
    pkg = Path(__file__).resolve().parents[1] / "src" / "tdoa" / "stream"
    allowed = set(sys.stdlib_module_names) | {"numpy"}
    for f in pkg.glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level <= 1, f"{f.name} imports outside tdoa.stream"
                names = [] if node.level else [node.module.split(".")[0]]
            else:
                continue
            assert set(names) <= allowed, f"{f.name} imports {names}"


def test_player_never_blocks_and_stops_when_the_player_exits():
    import time
    from tdoa.stream.rx import Player

    p = Player("sleep 3", 8820)  # never reads: the pipe fills at once
    t = time.perf_counter()
    assert p.write(np.zeros(10 * 8820, np.float32))  # 10 s of audio after a dropout
    assert p.write(np.zeros(353, np.float32))
    assert time.perf_counter() - t < 0.5 and p.dropped > 8 * 8820
    p.close()
    q = Player("true", 8820)
    q.proc.wait()
    assert not q.write(np.zeros(353, np.float32))
    q.close()


def test_destinations_can_have_their_own_rate():
    from tdoa.stream.tx import Streamer, parse_dests, synthetic_source
    s16, adpcm = P.CODEC_S16, P.CODEC_ADPCM
    assert parse_dests(None, 8820) == {(8820, s16, 40.0): [("127.0.0.1", 5600)]}
    assert parse_dests(["127.0.0.1:5600", "127.0.0.1:5610@4410", "10.0.0.2:5600"], 8820) == \
        {(8820, s16, 40.0): [("127.0.0.1", 5600), ("10.0.0.2", 5600)], (4410, s16, 40.0): [("127.0.0.1", 5610)]}
    assert parse_dests(["127.0.0.1:5610@4410,adpcm,80ms"], 8820) == {(4410, adpcm, 80.0): [("127.0.0.1", 5610)]}
    assert parse_dests(["h:1@ADPCM"], 8820, 20.0) == {(8820, adpcm, 20.0): [("h", 1)]}
    with pytest.raises(ValueError):
        parse_dests(["h:1@4410,mp3"], 8820)
    # one tap, two streams: the same seconds of audio at each rate, each with its own packet numbers
    fast, slow = Streamer("7", 8820, 40.0), Streamer("7", 4410, 40.0)
    out = {8820: [], 4410: []}
    for c in synthetic_source("7", threading.Event(), t0=1e9, realtime=False, n_chunks=int(2 * 44100 / 1024)):
        out[8820] += fast.push(c)
        out[4410] += slow.push(c)
    assert len(out[8820]) == len(out[4410]) > 40
    assert {p.n for p in out[8820]} == {353} and {p.n for p in out[4410]} == {176}
    assert [p.seq for p in out[4410]] == list(range(len(out[4410])))
    # same time base (they start a filter delay apart: each decimator's own, already in t_first)
    assert abs(out[4410][0].t_first - out[8820][0].t_first) < 0.01


def test_status_reads_the_rfd_bridge_file(tmp_path):
    import os
    from tdoa.stream.status import rfd_link
    f = tmp_path / "rfd.json"
    assert rfd_link(str(f)) is None
    f.write_text('{"rssi": -70.0, "drops": 2}')
    assert rfd_link(str(f)) == {"rssi": -70.0, "drops": 2}
    os.utime(f, (time.time() - 60, time.time() - 60))
    assert rfd_link(str(f)) is None  # bridge stopped: stale


def test_adpcm_round_trip_is_close_and_sample_aligned():
    from tdoa.stream import adpcm
    rng = np.random.default_rng(1)
    t = np.arange(352) / 4410
    for x, min_snr in ((0.3 * np.sin(2 * np.pi * (100 * t + 200 * t ** 2)), 30),        # an upcall-like sweep
                       (0.01 * rng.standard_normal(352), 10),                            # quiet white noise
                       (np.where(t < 0.04, 0.0, 0.8 * np.sin(2 * np.pi * 600 * t)), 10),  # silence, then a tone
                       (np.zeros(352), None)):
        pcm = np.round(x * 32767).astype(np.int16)
        d = adpcm.encode(pcm)
        assert len(d) == adpcm.payload_size(352) == 3 + 176
        y = adpcm.decode(d)
        assert y.size == 352 and y[0] == pcm[0]
        err = (y.astype(float) - pcm) / 32768
        if np.any(pcm):
            snr = 10 * np.log10(np.mean((pcm / 32768.0) ** 2) / np.mean(err ** 2))
            assert snr > min_snr, snr
        else:
            assert not np.any(y)
        # no delay: the error is smallest with no shift
        if np.std(pcm) > 1000:
            c = [np.dot(np.roll(y, k).astype(float), pcm) for k in range(-3, 4)]
            assert int(np.argmax(c)) == 3
    with pytest.raises(ValueError):
        adpcm.encode(np.zeros(3, np.int16))
    # clips at full scale instead of wrapping around
    y = adpcm.decode(adpcm.encode(np.r_[np.zeros(10), np.full(30, 32767)].astype(np.int16)))
    assert y.min() >= -10 and y[-1] > 30000


def test_adpcm_packets_round_trip_through_the_protocol_and_receiver():
    st = Streamer("7", 4410, 80.0, codec=P.CODEC_ADPCM)
    ref = Streamer("7", 4410, 80.0)
    pk, pr = [], []
    for c in synthetic_source("7", threading.Event(), t0=1e9, realtime=False, n_chunks=int(3 * 44100 / 1024)):
        pk += st.push(c)
        pr += ref.push(c)
    # 80 ms is 352.8 samples: rounded to 353, then up to an even 354 for ADPCM
    assert {p.n for p in pk} == {354} and {p.codec for p in pk} == {P.CODEC_ADPCM} and {p.n for p in pr} == {353}
    assert pk[0].t_first == pr[0].t_first
    parsed = []
    for a in pk:
        d = P.pack_audio(a)
        assert len(d) == P.AUDIO_HEADER.size + 3 + 177 <= 240  # one fragment at the 900 MHz bridge
        q = P.parse(d)
        assert (q.n, q.t_first, q.sample_index, q.codec) == (a.n, a.t_first, a.sample_index, P.CODEC_ADPCM)
        parsed.append(q)
    for q in parsed[1:]:  # timestamps follow the sample index exactly, as for PCM
        assert abs(q.t_first - (pk[0].t_first + q.sample_index / q.fs)) < 1e-6
    x = np.concatenate([q.samples() for q in parsed])
    y = np.concatenate([b.samples() for b in pr])
    m = min(x.size, y.size)  # the same samples, cut into packets differently
    x, y = x[:m], y[:m]
    assert m > 4410 * 2
    assert 10 * np.log10(np.mean(y ** 2) / np.mean((x - y) ** 2)) > 15
    u = UnitStream("7", latency_s=0.5)
    blocks = [blk for p in pk for blk in u.handle(P.parse(P.pack_audio(p)), 0.0)]
    assert sum(b.samples.size for b in blocks) == 354 * len(pk) and all(b.valid for b in blocks)
    # odd sample counts and unknown codecs are rejected
    bad = P.pack_audio(pk[0])
    assert P.parse(bad[:-1]) is None
    assert P.parse(bad[:6] + bytes([9]) + bad[7:]) is None


def test_adpcm5_beats_adpcm4_and_round_trips_through_the_protocol():
    from tdoa.stream import adpcm
    t = np.arange(706) / 4410
    for x in (0.3 * np.sin(2 * np.pi * (100 * t + 200 * t ** 2)), 0.3 * np.sin(2 * np.pi * 2000 * t)):
        pcm = np.round(x * 32767).astype(np.int16)
        snr = []
        for enc, dec in ((adpcm.encode, adpcm.decode), (adpcm.encode5, adpcm.decode5)):
            y = dec(enc(pcm))
            assert y.size == 706 and y[0] == pcm[0]
            snr.append(10 * np.log10(np.mean(pcm.astype(float) ** 2) / np.mean((y.astype(float) - pcm) ** 2)))
        assert snr[1] > snr[0] + 5, snr
    for n in (0, 1, 2, 9, 706):  # any sample count, odd too
        pcm = np.round(0.2 * np.sin(np.arange(n)) * 32767).astype(np.int16)
        d = adpcm.encode5(pcm)
        assert len(d) == adpcm.payload_size5(n) and adpcm.decode5(d).size == n
    assert adpcm.decode5(adpcm.encode5(np.zeros(9, np.int16))[:-1]).size == 0  # truncated
    # 160 ms packets: 706 samples, 504 bytes, three fragments at the 900 MHz bridge
    st = Streamer("7", 4410, 160.0, codec=P.CODEC_ADPCM5)
    pk = []
    for c in synthetic_source("7", threading.Event(), t0=1e9, realtime=False, n_chunks=int(2 * 44100 / 1024)):
        pk += st.push(c)
    assert len(pk) > 8 and {p.n for p in pk} == {706}
    for p in pk:
        d = P.pack_audio(p)
        assert len(d) == P.AUDIO_HEADER.size + 446
        q = P.parse(d)
        assert (q.n, q.codec, q.sample_index) == (706, P.CODEC_ADPCM5, p.sample_index)
        assert np.array_equal(q.samples(), p.samples())
    bad = P.pack_audio(pk[0])
    assert P.parse(bad[:-1]) is None
    from tdoa.stream.tx import parse_dests
    assert parse_dests(["h:1@4410,adpcm5,160ms"], 8820) == {(4410, P.CODEC_ADPCM5, 160.0): [("h", 1)]}
