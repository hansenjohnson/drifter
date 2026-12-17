"""Sounds picked out on the real-time listening page and located from there (tdoa.base.sounds and /api/sounds)."""

import json
import time
from collections import deque

import numpy as np
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from tdoa.analysis.session import distance_m  # noqa: E402
from tdoa.base import app as A  # noqa: E402
from tdoa.base import audio as AU  # noqa: E402
from tdoa.base import simulate as SM  # noqa: E402
from tdoa.base import spectro as SP  # noqa: E402
from tdoa.base.hub import Hub  # noqa: E402
from tdoa.base.sounds import HubSource, SoundError, Sounds  # noqa: E402
from tdoa.receive.rx import Block  # noqa: E402

FS, N, C = 8820.0, 353, 1500.0
LAT, LON = 43.675, -70.225
M_LAT, M_LON = 1 / 111_195, 1 / (111_195 * np.cos(np.radians(LAT)))
UNITS = {"1": (LAT, LON), "2": (LAT + 300 * M_LAT, LON + 30 * M_LON), "3": (LAT + 40 * M_LAT, LON + 320 * M_LON),
         "4": (LAT + 330 * M_LAT, LON + 300 * M_LON)}
SOURCE = (LAT + 180 * M_LAT, LON + 130 * M_LON)


def upcall(t):
    x = np.sin(2 * np.pi * (100 * t + 50 * t * t))
    return np.where((t >= 0) & (t < 1), 0.3 * x * np.sin(np.pi * np.clip(t, 0, 1)), 0)


def hear(hub, t_call, units=UNITS, seconds=20.0, clock="gps"):
    """Give the hub 20 s of audio and the positions of real drifters, with one upcall from SOURCE at t_call."""
    rng = np.random.default_rng(5)
    for u in units:
        t0 = t_call - 8.0 + 0.01 * int(u) ** 2  # no two start together
        au = hub.audio[u] = AU.UnitAudio(60.0)
        delay = distance_m(SOURCE, UNITS[u]) / C
        for k in range(int(seconds * FS / N)):
            t = t0 + (k * N + np.arange(N)) / FS
            x = upcall(t - t_call - delay) + rng.normal(0, 0.003, N)
            au.add(t[0], Block(u, 1, k * N, t[0], FS, x.astype(np.float32), True, 2, arrival=t[0] + 1), clock)
        hub.track[u] = deque((t_call + dt, *UNITS[u]) for dt in (-5.0, 0.0, 5.0))


def box(t_call, unit="1", **kw):
    t = t_call + distance_m(SOURCE, UNITS[unit]) / C
    return {"unit": unit, "t0": t - 0.1, "t1": t + 1.1, "f_low": 60, "f_high": 300, **kw}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(SM, "PREFILL_S", 60.0)
    monkeypatch.setattr(SM.Simulator.__init__, "__defaults__", (SP.HISTORY_S, 60.0, 1, None))
    h = Hub(["1", "2", "3", "4"], str(tmp_path / "stream"), None, port=0, bind="127.0.0.1", latency_s=0.2).start()
    yield h
    h.stop()


@pytest.fixture
def client(hub):
    with TestClient(A.create_app(hub, background=False)) as c:
        yield c


