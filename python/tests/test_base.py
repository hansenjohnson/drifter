"""The base station web app (tdoa.base): hub, drifter control and the HTTP/websocket API."""

import asyncio
import json
import socket
import threading
import time

import numpy as np
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from tdoa.base import app as A  # noqa: E402
from tdoa.base import control as C  # noqa: E402
from tdoa.base.hub import Hub, LinkTail  # noqa: E402
from tdoa.stream import protocol as P  # noqa: E402
from tdoa.stream.rx import UnitStats  # noqa: E402
from tdoa.stream.tx import Streamer, synthetic_source  # noqa: E402

# lines as wfb_rx prints them (see test_wfbstats.py)
ANT = "1199685493\tRX_ANT\t5825:1:20\t1\t73:-34:-33:-32:13:29:34\n"
PKT = "1199685493\tPKT\t74:32062:0:1:73:73:2:0:0:52:21320:72:3\n"

STATUS = {"gps": {"mode": 3, "sats": [9, 12], "lat": 42.36, "lon": -71.05},
          "pi": {"temp": 51.0, "throttled": "0x0"}, "radio": {"ch": 165, "power": "30"},
          "store": {"store": "external", "writing": True, "paused": None, "err": None, "age": 1.0, "wrote": 2.0,
                    "free_gb": 111.0, "drive": "ok"},
          "ver": "abc123", "up": 3600}


def audio_packets(seconds=1.0, unit="7"):
    s = Streamer()
    chunks = synthetic_source(unit, threading.Event(), t0=time.time() - 0.5, realtime=False,
                              n_chunks=int(seconds * 44100 / 1024),
                              signal=lambda t: (0.5 * np.sin(2 * np.pi * 500 * (t % 1000.0)), np.zeros_like(t)))
    return [p for c in chunks for p in s.push(c)]


def send(port, packets=(), status=None, unit="7"):
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if status is not None:
        tx.sendto(P.pack_status(unit, 0, status), ("127.0.0.1", port))
    for p in packets:
        tx.sendto(P.pack_audio(p), ("127.0.0.1", port))
    tx.close()


def wait_for(cond, timeout=5.0):
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        time.sleep(0.05)
    return cond()


@pytest.fixture
def hub(tmp_path):
    h = Hub(["2", "3"], str(tmp_path / "stream"), str(tmp_path / "wfb"), port=0, bind="127.0.0.1",
            latency_s=0.2).start()
    yield h
    h.stop()


# --- hub ----------------------------------------------------------------------------

def test_hub_records_and_summarises(hub, tmp_path):
    ps = audio_packets(1.0)
    send(hub.port, ps, STATUS)
    assert wait_for(lambda: "7" in hub.last_audio and "7" in hub.rx.status)
    assert hub.units() == ["2", "3", "7"]  # expected ones first, even before they are heard

    s = hub.summary("7")
    assert s["state"] in ("ok", "warn") and s["expected"] is False and s["heard_age"] < 5
    assert s["gps"]["sats"] == [9, 12] and s["radio"]["ch"] == 165 and s["version"] == "abc123"
    assert s["storage"]["ok"] and "111" in s["storage"]["text"]

    down = hub.summary("2")
    assert down["state"] == "down" and down["problems"] == ["no radio link"] and down["audio"] is None

    hub.stop()  # flushes the recorders
    assert list((tmp_path / "stream" / "unit7").glob("stream-*.wav"))
    line = json.loads((tmp_path / "stream" / "status.jsonl").read_text().splitlines()[0])
    assert line["unit"] == "7" and line["gps"]["mode"] == 3


def test_hub_summary_flags_problems(hub):
    bad = {**STATUS, "gps": {"mode": 1}, "pi": {"temp": 80.0, "throttled": "0x50005"},
           "store": {**STATUS["store"], "store": "sd", "drive": "missing"}}
    send(hub.port, status=bad)
    assert wait_for(lambda: "7" in hub.rx.status)
    s = hub.summary("7")
    assert s["state"] == "warn"
    assert "no audio" in s["problems"] and "no GPS fix" in s["problems"]
    assert "power flags 0x50005" in s["problems"] and "80 °C" in s["problems"]
    assert not s["storage"]["ok"]


