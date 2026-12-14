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
from tdoa.common import protocol as P  # noqa: E402
from tdoa.receive.rx import UnitStats  # noqa: E402
from tdoa.drifter.tx import Streamer, synthetic_source  # noqa: E402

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
    (_, cmd), = C.settings_commands({"testcall": {"kind": "tone", "every": 1}}, now=1000.0)
    assert "--at 1005 --every 1 " in cmd  # a 0.5 s beep every second
    (_, cmd), = C.settings_commands({"testcall": {"kind": "tone", "every": 2, "level": -20, "freq": 600}})
    assert cmd.endswith("--level -20 --freq 600")

    for bad in ({"power": 64}, {"power": "x"}, {"gain": -1}, {"profile": "turbo"},
                {"testcall": {"kind": "kazoo"}}, {"testcall": {"kind": "chirp", "every": 1}},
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
    with TestClient(A.create_app(hub, background=False)) as client:
        home = client.get("/").text
        assert "Drifter base station" in home and "System status" in home
        assert 'href="/map"' in home and 'href="/listen"' in home
        assert "Real-time listening" in client.get("/listen").text
        assert client.get("/static/devicemap.js").status_code == 200
        assert client.get("/unit/2").status_code == 200 and client.get("/unit/9").status_code == 404
        r = client.get("/static/common.js")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"  # never an old copy after an update
        assert "System configuration" in client.get("/config").text
        r = client.get("/settings", follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"] == "/config"
        units = client.get("/api/units").json()["units"]
        assert [u["unit"] for u in units] == ["2", "3"] and all(u["state"] == "down" for u in units)
        hub.reachable["2"] = (True, time.time())
        assert client.get("/api/units/2").json()["ssh"]["ok"] is True
        assert client.get("/api/units/9").status_code == 404
        assert client.get("/api/base").json()["port"] == hub.port


def test_settings_and_actions_api(hub, ssh_calls):
    with TestClient(A.create_app(hub, background=False)) as client:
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
    with TestClient(A.create_app(hub, background=False)) as client:
        assert client.post("/api/channel", json={"channel": 36}).status_code == 503  # no radio script

    async def unreachable(unit):
        return unit != "3"

    monkeypatch.setattr(C, "reachable", unreachable)
    with TestClient(A.create_app(hub, radio_cmd=["true"], background=False)) as client:
        assert client.post("/api/channel", json={"channel": 37}).status_code == 400
        r = client.post("/api/channel", json={"channel": 36})
        assert r.status_code == 503 and "drifter 3" in r.json()["detail"]
        assert not ssh_calls  # nobody was moved

        monkeypatch.setattr(C, "reachable", lambda unit: asyncio.sleep(0, True))
        r = client.post("/api/channel", json={"channel": 36})
        assert r.json()["done"] == ["drifter 2", "drifter 3", "base station"]
        assert [u for u, _ in ssh_calls] == ["2", "3"] and ssh_calls[0][1].endswith("--channel 36")


def test_audio_websocket(hub):
    with TestClient(A.create_app(hub, background=False)) as client:
        with client.websocket_connect("/ws/audio/7") as ws:
            assert ws.receive_json() == {"unit": "7", "fs": 8820.0}
            assert wait_for(lambda: hub.summary("7")["listeners"] == 1)
            send(hub.port, audio_packets(0.5))
            pcm = np.frombuffer(ws.receive_bytes(), "<i2")
            assert pcm.size > 0
        assert wait_for(lambda: hub.summary("7")["listeners"] == 0)


def test_audio_by_time(hub):
    from tdoa.base import audio as AU
    with TestClient(A.create_app(hub, background=False)) as client:
        t = time.time()
        p = AU.unpack(client.get("/api/audio/2", params={"start": t, "end": t + 2}).content)
        assert p.latest == 0 and p.pcm.size == 0  # expected, never heard
        send(hub.port, audio_packets(2.0))
        assert wait_for(lambda: (hub.audio_latest("7") or 0) > t)
        r = client.get("/api/audio/7", params={"start": t, "end": t + 10})
        assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
        p = AU.unpack(r.content)
        assert p.fs == 8820 and p.valid > 4000 and p.end == p.latest
        assert np.abs(p.pcm).max() > 16000  # the 500 Hz tone at half scale
        assert client.get("/api/audio/9", params={"start": 0, "end": 1}).status_code == 404
        assert client.get("/api/audio/7", params={"start": 0, "end": 60}).status_code == 400
        with client.websocket_connect("/ws/spectrogram") as ws:
            ws.receive_json()
            ends = {u["unit"]: u["audio_end"] for u in ws.receive_json()["units"]}
            assert ends["2"] is None and ends["7"] == hub.audio_latest("7")


def test_spectrogram_websocket_and_history(hub):
    from tdoa.base import spectro as SP
    with TestClient(A.create_app(hub, background=False)) as client:
        with client.websocket_connect("/ws/spectrogram") as ws:
            cfg = ws.receive_json()
            assert cfg["type"] == "config" and cfg["bins"] == SP.BINS and cfg["history_s"] == SP.HISTORY_S
            st = ws.receive_json()
            assert st["type"] == "status" and [u["unit"] for u in st["units"]] == ["2", "3"]
            assert wait_for(lambda: len(hub.watchers) == 1)
            send(hub.port, audio_packets(1.0))
            while True:  # status messages come in between
                m = ws.receive()
                if m.get("bytes"):
                    break
            unit, times, data = SP.unpack(m["bytes"])
            assert unit == "7" and len(times) > 0 and data.shape == (len(times), SP.BINS)
            assert abs(times[0] - time.time()) < 60
        assert wait_for(lambda: not hub.watchers)

        assert wait_for(lambda: len(hub.spectro["7"].range(0, 1e10)[0]) > 20)
        t = hub.spectro["7"].range(0, 1e10)[0]
        r = client.get("/api/spectrogram/7", params={"start": t[0] - 1, "end": t[-1] + 1})
        assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
        unit, times, data = SP.unpack(r.content)
        assert unit == "7" and len(times) == len(t)
        unit, times, _ = SP.unpack(client.get("/api/spectrogram/2", params={"start": 0, "end": 10}).content)
        assert unit == "2" and len(times) == 0  # expected, never heard
        assert client.get("/api/spectrogram/9", params={"start": 0, "end": 10}).status_code == 404
        assert client.get("/api/spectrogram/7", params={"start": 0, "end": 1000}).status_code == 400


# --- Wi-Fi ----------------------------------------------------------------------------------

from tdoa.base import wifi as W  # noqa: E402
from tdoa.base import wifi_nm as NM  # noqa: E402


class FakeNM:
    """Just enough of nmcli for wifi_nm: profiles kept in memory, every change recorded."""

    def __init__(self, profiles=(), active=None):
        self.p = {}
        self.active = active
        self.calls = []
        for i, pr in enumerate(profiles):
            self.p[pr.get("uuid", f"u{i}")] = dict(pr)
        self.n = len(self.p)

    def _settings(self, args):
        return dict(zip(args[::2], args[1::2]))

    def run(self, *a):
        a = list(a)
        if a[:3] == ["-t", "-f", "UUID,DEVICE"]:
            return "".join(f"{u}:wlan0\n" for u in self.p if u == self.active)
        if a[:3] == ["-t", "-f", "UUID,TYPE"]:
            return "".join(f"{u}:802-11-wireless\n" for u in self.p) + "e1:802-3-ethernet\n"
        if a[:2] == ["-e", "no"] and a[-2] == "show" and a[-3] == "connection":
            pr = self.p[a[-1]]
            lines = [f"connection.id:{pr['name']}", f"802-11-wireless.ssid:{pr['ssid']}",
                     f"802-11-wireless.mode:{pr.get('mode', 'infrastructure')}",
                     f"connection.autoconnect-priority:{pr.get('priority', 0)}"]
            if pr.get("km"):
                lines.append(f"802-11-wireless-security.key-mgmt:{pr['km']}")
            return "\n".join(lines) + "\n"
        if a[0] == "-s":
            return self.p[a[-1]].get("psk", "") + "\n"
        if a[:2] == ["-e", "no"] and "device" in a:
            name = self.p[self.active]["name"] if self.active else ""
            return f"GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:{name}\nIP4.ADDRESS[1]:192.168.1.222/24\n"
        if a[:3] == ["-t", "-f", "SSID,SIGNAL,SECURITY"]:
            return "NEAq-Cove-St:67:WPA2\nPhone\\:hot:80:WPA2\n"
        self.calls.append(a)
        if a[:2] == ["connection", "add"]:
            s = self._settings(a[2:])
            self.n += 1
            self.p[f"u{self.n}"] = {"name": s["con-name"], "ssid": s["ssid"], "mode": s.get("802-11-wireless.mode", "infrastructure"),
                                     "km": s.get("wifi-sec.key-mgmt", ""), "psk": s.get("wifi-sec.psk", ""),
                                     "priority": int(s.get("connection.autoconnect-priority", 0))}
        elif a[:2] == ["connection", "modify"]:
            s, pr = self._settings(a[4:]), self.p[a[3]]
            pr["km"] = s.get("wifi-sec.key-mgmt", pr.get("km"))
            pr["psk"] = s.get("wifi-sec.psk", pr.get("psk"))
            pr["ssid"] = s.get("802-11-wireless.ssid", pr["ssid"])
            pr["priority"] = int(s.get("connection.autoconnect-priority", pr.get("priority", 0)))
        elif a[:2] == ["connection", "delete"]:
            del self.p[a[3]]
            if self.active == a[3]:
                self.active = None
        return ""


def neaq_and_more():
    return FakeNM([
        {"uuid": "neaq", "name": "netplan-wlan0-NEAq-Cove-St", "ssid": "NEAq-Cove-St", "km": "wpa-psk", "psk": "aquarium1"},
        {"uuid": "eap", "name": "eduroam", "ssid": "eduroam", "km": "wpa-eap"},
        {"uuid": "old", "name": "old", "ssid": "Old Lab", "km": "wpa-psk", "psk": "oldoldold"},
        {"uuid": "hs", "name": NM.HOTSPOT, "ssid": "drifterbase", "mode": "ap", "km": "wpa-psk", "psk": "abcd-efgh-jkmn"},
    ], active="neaq")


def test_wifi_nm_parsing():
    assert NM.split_terse("Phone\\:hot:80:WPA2") == ["Phone:hot", "80", "WPA2"]
    assert NM.keyed("IP4.ADDRESS[1]:10.0.0.2/24\nIP4.ADDRESS[2]:10.0.0.3/24\nGENERAL.CONNECTION:a:b\n") == \
        {"IP4.ADDRESS": "10.0.0.2/24 | 10.0.0.3/24", "GENERAL.CONNECTION": "a:b"}
    nm = neaq_and_more()
    st = NM.cmd_list({"secrets": False}, nm.run)
    by = {n["ssid"]: n for n in st["networks"]}
    assert set(by) == {"NEAq-Cove-St", "eduroam", "Old Lab"} and "psk" not in by["NEAq-Cove-St"]
    assert by["NEAq-Cove-St"]["active"] and by["NEAq-Cove-St"]["managed"] and not by["eduroam"]["managed"]
    assert st["hotspot"] == {"ssid": "drifterbase", "psk": None, "active": False, "name": NM.HOTSPOT}
    assert st["device"]["ip"] == ["192.168.1.222"] and st["in_range"][0]["ssid"] == "Phone:hot"
    assert NM.cmd_list({"secrets": True}, nm.run)["hotspot"]["psk"] == "abcd-efgh-jkmn"


def test_wifi_nm_add_and_remove():
    nm = neaq_and_more()
    assert NM.add({"ssid": "Phone", "psk": "phonepass"}, None, nm.run) == "added Phone"
    assert nm.calls[-1][:2] == ["connection", "add"] and "wlan0" in nm.calls[-1] and "phonepass" in nm.calls[-1]
    n = len(nm.calls)
    assert NM.add({"ssid": "NEAq-Cove-St", "psk": "aquarium1", "key_mgmt": "wpa-psk"}, None, nm.run) is None
    assert len(nm.calls) == n  # unchanged: nothing run, and the netplan profile is kept
    import hashlib
    nm.p["neaq"]["psk"] = hashlib.pbkdf2_hmac("sha1", b"aquarium1", b"NEAq-Cove-St", 4096, 32).hex()  # as Imager writes it
    assert NM.add({"ssid": "NEAq-Cove-St", "psk": "aquarium1"}, None, nm.run) is None and len(nm.calls) == n
    assert NM.add({"ssid": "NEAq-Cove-St", "psk": "newpass99"}, None, nm.run) == "updated NEAq-Cove-St"
    assert nm.p["neaq"]["psk"] == "newpass99"
    for bad in ({"ssid": "x", "psk": "short"}, {"ssid": "", "psk": "longenough"}, {"ssid": "x" * 33, "psk": ""},
                {"ssid": "eduroam", "psk": "whatever1"}):
        with pytest.raises(NM.NmError):
            NM.add(bad, None, nm.run)
    assert NM.remove("Old Lab", None, nm.run) == "removed Old Lab" and "old" not in nm.p
    assert NM.remove("eduroam", None, nm.run) is None and "eap" in nm.p  # enterprise: left alone


def test_wifi_nm_mirror_keeps_ap_and_enterprise():
    nm = neaq_and_more()
    changed = NM.mirror([{"ssid": "NEAq-Cove-St", "psk": "aquarium1", "key_mgmt": "wpa-psk", "priority": 0},
                         {"ssid": "drifterbase", "psk": "abcd-efgh-jkmn", "key_mgmt": "wpa-psk", "priority": -10}],
                        None, nm.run)
    assert changed == ["added drifterbase", "removed Old Lab"]
    ssids = sorted((p["ssid"], p.get("mode", "infrastructure")) for p in nm.p.values())
    assert ssids == [("NEAq-Cove-St", "infrastructure"), ("drifterbase", "ap"), ("drifterbase", "infrastructure"),
                     ("eduroam", "infrastructure")]
    assert NM.mirror([{"ssid": "NEAq-Cove-St", "psk": "aquarium1", "key_mgmt": "wpa-psk", "priority": 0},
                      {"ssid": "drifterbase", "psk": "abcd-efgh-jkmn", "key_mgmt": "wpa-psk", "priority": -10}],
                     None, nm.run) == []  # idempotent
    with pytest.raises(NM.NmError, match="refusing"):
        NM.mirror([], None, nm.run)


def test_wifi_nm_hotspot():
    nm = FakeNM([{"uuid": "neaq", "name": "NEAq", "ssid": "NEAq-Cove-St", "km": "wpa-psk", "psk": "aquarium1"}])
    assert NM.hotspot("drifterbase", "abcd-efgh-jkmn", nm.run) == "made hotspot drifterbase"
    add = nm.calls[-1]
    for k, v in (("802-11-wireless.mode", "ap"), ("ipv4.method", "shared"), ("connection.autoconnect", "no"),
                 ("802-11-wireless.band", "bg")):
        assert add[add.index(k) + 1] == v
    assert NM.hotspot("drifterbase", "new-password", nm.run) == "hotspot drifterbase updated"
    with pytest.raises(NM.NmError, match="8-63"):
        NM.hotspot("drifterbase", "short", nm.run)
    with pytest.raises(NM.NmError, match="choose another"):
        NM.hotspot("NEAq-Cove-St", "longenough", nm.run)


def test_desired_puts_the_hotspot_last():
    st = NM.cmd_list({"secrets": True}, neaq_and_more().run)
    d = W.desired(st)
    assert [n["ssid"] for n in d] == ["NEAq-Cove-St", "Old Lab", "drifterbase"]  # no enterprise
    assert d[-1] == {"ssid": "drifterbase", "psk": "abcd-efgh-jkmn", "key_mgmt": "wpa-psk", "priority": W.HOTSPOT_PRIORITY}
    assert all(n["priority"] > W.HOTSPOT_PRIORITY for n in d[:-1])
    assert "psk" not in W.public(st)["networks"][0] and W.public(st)["hotspot"]["psk"]


class FakeHub:
    def __init__(self, units):
        self._units = units
        self.reachable = {}

    def units(self):
        return list(self._units)


def fake_wifi(nm_base, drifters):
    """WifiSync over FakeNMs: the base station's, and one per drifter."""
    async def local(cmd):
        try:
            return NM.handle(cmd, nm_base.run)
        except NM.NmError as e:
            raise W.WifiError(str(e))

    async def remote(unit, cmd):
        if unit not in drifters:
            raise W.WifiError(f"cannot reach drifter {unit}")
        return NM.handle({**cmd, "backup": None}, drifters[unit].run)

    return local, remote


def test_wifi_sync_only_when_needed():
    base, d2, d3 = neaq_and_more(), FakeNM([{"name": "x", "ssid": "Stale", "km": "wpa-psk", "psk": "stalestale"}]), FakeNM()
    hub = FakeHub(["2", "3"])
    sync = W.WifiSync(hub, *fake_wifi(base, {"2": d2, "3": d3}))
    hub.reachable = {"2": (True, 0), "3": (False, 0)}

    async def go():
        done = await sync.sync_all()
        assert list(done) == ["2"] and done["2"]["ok"]
        assert sorted(p["ssid"] for p in d2.p.values()) == ["NEAq-Cove-St", "Old Lab", "drifterbase"]
        assert await sync.sync_all() == {}  # nothing changed since
        fp = W.fingerprint(W.desired(await sync.state(secrets=True)))
        assert {u: s["state"] for u, s in sync.unit_status(fp).items()} == {"2": "synced", "3": "waiting"}

        NM.remove("Old Lab", None, base.run)
        hub.reachable["3"] = (True, 0)
        done = await sync.sync_all()
        assert sorted(done) == ["2", "3"] and done["2"]["changed"] == ["removed Old Lab"]
        assert all(p["ssid"] != "Old Lab" for p in d3.p.values())
        assert all(p.get("mode", "infrastructure") == "infrastructure" for p in d3.p.values())  # never an AP

    asyncio.run(go())


def test_wifi_api(hub, monkeypatch):
    base, d2 = neaq_and_more(), FakeNM()
    sync = W.WifiSync(hub, *fake_wifi(base, {"2": d2}))
    hub.reachable["2"] = (True, time.time())
    with TestClient(A.create_app(hub, background=False, wifi_sync=sync)) as client:
        assert "Saved networks" in client.get("/config").text
        w = client.get("/api/wifi").json()
        assert all("psk" not in n for n in w["networks"]) and w["hotspot"]["psk"] == "abcd-efgh-jkmn"
        assert w["drifters"]["2"]["state"] == "pending" and w["drifters"]["3"]["state"] == "pending"

        assert client.post("/api/wifi/networks", json={"ssid": "Phone", "password": "short"}).status_code == 400
        assert client.post("/api/wifi/networks", json={"ssid": "drifterbase", "password": "whatever1"}).status_code == 400
        assert client.post("/api/wifi/networks", json={"ssid": "Phone", "password": "phonepass"}).json()["done"] == ["added Phone"]
        assert wait_for(lambda: any(p["ssid"] == "Phone" for p in d2.p.values()))
        assert client.get("/api/wifi").json()["drifters"]["2"]["state"] == "synced"

        assert client.delete("/api/wifi/networks/Nope").status_code == 404
        assert client.delete("/api/wifi/networks/Phone").json()["done"] == ["removed Phone"]
        assert wait_for(lambda: all(p["ssid"] != "Phone" for p in d2.p.values()))

        r = client.delete("/api/wifi/networks/NEAq-Cove-St").json()  # the one the base station is on
        assert r["deferred"] and "neaq" in base.p  # answered before removing it
        assert wait_for(lambda: "neaq" not in base.p)

        assert client.post("/api/wifi/hotspot", json={"password": "x"}).status_code == 400
        assert client.post("/api/wifi/hotspot", json={"password": "new-hotspot-pw"}).status_code == 200
        assert wait_for(lambda: any(p.get("psk") == "new-hotspot-pw" for p in d2.p.values()))
        assert client.post("/api/wifi/sync", json={}).json()["done"] == {"2": ["no change"]}


# --- the base station's own GPS -----------------------------------------------------------------

def test_range_bearing():
    d, b = A.range_bearing(42.0, -71.0, 42.01, -71.0)  # 0.01° north
    assert d == pytest.approx(1112, abs=2) and b == pytest.approx(0, abs=0.01)
    d, b = A.range_bearing(42.0, -71.0, 42.0, -70.99)  # east
    assert d == pytest.approx(826, abs=2) and b == pytest.approx(90, abs=0.01)
    assert A.range_bearing(42.0, -71.0, 41.99, -71.01)[1] == pytest.approx(216.6, abs=0.2)  # south-west


class FakeGps:
    def __init__(self, fix):
        self.fix = fix

    def summary(self):
        return self.fix


def test_base_gps_and_drifter_range(hub):
    send(hub.port, status={**STATUS, "gps": {"mode": 3, "lat": 42.01, "lon": -71.0, "sats": [8, 10]}})
    assert wait_for(lambda: "7" in hub.rx.status)
    gps = FakeGps({"mode": 3, "lat": 42.0, "lon": -71.0, "age": 0.5, "sats": [9, 12]})
    with TestClient(A.create_app(hub, background=False, gps=gps)) as client:
        assert client.get("/api/base").json()["gps"]["sats"] == [9, 12]
        u = client.get("/api/units/7").json()
        assert u["from_base"]["bearing"] == 0 and abs(u["from_base"]["m"] - 1112) <= 2
        assert "from_base" not in client.get("/api/units/2").json()  # never heard: no position
        gps.fix = {"mode": 1, "age": 0.5}  # the base station has lost its fix
        assert "from_base" not in client.get("/api/units/7").json()
    with TestClient(A.create_app(hub, background=False)) as client:  # no GPS at all
        assert client.get("/api/base").json()["gps"] is None and "from_base" not in client.get("/api/units/7").json()


def test_map_page_and_offline_map(hub, tmp_path):
    mdir = tmp_path / "map"
    with TestClient(A.create_app(hub, background=False, map_dir=mdir)) as client:
        assert client.get("/map").status_code == 200
        assert client.get("/api/map").json() == {"assets": None, "area": None, "tiles": None, "chart": None}
        assert client.get("/map-data/area.pmtiles").status_code == 404

        (mdir / "assets").mkdir(parents=True)
        (mdir / "assets" / "versions.json").write_text('{"maplibre_js": "maplibre-gl-5.24.1.js"}')
        (mdir / "area.pmtiles").write_bytes(bytes(range(256)) * 4)
        (mdir / "area.json").write_text('{"center": [43.66, -70.26], "bbox": [-70.6, 43.4, -69.9, 43.9], "build": "20261203"}')
        (tmp_path / "secret").write_text("x")
        m = client.get("/api/map").json()
        assert m["assets"]["maplibre_js"] == "maplibre-gl-5.24.1.js" and m["tiles"] == "/map-data/area.pmtiles"
        assert m["area"]["bbox"][0] == -70.6 and m["chart"] is None
        (mdir / "chart.pmtiles").write_bytes(b"PMTiles")
        (mdir / "chart.json").write_text('{"bbox": [-70.6, 43.4, -69.9, 43.9], "maxzoom": 16, "date": "2026-12-03"}')
        assert client.get("/api/map").json()["chart"] == {"tiles": "/map-data/chart.pmtiles", "maxzoom": 16,
                                                         "date": "2026-12-03"}
        # the PMTiles reader asks for byte ranges
        r = client.get("/map-data/area.pmtiles", headers={"Range": "bytes=256-263"})
        assert r.status_code == 206 and r.content == bytes(range(8))
        assert client.get("/map-data/assets/versions.json").status_code == 200
        # nothing outside the map directory
        assert client.get("/map-data/../secret").status_code == 404
        assert client.get("/map-data/%2e%2e/secret").status_code == 404
        assert client.get("/map-data/assets").status_code == 404
    with TestClient(A.create_app(hub, background=False)) as client:  # no map directory at all
        assert client.get("/api/map").json()["assets"] is None
        assert client.get("/map-data/area.pmtiles").status_code == 404


def test_chart_tile_ranges():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "base" / "chart-tiles.py"
    spec = importlib.util.spec_from_file_location("chart_tiles", path)
    ct = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ct)
    assert ct.tile_xy(-70.24, 43.655, 15) == (9990, 11958)  # NOAA served this one (level 13)
    assert ct.tms_y(15, 11958) == 2 ** 15 - 1 - 11958 and ct.tms_y(15, ct.tms_y(15, 7)) == 7
    t = list(ct.tiles((-70.30, 43.62, -70.20, 43.68), 2, 13))
    assert len(t) == len(set(t)) == 23 and min(z for z, _, _ in t) == 2


def test_hub_writes_metrics_csv_like_the_field_test_gui(hub, tmp_path):
    import csv

    from tdoa.receive import linkreport
    from tdoa.receive.metrics import METRICS_FIELDS

    class FakeGps:  # the base station's GPS: 0.01 deg (~1.1 km) north of the buoy
        def summary(self):
            return {"mode": 3, "age": 0.5, "lat": 42.37, "lon": -71.05}

    hub.rx_gps = FakeGps()
    send(hub.port, audio_packets(1.0), STATUS)
    hub.links["2"].feed(ANT)  # drifter 2's radio statistics (wfb-rx.sh's log)
    hub.links["2"].feed(PKT)
    path = tmp_path / "stream" / "metrics.csv"

    def rows():
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    assert wait_for(lambda: any(r["unit"] == "7" and r["pkts"] not in ("", "0") for r in rows()) and
                    any(r["unit"] == "2" and r["frames"] for r in rows()), timeout=6)
    assert path.read_text().splitlines()[0] == ",".join(METRICS_FIELDS)
    r7 = next(r for r in rows() if r["unit"] == "7" and r["pkts"] not in ("", "0"))
    assert int(r7["lost"]) == 0 and float(r7["stream_loss_pct"]) == 0 and float(r7["latency_ms"]) > 0
    assert float(r7["buoy_lat"]) == 42.36 and float(r7["laptop_lat"]) == 42.37
    assert float(r7["distance_m"]) == pytest.approx(1112, abs=5)
    assert r7["channel"] == "165" and r7["tx_power"] == "30" and float(r7["temp"]) == 51.0
    r2 = next(r for r in rows() if r["unit"] == "2" and r["frames"])
    assert (r2["frames"], r2["frags"], r2["frags_lost"], r2["fec_recovered"], r2["lost_after_fec"]) == \
        ("74", "72", "3", "2", "0")
    assert (r2["rssi"], r2["rssi_min"], r2["snr"], r2["mcs"]) == ("-33", "-34", "29", "1")
    assert float(r2["raw_loss_pct"]) == pytest.approx(100 * 3 / 72)
    assert all(r["unit"] in ("2", "3", "7") for r in rows())  # every drifter every second, heard or not
    # wfb_rx's raw statistics are kept too, with the base station's time
    raw = (tmp_path / "stream" / "wfb" / "rx-port2.log").read_text().splitlines()
    assert raw[0].split("\t", 1)[1] == ANT.rstrip("\n") and float(raw[0].split("\t")[0]) > 1.7e9
    # and tdoa-linkreport reads it as it reads the GUI's
    rep = linkreport.report(linkreport.load([str(path)]), 500)
    assert "unit 7:" in rep and "1000-1500 m" in rep.split("unit 7:")[1].split("unit")[0]


def test_metrics_path_keeps_an_older_layout(tmp_path):
    (tmp_path / "metrics.csv").write_text("time,unit,something_else\n")
    assert Hub._metrics_path(str(tmp_path)).startswith(str(tmp_path / "metrics-"))
    (tmp_path / "metrics.csv").unlink()
    assert Hub._metrics_path(str(tmp_path)) == str(tmp_path / "metrics.csv")


def test_link_tail_takes_the_fec_block_size_from_earlier_in_the_log(tmp_path):
    log = tmp_path / "rx-port7.log"
    log.write_text("1\tSESSION\t5:1:8:12\n" + ANT + PKT + "2\tSESSION\t6:1:20:30\n" + ANT + PKT)
    t = LinkTail(str(log), 7)
    t.start()
    try:
        with open(log, "a") as f:
            assert wait_for(lambda: t.parser.fec == (20, 30))  # the last session's, before reading on
            f.write(ANT + PKT)
            f.flush()
            assert wait_for(lambda: t.latest is not None)
        assert t.latest.fec == (20, 30)
    finally:
        t.stop.set()