def test_a_box_around_a_call_is_listed_and_located(hub, client):
    t = time.time() - 30
    hear(hub, t)
    s = client.post("/api/sounds", json=box(t)).json()
    assert (s["id"], s["unit"], s["localized"], s["where"], s["audio"], s["simulated"]) == (1, "1", False, None, True, False)
    assert client.get("/api/sounds/1").json()["detail"] is None

    r = client.post("/api/sounds/1/localize").json()
    assert {m["unit"]: m["status"] for m in r["matches"]} == {"2": "ok", "3": "ok", "4": "ok"}
    for m in r["matches"]:
        assert m["delay_s"] == pytest.approx((distance_m(SOURCE, UNITS[m["unit"]]) - distance_m(SOURCE, UNITS["1"])) / C, abs=3e-4)
    w = r["where"]
    assert w["kind"] == "fix" and distance_m((w["lat"], w["lon"]), SOURCE) < 3
    assert "truth_m" not in w and w["speed_tol"] == 60 and w["speed_shift_m"] > 1

    d = client.get("/api/sounds/1").json()["detail"]  # what the map draws
    assert d["reference"] == "1" and {x["unit"] for x in d["drifters"]} == set(UNITS)
    assert {frozenset(h["units"]) for h in d["hyperbolas"]} == {frozenset((a, b)) for a in UNITS for b in UNITS if a != b}
    assert len(d["fixes"][0]["ellipse"]) > 20 and d["truth"] is None
    for h in d["hyperbolas"]:  # every pair's curve passes by the source
        assert min(distance_m(p, SOURCE) for p in h["latlon"]) < 30


def test_fewer_drifters_give_less(hub):
    t = time.time() - 30
    sounds = Sounds(hub)
    hear(hub, t, ["1", "2", "3"])
    w = sounds.localize(sounds.add(box(t))["id"])["where"]
    assert w["kind"] == "fix" and w["dof"] == 0  # nothing left over to check it with
    del hub.audio["3"]
    s = sounds.localize(1)
    assert s["where"]["kind"] == "curve" and len(sounds.get(1)["detail"]["hyperbolas"]) == 1
    del hub.audio["2"]
    s = sounds.localize(1)
    assert s["where"]["kind"] == "none" and s["where"]["reason"] and sounds.get(1)["detail"] is None


def test_without_positions_or_a_good_clock_there_is_no_fix(hub):
    t = time.time() - 30
    sounds = Sounds(hub)
    hear(hub, t)
    hub.track.clear()
    assert sounds.localize(sounds.add(box(t))["id"])["where"]["kind"] == "none"
    hear(hub, t, clock="arrival")  # off by up to a second: the delays say nothing
    assert sounds.localize(1)["where"]["kind"] != "fix"


def test_positions_are_those_of_the_time_of_the_sound(hub):
    hub.track["1"] = deque([(1000.0, 43.0, -70.0), (1010.0, 43.1, -70.2)])
    assert hub.position("1", 1005.0) == pytest.approx((43.05, -70.1))
    assert hub.position("1", 1200.0) is None and hub.position("2", 1005.0) is None


def test_changing_the_box_clears_what_was_found_with_the_old_one(hub, client):
    t = time.time() - 30
    hear(hub, t)
    b = box(t)
    client.post("/api/sounds", json=b)
    client.post("/api/sounds/1/localize")
    rev = client.get("/api/sounds").json()["rev"]
    same = client.put("/api/sounds/1", json=b).json()
    assert same["localized"] and client.get("/api/sounds").json()["rev"] == rev
    s = client.put("/api/sounds/1", json={"f_high": 280}).json()
    assert (s["f_high"], s["t0"], s["localized"], s["matches"]) == (280, b["t0"], False, [])
    assert client.get("/api/sounds").json()["rev"] > rev
    assert client.post("/api/sounds/1/localize").json()["where"]["kind"] == "fix"


def test_bad_requests_say_what_is_wrong(hub, client):
    t = time.time() - 30
    hear(hub, t)
    for bad in ({"unit": "9"}, {"t1": t - 60}, {"t1": box(t)["t0"] + 0.001}, {"f_high": 60}, {"t0": "soon"}, {"t0": None},
                {"t0": t - 4000, "t1": t - 3999}):
        r = client.post("/api/sounds", json={**box(t), **bad})
        assert r.status_code == 400 and r.json()["detail"], bad
    assert client.get("/api/sounds").json()["sounds"] == []
    for r in (client.get("/api/sounds/5"), client.put("/api/sounds/5", json=box(t)), client.delete("/api/sounds/5"),
              client.post("/api/sounds/5/localize")):
        assert r.status_code == 404
    client.post("/api/sounds", json=box(t))
    assert client.put("/api/sounds/1", json={"t1": t + 500}).status_code == 400
    assert client.get("/api/sounds/1").json()["t1"] == pytest.approx(box(t)["t1"])  # as it was


