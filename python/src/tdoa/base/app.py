"""tdoa-base: the base station's web app (runs on the base station Pi as drifterbase-web.service).

    tdoa-base --units 1,2,3,4 --out ~/data/stream --wfb-logs ~/.cache/drifter/wfb --port 80

Receives and records every buoy (replacing tdoa-stream-rx there; plus metrics.csv, a row per buoy per
second as the field test GUI records: see hub.py) and serves, at http://drifterbase.local/:
  /            every buoy's connection status at a glance, and the radio channel
  /unit/<U>    one buoy: details, live audio, test calls and restarts
  /config      system configuration: the radio channel (every buoy and the base station), each buoy's
               radio power, link profile and hydrophone gain, the base station's Wi-Fi networks (synced
               to every buoy) and its hotspot (/settings redirects here); the simulated audio feed
  /listen      every buoy's live spectrogram and audio, with the last hour to scroll back through and replay
  /map         the base station and the buoys on a map (offline: the base map from map-setup.sh)
JSON under /api/, live audio as int16 PCM on the websocket /ws/audio/<U>; spectrograms and the last
hour's audio by time under /api/spectrogram/<U> and /api/audio/<U>; the sounds picked out on the listening
page, and where they came from, under /api/sounds (sounds.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import socket
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from ..common import status as S
from . import audio as A
from . import control, spectro, wifi
from .hub import Hub
from .simulate import CENTER
from .sounds import SoundError, Sounds

STATIC = Path(__file__).parent / "static"


def local_ips() -> list[str]:
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [a for a in out.split() if "." in a and not a.startswith("127.")]


def range_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """Distance (m) and initial bearing (degrees true) from point 1 to point 2."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * 6371008.8 * math.asin(math.sqrt(a))
    b = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return d, b % 360


def fixed(gps: dict | None, max_age: float = 15.0) -> bool:
    return bool(gps) and gps.get("mode", 0) >= 2 and "lat" in gps and gps.get("age", 0) <= max_age


def with_range(summary: dict, base_gps: dict | None) -> dict:
    """Add the drifter's distance and bearing from the base station, when both have a position."""
    g = summary.get("gps")
    if fixed(base_gps) and g and g.get("mode", 0) >= 2 and "lat" in g:
        d, b = range_bearing(base_gps["lat"], base_gps["lon"], g["lat"], g["lon"])
        summary["from_base"] = {"m": round(d), "bearing": round(b)}
    return summary


def base_info(hub: Hub, version_file: str | None, gps=None) -> dict:
    radio = S.wfb_radio()
    out = {"host": socket.gethostname(), "time": time.time(), "up": S.uptime_s(),
           "version": S.code_version(version_file) if version_file else None,
           "radio": None if radio is None else {k: radio.get(k) for k in ("if", "ch", "power", "mode")},
           "pi": S.pi_health() or None, "port": hub.port, "ips": local_ips(),
           "gps": gps.summary() if gps else None, "clock": S.chrony()}
    if hub.out_dir:
        try:
            out["disk_gb"] = round(shutil.disk_usage(hub.out_dir).free / 1e9, 1)
        except OSError:
            pass
    return out


def map_info(map_dir: Path | None) -> dict:
    """What the map page needs from map-setup.sh's MAP_DIR: the area and the map library's files."""
    def read(name: str) -> dict | None:
        try:
            return json.loads((map_dir / name).read_text())
        except (OSError, ValueError, TypeError):
            return None

    assets = read("assets/versions.json") if map_dir else None
    tiles = bool(map_dir) and (map_dir / "area.pmtiles").is_file()
    chart = None
    if map_dir and (map_dir / "chart.pmtiles").is_file():  # NOAA's nautical chart
        c = read("chart.json") or {}
        chart = {"tiles": "/map-data/chart.pmtiles", "maxzoom": c.get("maxzoom"), "date": c.get("date")}
    return {"assets": assets, "area": read("area.json") if tiles else None,
            "tiles": "/map-data/area.pmtiles" if tiles else None, "chart": chart}


def simulation_center(area: dict | None) -> tuple[float, float]:
    """Where to put the simulated drifters: their usual place if the offline map shows it, else its middle."""
    lat, lon = CENTER
    if area and area.get("bbox"):
        w, s, e, n = area["bbox"]
        if not (w < lon < e and s < lat < n):
            return (s + n) / 2, (w + e) / 2
    return lat, lon