def test_compute_rates():
    prev = {"7": UnitStats(received=100, lost=0, bytes=10_000)}
    now = UnitStats(received=150, lost=2, late=1, bytes=17_000, test=10, latency=[0.4] * 50)
    r = Hub.compute_rates({"7": now}, prev, 2.0, 123.0)["7"]
    assert r.pkt_s == 25 and r.loss == pytest.approx(2 / 52) and r.late == 1
    assert r.kbps == pytest.approx(28.0) and r.latency_ms == pytest.approx(400) and r.test_s == 5


def test_hub_sends_audio_to_listeners(hub):
    async def listen():
        lst = hub.listen("7", asyncio.get_running_loop())
        try:
            send(hub.port, audio_packets(0.5))
            return await asyncio.wait_for(lst.q.get(), 5)
        finally:
            hub.unlisten("7", lst)

    pcm = np.frombuffer(asyncio.run(listen()), "<i2")
    assert pcm.size > 0 and np.abs(pcm).max() > 1000  # the 500 Hz tone at half scale
    assert hub.summary("7")["listeners"] == 0


def test_link_tail(tmp_path):
    t = LinkTail(str(tmp_path / "rx-port7.log"), 7)
    t.feed(ANT, 100.0)
    t.feed(PKT, 100.0)
    s = t.summary(101.0)
    assert (s["rssi"], s["snr"], s["frames"], s["fec_recovered"]) == (-33, 29, 74, 2)
    assert t.summary(130.0) is None  # stale: the link is gone

    # following the file as wfb-rx.sh writes it: starts at the end, then picks up new lines
    log = tmp_path / "rx-port7.log"
    log.write_text("old line\n")
    t = LinkTail(str(log), 7)
    t.start()
    try:
        time.sleep(0.7)
        with open(log, "a") as f:
            f.write(ANT + PKT)
        assert wait_for(lambda: t.summary(time.time()) is not None)
    finally:
        t.stop.set()


# --- drifter control ------------------------------------------------------------------

SETTINGS_TEXT = """WFB_CHANNEL=165          # 5825 MHz (5 GHz)
WFB_TXPOWER_INDEX=30
WFB_FEC_K=50
WFB_FEC_N=100
@@deploy
ADC_GAIN="48"                                   # gain
PPS_GAIN="0"
ADC_GAIN="60"
@@testcall
{"kind": "tone", "start": 1790000000, "period": 2, "level_db": -20, "f0": 600}
@@services
deploy=active
stream=active
wfb-tx=inactive
"""


def test_parse_settings():
    s = C.parse_settings(SETTINGS_TEXT)
    assert (s["channel"], s["power"], s["fec"], s["profile"], s["gain"]) == (165, 30, [50, 100], "balanced", 60)
    assert s["testcall"]["kind"] == "tone" and s["testcall"]["every"] == 2 and s["testcall"]["level"] == -20
    assert s["testcall"]["freq"] == 600
    assert s["services"] == {"deploy": "active", "stream": "active", "wfb-tx": "inactive"}
    empty = C.parse_settings("@@deploy\n@@testcall\n\n@@services\n")
    assert empty["testcall"] is None and empty["profile"] == "robust" and empty["gain"] is None


def test_settings_commands():
    cmds = dict(C.settings_commands({"power": 25, "profile": "fast", "gain": 60}))
    assert cmds["radio power 25"].endswith("wfb-radio.sh --power 25")
    assert cmds["link profile fast"].endswith("wfb-radio.sh --profile fast")
    gain = next(v for k, v in cmds.items() if k.startswith("hydrophone gain 60 (+18.0 dB)"))
    assert "ADC_GAIN=\"60\"" in gain and gain.endswith("systemctl restart deploy")

    (what, cmd), = C.settings_commands({"testcall": {"kind": "upcall", "every": 30, "level": -10}}, now=1000.0)
    assert "--at 1020 --every 30 --level -10" in cmd and " upcall " in cmd  # on a whole multiple of the period
    assert C.settings_commands({"testcall": "off"})[0][1].endswith("--clear")
    (_, cmd), = C.settings_commands({"testcall": {"kind": "tone", "every": 2, "level": -20, "freq": 600}})
    assert cmd.endswith("--level -20 --freq 600")

    for bad in ({"power": 64}, {"power": "x"}, {"gain": -1}, {"profile": "turbo"},
                {"testcall": {"kind": "kazoo"}}, {"testcall": {"kind": "tone", "every": 1}},
                {"testcall": {"kind": "tone", "freq": 9000}}):
        with pytest.raises(C.ControlError, match="must be"):
            C.settings_commands(bad)