def test_the_list_survives_a_restart_without_the_audio(hub, tmp_path):
    t, path = time.time() - 30, str(tmp_path / "sounds.json")
    hear(hub, t)
    sounds = Sounds(hub, path)
    sounds.add(box(t))
    sounds.add(box(t, "2"))
    sounds.localize(1)
    sounds.remove(2)
    hub.audio.clear()
    again = Sounds(hub, path)
    (s,) = again.list()["sounds"]
    assert s["where"]["kind"] == "fix" and not s["audio"] and again.get(1)["detail"]["hyperbolas"]
    with pytest.raises(SoundError, match="no longer in memory"):
        again.localize(1)
    assert again.get(1)["where"]["kind"] == "fix"  # still there
    hear(hub, t)
    assert again.add(box(t))["id"] == 3  # numbers are not used twice


def test_an_unreadable_list_is_set_aside(hub, tmp_path):
    path = tmp_path / "sounds.json"
    for text in ("{nonsense", json.dumps({"version": 99, "sounds": []}), json.dumps([1])):
        path.write_text(text)
        assert Sounds(hub, str(path)).list()["sounds"] == []
        (bad,) = tmp_path.glob("sounds.json.bad-*")
        assert bad.read_text() == text and not path.exists()
        bad.unlink()


def test_simulated_sounds_are_located_marked_and_go_with_the_simulation(hub, client, tmp_path):
    hub.simulate(True)
    sim = hub.sim
    end, kinds = hub.audio_latest("1"), []
    for c in [c for c in sim.history if c.t + c.duration + 6 < end]:
        t = c.t + c.heard["1"][0]  # when drifter 1 heard it
        s = client.post("/api/sounds", json={"unit": "1", "t0": t - 0.1, "t1": t + c.duration + 0.1, "f_low": 60, "f_high": 900}).json()
        w = client.post(f"/api/sounds/{s['id']}/localize").json()["where"]
        assert s["simulated"] and w["kind"] in ("fix", "bearing")  # a few are too far away for a distance
        kinds.append(w["kind"])
        if w["kind"] == "fix":
            assert w["truth_m"] < w["semi_major_m"] + 1
    assert "fix" in kinds
    f = list(tmp_path.rglob("sounds.json"))
    assert not f or json.loads(f[0].read_text())["sounds"] == []
    rev = client.get("/api/sounds").json()["rev"]
    hub.simulate(False)
    r = client.get("/api/sounds").json()
    assert r["sounds"] == [] and r["rev"] > rev


def test_the_search_reads_audio_on_an_even_grid_with_its_gaps_marked(hub):
    a = hub.audio["1"] = AU.UnitAudio(60.0)
    t0 = 1_800_000_000.0
    for k in [*range(100), *range(150, 250)]:  # 2 s missing
        x = (np.arange(k * N, (k + 1) * N) % 1000 + 1).astype(np.float32) / 32768
        a.add(t0 + k * N / FS, Block("1", 1, k * N, t0 + k * N / FS, FS, x, True, 2, arrival=t0))
    start = t0 + 3.00003
    c = HubSource(hub).clip("1", start, start + 4)
    assert start - 1.01 / FS <= c.t0 <= start + 1e-6  # at or just before what was asked for
    want = np.round((c.t0 - t0) * FS) + np.arange(len(c.x))
    assert np.array_equal(np.round(c.x * 32768)[c.valid], (want % 1000 + 1)[c.valid])
    gap = (want >= 100 * N) & (want < 150 * N)
    assert np.array_equal(~c.valid, gap) and not c.x[gap].any()
    assert HubSource(hub).clip("1", t0 - 50, t0 - 40) is None and HubSource(hub).clip("8", t0, t0 + 1) is None
