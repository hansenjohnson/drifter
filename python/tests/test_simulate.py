"""The simulated audio feed for the real-time listening page (tdoa.base.simulate and the hub)."""

import json
import time

import numpy as np
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from tdoa.base import app as A  # noqa: E402
from tdoa.base import audio as AU  # noqa: E402
from tdoa.base import simulate as SM  # noqa: E402
from tdoa.base import spectro as SP  # noqa: E402
from tdoa.base.hub import Hub  # noqa: E402

from test_base import audio_packets, send, wait_for  # noqa: E402

T0 = 1_800_000_000.0


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(SM, "PREFILL_S", 30.0)
    monkeypatch.setattr(SM.Simulator.__init__, "__defaults__", (SP.HISTORY_S, 30.0, 1, None))
    h = Hub(["2", "3"], str(tmp_path / "stream"), None, port=0, bind="127.0.0.1", latency_s=0.2).start()
    yield h
    h.stop()


def test_calls_reach_every_unit_at_their_own_time_and_level():
    sim = SM.Simulator(["1", "2"], T0, prefill_s=60.0, seed=3)
    calls = []
    keep = sim._call
    sim._call = lambda t: calls.append(keep(t)) or calls[-1]
    sim.advance(T0)
    assert 4 <= len(calls) <= 16 and {"upcall"} < {c.kind for c in calls}
    for u in ("1", "2"):
        a = sim.audio[u]
        assert 0 <= T0 - SM.DELAY_S - a.latest < 0.5
        for c in calls[:-1]:
            delay, amp = c.heard[u]
            x = a.range(c.t + delay, c.t + delay + c.duration).pcm / 32768
            assert 0.7 * amp < np.abs(x).max() < amp + 0.02
            quiet = a.range(c.t - 1.0, c.t).pcm / 32768  # calls are further apart than they are long
            assert np.abs(quiet).max() < 0.02
        assert len(sim.spectro[u].range(0, 1e10)[0]) > 55 * SP.NOMINAL_FS / SP.HOP


def test_the_feed_carries_on_and_follows_a_clock_that_is_set():
    sim = SM.Simulator(["1"], T0, prefill_s=5.0, seed=3)
    sim.advance(T0)
    assert sim.advance(T0 + 0.1) == []
    assert len(sim.advance(T0 + 1.0)) == 2
    p = sim.audio["1"].range(T0 - 3, T0 + 10)
    assert p.valid == p.pcm.size
    for later in (T0 + 86400, T0 - 3600):
        assert len(sim.advance(later)) <= 1 and len(sim.advance(later + 2)) >= 4
        assert 0 <= later + 2 - SM.DELAY_S - sim.audio["1"].latest < 0.5


def test_switching_it_on_and_off_leaves_the_real_data_alone(hub, tmp_path):
    with TestClient(A.create_app(hub, background=False)) as client:
        assert client.get("/api/simulation").json() == {"on": False, "units": []}
        assert client.post("/api/simulation", json={"on": "yes"}).status_code == 400
        with client.websocket_connect("/ws/spectrogram") as ws:
            assert [u["sim"] for u in (ws.receive_json(), ws.receive_json())[1]["units"]] == [False, False]
            assert client.post("/api/simulation", json={"on": True}).json() == {"on": True, "units": ["2", "3"]}
            changed, seen = [], set()
            while len(seen) < 2:
                m = ws.receive()
                if m.get("bytes"):
                    unit = SP.unpack(m["bytes"])[0]
                    assert unit in changed  # told before its first column
                    seen.add(unit)
                elif (j := json.loads(m["text"]))["type"] == "source":
                    assert j["sim"] is True and j["audio_end"]
                    changed.append(j["unit"])
        now = time.time()
        assert AU.unpack(client.get("/api/audio/2", params={"start": now - 20, "end": now}).content).valid > 8820 * 15
        s = hub.summary("2")
        assert s["simulated"] and s["state"] == "down" and s["audio"] is None  # no drifter: the rest still says so
        assert client.post("/api/simulation", json={"on": False}).json() == {"on": False, "units": []}
        assert AU.unpack(client.get("/api/audio/2", params={"start": now - 20, "end": now}).content).latest == 0
        assert not hub.spectro and not hub.recorders and not hub.rx.stats()
    assert not list((tmp_path / "stream").glob("unit*"))


def test_a_real_drifter_takes_its_channel_back(hub):
    assert hub.simulate(True) == ["2", "3"]
    send(hub.port, audio_packets(1.0, unit="2"), unit="2")
    assert wait_for(lambda: not hub.simulated("2"))
    assert hub.simulated("3")
    assert wait_for(lambda: hub.audio_latest("2") == hub.audio["2"].latest) and "2" in hub.recorders
    hub.simulate(False)
    assert hub.simulate(True) == ["3"]  # 2 is being received


def test_a_fault_in_it_only_stops_the_simulation(hub, monkeypatch):
    hub.simulate(True)
    monkeypatch.setattr(hub.sim, "advance", lambda now: 1 / 0)
    assert wait_for(lambda: hub.sim is None)
    send(hub.port, audio_packets(0.5))
    assert wait_for(lambda: "7" in hub.last_audio)