# --- web app ----------------------------------------------------------------------------

@pytest.fixture
def ssh_calls(monkeypatch):
    calls = []

    async def fake_ssh(unit, command, timeout=30.0):
        calls.append((unit, command))
        if "@@deploy" in command:
            return SETTINGS_TEXT
        if "reboot" in command:
            raise C.ControlError("cannot reach drifter 2 over the network: connection closed")
        return ""

    monkeypatch.setattr(C, "ssh", fake_ssh)
    return calls


def test_pages_and_status_api(hub):
    with TestClient(A.create_app(hub, watch_reachability=False)) as client:
        assert "Drifter base station" in client.get("/").text
        assert client.get("/unit/2").status_code == 200 and client.get("/unit/9").status_code == 404
        assert client.get("/static/common.js").status_code == 200
        units = client.get("/api/units").json()["units"]
        assert [u["unit"] for u in units] == ["2", "3"] and all(u["state"] == "down" for u in units)
        hub.reachable["2"] = (True, time.time())
        assert client.get("/api/units/2").json()["ssh"]["ok"] is True
        assert client.get("/api/units/9").status_code == 404
        assert client.get("/api/base").json()["port"] == hub.port


def test_settings_and_actions_api(hub, ssh_calls):
    with TestClient(A.create_app(hub, watch_reachability=False)) as client:
        assert client.get("/api/units/2/settings").json()["gain"] == 60

        r = client.post("/api/units/2/settings", json={"power": 99})
        assert r.status_code == 400 and "1-63" in r.json()["detail"]
        r = client.post("/api/units/2/settings", json={"power": 30, "gain": 70})
        assert r.status_code == 200 and r.json()["done"][0] == "radio power 30"
        assert [c for _, c in ssh_calls][-2:] == [c for _, c in C.settings_commands({"power": 30, "gain": 70})]

        assert client.post("/api/units/3/action", json={"action": "stream"}).json()["done"] == "stream restarted"
        assert ssh_calls[-1] == ("3", "sudo -n systemctl restart stream")
        # reboot drops the connection as it goes: still a success
        assert client.post("/api/units/2/action", json={"action": "reboot"}).status_code == 200
        assert client.post("/api/units/2/action", json={"action": "selfdestruct"}).status_code == 400


def test_channel_api(hub, monkeypatch, ssh_calls):
    with TestClient(A.create_app(hub, watch_reachability=False)) as client:
        assert client.post("/api/channel", json={"channel": 36}).status_code == 503  # no radio script

    async def unreachable(unit):
        return unit != "3"

    monkeypatch.setattr(C, "reachable", unreachable)
    with TestClient(A.create_app(hub, radio_cmd=["true"], watch_reachability=False)) as client:
        assert client.post("/api/channel", json={"channel": 37}).status_code == 400
        r = client.post("/api/channel", json={"channel": 36})
        assert r.status_code == 503 and "drifter 3" in r.json()["detail"]
        assert not ssh_calls  # nobody was moved

        monkeypatch.setattr(C, "reachable", lambda unit: asyncio.sleep(0, True))
        r = client.post("/api/channel", json={"channel": 36})
        assert r.json()["done"] == ["drifter 2", "drifter 3", "base station"]
        assert [u for u, _ in ssh_calls] == ["2", "3"] and ssh_calls[0][1].endswith("--channel 36")


def test_audio_websocket(hub):
    with TestClient(A.create_app(hub, watch_reachability=False)) as client:
        with client.websocket_connect("/ws/audio/7") as ws:
            assert ws.receive_json() == {"unit": "7", "fs": 8820.0}
            assert wait_for(lambda: hub.summary("7")["listeners"] == 1)
            send(hub.port, audio_packets(0.5))
            pcm = np.frombuffer(ws.receive_bytes(), "<i2")
            assert pcm.size > 0
        assert wait_for(lambda: hub.summary("7")["listeners"] == 0)
