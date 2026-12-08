"""drifter/recorder.py run against a fake alsaaudio, checking its files and the live-streaming tap."""

import importlib.util
import json
import socket
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from tdoa.analysis.io import parse_tim, read_wav, scan
from tdoa.common import protocol as P

REPO = Path(__file__).resolve().parents[2]
FS, PERIOD, T0 = 44100, 1024, 1793735000.5


@pytest.fixture
def recorder(monkeypatch):
    fake = types.ModuleType("alsaaudio")

    class PCM:
        def htimestamp(self):  # only checked for existence at import
            pass

    fake.PCM = PCM
    for k in ("PCM_CAPTURE", "PCM_NORMAL", "PCM_FORMAT_S16_LE", "PCM_TSTAMP_ENABLE", "PCM_TSTAMP_TYPE_GETTIMEOFDAY"):
        setattr(fake, k, 0)
    monkeypatch.setitem(sys.modules, "alsaaudio", fake)
    spec = importlib.util.spec_from_file_location("drifter_recorder", REPO / "drifter" / "recorder.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakePCM:
    """Replays chunks (frame counter on channel 1, its negative on channel 2); 'xrun' gives an overrun."""

    def __init__(self, rec, script):
        self.rec, self.script, self.frame, self.ts = rec, list(script), 0, (0, 0, 0)

    def read(self):
        if not self.script:
            self.rec.shutdown()
            return 0, b""
        item = self.script.pop(0)
        if item == "xrun":
            self.frame += 5000  # frames lost
            return -32, b""
        k = self.frame + np.arange(PERIOD)
        self.frame += PERIOD
        t = T0 + self.frame / FS
        self.ts = (int(t), int(round((t % 1) * 1e9)), 0)
        x = (k % 30000).astype(np.int16)
        return PERIOD, np.stack([x, -x], axis=1).astype("<i2").tobytes()

    def htimestamp(self):
        return self.ts

    def close(self):
        pass


def run_recorder(mod, tmp_path, script, tap, state_file="", reserve_gb=0.0, setup=None):
    a = types.SimpleNamespace(unit="7", dir=str(tmp_path), device="fake", rate=FS, channels=2, capture_channels=2,
                              duration=0.1, period=PERIOD, periods=16, start_number=1, gps=False, gain="48",
                              pps_gain="0", gps_device="", time_limit="600", tap=tap, store="external",
                              reserve_gb=reserve_gb, state_file=state_file)
    Path(a.dir).mkdir(parents=True, exist_ok=True)  # main() does this
    rec = mod.Recorder(a)
    rec.open_pcm = lambda: FakePCM(rec, script)
    if setup:
        setup(rec)
    try:
        rec.run()
    finally:
        for th in rec.log_threads:
            th.join(15)
    return rec


def test_tap_header_matches_protocol(recorder):
    assert recorder.TAP_HEADER.format == P.TAP_HEADER.format
    assert (recorder.TAP_MAGIC, recorder.TAP_VERSION) == (P.TAP_MAGIC, P.VERSION)


def test_recorder_tap_mirrors_what_is_written(recorder, tmp_path):
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sink.setblocking(False)
    rec = run_recorder(recorder, tmp_path, [None] * 6 + ["xrun"] + [None] * 4, f"127.0.0.1:{sink.getsockname()[1]}")
    taps = []
    while True:
        try:
            taps.append(P.parse_tap(sink.recv(65536)))
        except BlockingIOError:
            break
    assert len(taps) == 10 and rec.tap_drops == 0
    assert [c.stream_frame for c in taps] == [i * PERIOD for i in range(10)]
    assert [c.xruns for c in taps] == [0] * 6 + [1] * 4
    assert all(c.unit == "7" and c.channels == 2 and c.frames_per_file == 4410 and c.ts_frame > 0 for c in taps)

    # files: 4410 frames, then 1734 until the overrun closed it, then 4096 after it
    recs = scan(tmp_path)
    assert [r.number for r in recs] == [1, 2, 3]
    lengths = [read_wav(r.wav)[0].size for r in recs]
    assert lengths == [4410, 6 * PERIOD - 4410, 4 * PERIOD]
    assert all(parse_tim(r.tim_path).frame.size > 0 for r in recs)

    # each tap chunk's data and (file, frame) position match the wav contents
    by_number = {r.number: r for r in recs}
    for c in taps:
        x = np.frombuffer(c.data, "<i2").reshape(-1, 2)
        r = by_number[c.file_number]
        n = min(x.shape[0], read_wav(r.wav)[0].size - c.frame_in_file)
        w, _ = read_wav(r.wav, channel=0, start=c.frame_in_file, stop=c.frame_in_file + n)
        assert np.allclose(w, x[:n, 0] / 32768.0)
        assert np.array_equal(x[:, 1], -x[:, 0])
    assert "STREAM_TAP=127.0.0.1" in recs[0].log_path.read_text()


def test_recorder_without_listener_or_tap_still_records(recorder, tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again: nobody listens
    run_recorder(recorder, tmp_path / "a", [None] * 5, f"127.0.0.1:{port}")
    run_recorder(recorder, tmp_path / "b", [None] * 5, "")
    for d in ("a", "b"):
        assert sum(read_wav(r.wav)[0].size for r in scan(tmp_path / d)) == 5 * PERIOD


def _taps(sink):
    out = []
    while True:
        try:
            out.append(P.parse_tap(sink.recv(65536)))
        except BlockingIOError:
            return out


def _sink():
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sink.setblocking(False)
    return sink, f"127.0.0.1:{sink.getsockname()[1]}"


def test_recorder_state_file(recorder, tmp_path):
    state = tmp_path / "state.json"
    rec = run_recorder(recorder, tmp_path / "d", [None] * 5, "", state_file=str(state))
    st = json.loads(state.read_text())
    assert st["store"] == "external" and st["dir"] == str(tmp_path / "d") and st["err"] is None
    assert st["bytes"] == 5 * PERIOD * 4 and st["free_gb"] > 0 and st["paused"] is None
    assert st["writing"] is False  # it stopped (the fake PCM ran out)
    assert rec.bytes == st["bytes"]


def test_recorder_stops_writing_when_full_and_keeps_streaming(recorder, tmp_path, monkeypatch):
    free = {"gb": 0.1}
    usage = types.SimpleNamespace
    monkeypatch.setattr(recorder.shutil, "disk_usage", lambda p: usage(total=0, used=0, free=free["gb"] * 1e9))

    class Clock:  # every chunk counts as a second, so the space is checked after each one
        t = 0.0

        def __call__(self):
            Clock.t += 1.0
            return Clock.t

    monkeypatch.setattr(recorder.time, "monotonic", Clock())
    sink, tap = _sink()
    script = [None] * 3 + ["room"] + [None] * 3

    class RoomPCM(FakePCM):
        def read(self):
            if self.script and self.script[0] == "room":
                self.script.pop(0)
                free["gb"] = 5.0
            return super().read()

    def setup(rec):
        rec.open_pcm = lambda: RoomPCM(rec, script)

    state = tmp_path / "state.json"
    run_recorder(recorder, tmp_path / "d", [], tap, state_file=str(state), reserve_gb=1.0, setup=setup)
    taps = _taps(sink)
    # the stream never stops and its frame count runs on while nothing is written
    assert [c.stream_frame for c in taps] == [i * PERIOD for i in range(6)]
    # full from the start: nothing saved until there was room again, then the rest
    recs = scan(tmp_path / "d")
    # (chunk 4 arrives while still paused; the space check after it resumes writing)
    assert sum(read_wav(r.wav)[0].size for r in recs) == 2 * PERIOD  # chunks 5 and 6
    assert json.loads(state.read_text())["paused"] is None


def test_recorder_write_error_stops_it(recorder, tmp_path):
    state = tmp_path / "state.json"

    def setup(rec):
        real = rec.write

        def write(data):
            if rec.written >= 2 * PERIOD:
                raise OSError(5, "Input/output error")
            real(data)
        rec.write = write

    with pytest.raises(recorder.StorageError):
        run_recorder(recorder, tmp_path / "d", [None] * 5, "", state_file=str(state), setup=setup)
    st = json.loads(state.read_text())
    assert st["paused"] == "error" and "Input/output error" in st["err"] and st["writing"] is False


def test_recorder_write_error_with_its_log_on_the_dead_drive(recorder, tmp_path, monkeypatch):
    """deploy.sh points the recorder's stdout at log.txt on the drive: losing the drive breaks logging
    too, which must not hide the storage failure (exit 2) behind another error."""

    class DeadLog:
        def write(self, s):
            raise OSError(5, "Input/output error")

        def flush(self):
            raise OSError(5, "Input/output error")

    def setup(rec):
        real = rec.write

        def write(data):
            if rec.written >= 2 * PERIOD:
                monkeypatch.setattr(sys, "stdout", DeadLog())
                raise OSError(5, "Input/output error")
            real(data)
        rec.write = write

    state = tmp_path / "state.json"
    with pytest.raises(recorder.StorageError):
        run_recorder(recorder, tmp_path / "d", [None] * 5, "", state_file=str(state), setup=setup)
    assert json.loads(state.read_text())["paused"] == "error"
