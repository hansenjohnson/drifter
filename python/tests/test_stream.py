import ast
import json
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from tdoa.analysis import timing
from tdoa.common import protocol as P
from tdoa.common.clock import ALSA_TS_LATENCY_S, CaptureClock
from tdoa.common.dsp import Decimator
from tdoa.receive.rx import Receiver, UnitStream
from tdoa.drifter.tx import Streamer, synthetic_source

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
    from tdoa.receive import rx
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
    from tdoa.analysis.io import wav_info
    assert wav_info(wavs[0]).n_frames == sum(p.n for p in ps)
    assert (tmp_path / "stats.csv").read_text().count("\n") >= 2
    assert json.loads((tmp_path / "status.jsonl").read_text().splitlines()[0])["gps"]["sats"] == [9, 12]


# --- the Pi side must run without the rest of the package or scipy -----------------

def test_pi_packages_import_only_stdlib_numpy_and_common():
    """tdoa.common and tdoa.drifter are all push.sh copies to the Pis (with tdoa/__init__.py)."""
    src = Path(__file__).resolve().parents[1] / "src" / "tdoa"
    allowed = set(sys.stdlib_module_names) | {"numpy"}
    for pkg in ("common", "drifter"):
        for f in (src / pkg).glob("*.py"):
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    within = node.level == 1 or (node.level == 2 and (node.module or "").split(".")[0] == "common")
                    assert node.level == 0 or within, f"{pkg}/{f.name} imports from outside tdoa.common"
                    names = [] if node.level else [node.module.split(".")[0]]
                else:
                    continue
                assert set(names) <= allowed, f"{pkg}/{f.name} imports {names}"


def test_player_never_blocks_and_stops_when_the_player_exits():
    import time
    from tdoa.receive.rx import Player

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