def create_app(hub: Hub, version_file: str | None = None, radio_cmd: list[str] | None = None,
               background: bool = True, wifi_sync: wifi.WifiSync | None = None, gps=None,
               map_dir: str | Path | None = None) -> FastAPI:
    """background: keep checking which buoys are reachable, and sync their Wi-Fi networks.
    gps: the base station's own GPS (status.GpsdWatcher), for its position and each buoy's range.
    map_dir: the offline base maps (map-setup.sh's MAP_DIR: street map and nautical chart), served at /map-data/."""
    map_root = Path(map_dir).resolve() if map_dir else None
    sync = wifi_sync or wifi.WifiSync(hub)
    sounds = Sounds(hub, os.path.join(hub.out_dir, "sounds.json") if hub.out_dir else None)
    tasks: set[asyncio.Task] = set()

    def soon(coro) -> None:  # run after answering (a sync takes a while; a removal may cut us off)
        t = asyncio.create_task(coro)
        tasks.add(t)
        t.add_done_callback(tasks.discard)

    async def sync_quietly(delay: float = 0.0, then=None) -> None:
        await asyncio.sleep(delay)
        try:
            if then:
                await then
            await sync.sync_all()
        except wifi.WifiError:
            pass

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            soon(control.watch_reachability(hub))
            soon(sync.loop())
        yield
        for t in list(tasks):
            t.cancel()

    app = FastAPI(title="Drifter base station", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def revalidate(request, call_next):
        # pages and scripts: browsers check for a newer copy each time (cheap, by ETag), so a push-base.sh
        # update never leaves a page running against an old common.js; the map tiles set their own
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def known(unit: str) -> str:
        if unit not in hub.units():
            raise HTTPException(404, f"no drifter {unit}")
        return unit

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/unit/{unit}", include_in_schema=False)
    async def unit_page(unit: str):
        known(unit)
        return FileResponse(STATIC / "unit.html")

    @app.get("/config", include_in_schema=False)
    async def config_page():
        return FileResponse(STATIC / "config.html")

    @app.get("/settings", include_in_schema=False)
    async def settings_page():  # its old name
        return RedirectResponse("/config")

    @app.get("/listen", include_in_schema=False)
    async def listen_page():
        return FileResponse(STATIC / "listen.html")

    # --- Map -----------------------------------------------------------------------------

    @app.get("/map", include_in_schema=False)
    async def map_page():
        return FileResponse(STATIC / "map.html")

    @app.get("/api/map")
    async def get_map():
        return map_info(map_root)

    @app.get("/map-data/{path:path}", include_in_schema=False)
    async def map_data(path: str):
        # the tiles (read in pieces: FileResponse answers Range requests), the library, fonts, icons
        f = (map_root / path).resolve() if map_root else None
        if f is None or not f.is_relative_to(map_root) or not f.is_file():
            raise HTTPException(404, "not in the offline map (run map-setup.sh)")
        return FileResponse(f, headers={"Cache-Control": "max-age=3600"})

    # --- Wi-Fi ---------------------------------------------------------------------------

    def wifi_fail(e: wifi.WifiError):
        msg = str(e)
        raise HTTPException(400 if "must be" in msg or "choose another" in msg or "enterprise" in msg else 503, msg)

    async def state(secrets: bool = False) -> dict:
        try:
            return await sync.state(secrets)
        except wifi.WifiError as e:
            wifi_fail(e)

    @app.get("/api/wifi")
    async def get_wifi():
        st = await state(secrets=True)
        nets = wifi.desired(st)
        return {**wifi.public(st), "drifters": sync.unit_status(wifi.fingerprint(nets) if nets else None)}

    @app.post("/api/wifi/networks")
    async def add_network(body: dict = Body(...)):
        st = await state()
        hs = st.get("hotspot") or {}
        if body.get("ssid") == hs.get("ssid"):
            raise HTTPException(400, "that is the base station's own hotspot")
        try:
            r = await sync.local({"cmd": "add", "ssid": body.get("ssid"), "psk": body.get("password") or "",
                                  "priority": int(body.get("priority") or 0)})
        except wifi.WifiError as e:
            wifi_fail(e)
        soon(sync_quietly())
        return {"done": r["changed"] or ["no change"]}

    @app.delete("/api/wifi/networks/{ssid}")
    async def remove_network(ssid: str):
        st = await state()
        mine = [n for n in st["networks"] if n["ssid"] == ssid and n["managed"]]
        if not mine:
            raise HTTPException(404, f"no saved network {ssid}")
        if any(n["active"] for n in mine):
            # the base station is on it, maybe so is whoever asked: answer first, then remove it
            soon(sync_quietly(2.0, sync.local({"cmd": "remove", "ssid": ssid})))
            return {"done": [f"removing {ssid}: the base station will move to another saved network, "
                             "or start its hotspot"], "deferred": True}
        try:
            r = await sync.local({"cmd": "remove", "ssid": ssid})
        except wifi.WifiError as e:
            wifi_fail(e)
        soon(sync_quietly())
        return {"done": r["changed"]}

    @app.post("/api/wifi/hotspot")
    async def set_hotspot(body: dict = Body(...)):
        st = await state()
        hs = st.get("hotspot") or {}
        ssid = body.get("ssid") or hs.get("ssid") or "drifterbase"
        try:
            r = await sync.local({"cmd": "hotspot", "ssid": ssid, "psk": body.get("password")})
        except wifi.WifiError as e:
            wifi_fail(e)
        soon(sync_quietly())
        return {"done": r["changed"]}

    @app.post("/api/wifi/retry")
    async def retry_wifi():
        try:
            await wifi.retry_now()
        except wifi.WifiError as e:
            wifi_fail(e)
        return {"done": ["looking for saved networks: the hotspot stops for up to a minute"]}

    @app.post("/api/wifi/sync")
    async def sync_now():
        try:
            done = await sync.sync_all(force=True)
        except wifi.WifiError as e:
            wifi_fail(e)
        return {"done": {u: (st.get("changed") or ["no change"]) if st.get("ok") else ["failed: " + st["error"]]
                         for u, st in done.items()}}

    @app.get("/api/units")
    async def units():
        now = time.time()
        base_gps = gps.summary() if gps else None
        return {"time": now, "units": [with_range(hub.summary(u, now), base_gps) for u in hub.units()]}

    @app.get("/api/units/{unit}")
    async def unit(unit: str):
        return with_range(hub.summary(known(unit)), gps.summary() if gps else None)

    @app.get("/api/base")
    async def base():
        return await asyncio.to_thread(base_info, hub, version_file, gps)

    @app.get("/api/units/{unit}/settings")
    async def get_settings(unit: str):
        try:
            return await control.read_settings(known(unit))
        except control.ControlError as e:
            raise HTTPException(503, str(e))

    @app.post("/api/units/{unit}/settings")
    async def post_settings(unit: str, change: dict = Body(...)):
        known(unit)
        try:
            control.settings_commands(change)  # check them all before changing anything
            done = await control.apply_settings(unit, change)
        except control.ControlError as e:
            raise HTTPException(400 if "must be" in str(e) else 503, str(e))
        return {"done": done}

    @app.post("/api/units/{unit}/action")
    async def post_action(unit: str, body: dict = Body(...)):
        known(unit)
        try:
            return {"done": await control.action(unit, str(body.get("action")))}
        except control.ControlError as e:
            raise HTTPException(400 if "unknown action" in str(e) else 503, str(e))

    @app.post("/api/channel")
    async def post_channel(body: dict = Body(...)):
        if not radio_cmd:
            raise HTTPException(503, "this base station cannot change its radio channel")
        units = [u for u in hub.units() if u in hub.expected or hub.summary(u)["state"] != "down"]
        try:
            return {"done": await control.set_channel(units, body.get("channel"), radio_cmd)}
        except control.ControlError as e:
            raise HTTPException(400 if "must be" in str(e) else 503, str(e))

    @app.websocket("/ws/audio/{unit}")
    async def audio(ws: WebSocket, unit: str):
        await ws.accept()
        lst = hub.listen(unit, asyncio.get_running_loop())
        try:
            await ws.send_json({"unit": unit, "fs": hub.fs.get(unit, 8820.0)})
            while True:
                await ws.send_bytes(await lst.q.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.unlisten(unit, lst)

    # --- Spectrograms and audio by time (the real-time listening page) -----------------

    @app.get("/api/spectrogram/{unit}")
    async def get_spectrogram(unit: str, start: float, end: float):
        """The unit's spectrogram columns from start to end (POSIX s): spectro.pack's binary format."""
        known(unit)
        if not end > start or end - start > 120:
            raise HTTPException(400, "end must be after start, at most 120 s later")
        return Response(hub.spectrogram(unit, start, end), media_type="application/octet-stream")

    @app.get("/api/audio/{unit}")
    async def get_audio(unit: str, start: float, end: float):
        """The unit's audio from start to end (POSIX s), or to the latest there is: audio.pack's binary format."""
        known(unit)
        if not end > start or end - start > A.MAX_PIECE_S:
            raise HTTPException(400, f"end must be after start, at most {A.MAX_PIECE_S:.0f} s later")
        return Response(hub.audio_range(unit, start, end), media_type="application/octet-stream")

    # --- The simulated audio feed (simulate.py) -----------------------------------------

    @app.get("/api/simulation")
    async def get_simulation():
        units = [u for u in hub.units() if hub.simulated(u)]
        return {"on": bool(units), "units": units}

    @app.post("/api/simulation")
    async def post_simulation(body: dict = Body(...)):
        if not isinstance(body.get("on"), bool):
            raise HTTPException(400, "on must be true or false")
        units = await asyncio.to_thread(hub.simulate, body["on"], simulation_center(map_info(map_root)["area"]))
        if body["on"] and not units:
            raise HTTPException(409, "every drifter is being received: there is no channel to simulate")
        return {"on": bool(units), "units": units}

    # --- Sounds picked out on the listening page (sounds.py) ------------------------------

    @asynccontextmanager
    async def sound_errors():
        try:
            yield
        except KeyError:
            raise HTTPException(404, "no such sound (removed, or from a simulated feed that has ended)")
        except SoundError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/sounds")
    def get_sounds():
        return sounds.list()

    @app.post("/api/sounds")
    async def post_sound(box: dict = Body(...)):
        async with sound_errors():
            return await asyncio.to_thread(sounds.add, box)

    @app.get("/api/sounds/{sound_id}")
    async def get_sound(sound_id: int):
        async with sound_errors():
            return await asyncio.to_thread(sounds.get, sound_id)

    @app.put("/api/sounds/{sound_id}")
    async def put_sound(sound_id: int, box: dict = Body(...)):
        async with sound_errors():
            return await asyncio.to_thread(sounds.edit, sound_id, box)

    @app.delete("/api/sounds/{sound_id}")
    async def delete_sound(sound_id: int):
        async with sound_errors():
            await asyncio.to_thread(sounds.remove, sound_id)
        return {"done": True}

    @app.post("/api/sounds/{sound_id}/localize")
    async def localize_sound(sound_id: int):
        async with sound_errors():
            return await asyncio.to_thread(sounds.localize, sound_id)

    def spectro_status() -> dict:
        units = []
        for u in hub.units():
            s = hub.summary(u)
            units.append({"unit": u, "state": s["state"], "heard_age": s["heard_age"], "sim": s["simulated"],
                          "clock": hub.spectro_clock(u), "audio_end": hub.audio_latest(u)})
        return {"type": "status", "server_time": time.time(), "units": units, "sounds_rev": sounds.rev}

    @app.websocket("/ws/spectrogram")
    async def spectrogram_ws(ws: WebSocket):
        """Every unit's new columns (binary, spectro.pack) as they are made, after one JSON config message;
        a JSON "source" message when a unit changes between its real and the simulated feed, before its
        new columns; a JSON status every second (the base station's time and each unit's link, clock and newest audio)."""
        await ws.accept()
        w = hub.watch(asyncio.get_running_loop())
        try:
            await ws.send_json({"type": "config", **spectro.config(hub.spectro_history_s), "server_time": time.time()})
            next_status = 0.0
            while True:
                now = time.monotonic()
                if now >= next_status:
                    await ws.send_json(spectro_status())
                    next_status = now + 1.0
                try:
                    msg = await asyncio.wait_for(w.q.get(), timeout=max(0.01, next_status - time.monotonic()))
                except asyncio.TimeoutError:
                    continue
                await (ws.send_text if isinstance(msg, str) else ws.send_bytes)(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.unwatch(w)

    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    ap = argparse.ArgumentParser(prog="tdoa-base", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--units", default=os.environ.get("BASE_UNITS", "1,2,3,4"),
                    help="drifters to show even before they are heard (comma or space separated)")
    ap.add_argument("--out", default=os.environ.get("STREAM_OUT"), help="record everything here (as tdoa-stream-rx --out)")
    ap.add_argument("--wfb-logs", default=os.path.expanduser("~/.cache/drifter/wfb"),
                    help="wfb-rx.sh's per-port logs, for each buoy's radio link statistics")
    ap.add_argument("--stream-port", type=int, default=5600)
    ap.add_argument("--latency", type=float, default=6.0, help="jitter buffer (s), as tdoa-stream-rx")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--version-file", default=os.path.expanduser("~/drifter/VERSION"))
    ap.add_argument("--map-dir", default=os.environ.get("MAP_DIR", os.path.expanduser("~/data/map")),
                    help="the offline base map, from map-setup.sh")
    ap.add_argument("--radio-script", default=os.path.expanduser("~/drifter/wfb-radio.sh"),
                    help="changes this base station's channel (run with sudo)")
    a = ap.parse_args(argv)

    units = [u for u in a.units.replace(",", " ").split() if u]
    hub = Hub(units, a.out, a.wfb_logs, port=a.stream_port, latency_s=a.latency).start()
    radio_cmd = ["sudo", "-n", a.radio_script] if os.path.exists(a.radio_script) else None
    gps = S.GpsdWatcher()  # the base station's GPS HAT, through gpsd (if it is running)
    gps.start()
    hub.rx_gps = gps  # metrics.csv: each buoy's distance from the base station
    app = create_app(hub, a.version_file, radio_cmd, gps=gps, map_dir=a.map_dir)
    try:
        uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    finally:
        hub.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
