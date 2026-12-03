"""tdoa-base: the base station's web app (runs on the base station Pi as drifterbase-web.service).

    tdoa-base --units 2,3 --out ~/data/stream --wfb-logs ~/.cache/drifter/wfb --port 80

Receives and records every buoy (replacing tdoa-stream-rx there) and serves, at http://drifterbase.local/:
  /            every buoy's connection status at a glance, and the radio channel
  /unit/<U>    one buoy: details, live audio, settings and restarts
JSON under /api/, live audio as int16 PCM on the websocket /ws/audio/<U>.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..stream import status as S
from . import control
from .hub import Hub

STATIC = Path(__file__).parent / "static"


def base_info(hub: Hub, version_file: str | None) -> dict:
    radio = S.wfb_radio()
    out = {"host": socket.gethostname(), "time": time.time(), "up": S.uptime_s(),
           "version": S.code_version(version_file) if version_file else None,
           "radio": None if radio is None else {k: radio.get(k) for k in ("if", "ch", "power", "mode")},
           "pi": S.pi_health() or None, "port": hub.port}
    if hub.out_dir:
        try:
            out["disk_gb"] = round(shutil.disk_usage(hub.out_dir).free / 1e9, 1)
        except OSError:
            pass
    return out


def create_app(hub: Hub, version_file: str | None = None, radio_cmd: list[str] | None = None,
               watch_reachability: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = [asyncio.create_task(control.watch_reachability(hub))] if watch_reachability else []
        yield
        for t in tasks:
            t.cancel()

    app = FastAPI(title="Drifter base station", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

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

    @app.get("/api/units")
    async def units():
        now = time.time()
        return {"time": now, "units": [hub.summary(u, now) for u in hub.units()]}

    @app.get("/api/units/{unit}")
    async def unit(unit: str):
        return hub.summary(known(unit))

    @app.get("/api/base")
    async def base():
        return await asyncio.to_thread(base_info, hub, version_file)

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

    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    ap = argparse.ArgumentParser(prog="tdoa-base", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--units", default=os.environ.get("BASE_UNITS", "2,3"),
                    help="drifters to show even before they are heard (comma or space separated)")
    ap.add_argument("--out", default=os.environ.get("STREAM_OUT"), help="record everything here (as tdoa-stream-rx --out)")
    ap.add_argument("--wfb-logs", default=os.path.expanduser("~/.cache/drifter/wfb"),
                    help="wfb-rx.sh's per-port logs, for each buoy's radio link statistics")
    ap.add_argument("--stream-port", type=int, default=5600)
    ap.add_argument("--latency", type=float, default=6.0, help="jitter buffer (s), as tdoa-stream-rx")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--version-file", default=os.path.expanduser("~/drifter/VERSION"))
    ap.add_argument("--radio-script", default=os.path.expanduser("~/drifter/wfb-radio.sh"),
                    help="changes this base station's channel (run with sudo)")
    a = ap.parse_args(argv)

    units = [u for u in a.units.replace(",", " ").split() if u]
    hub = Hub(units, a.out, a.wfb_logs, port=a.stream_port, latency_s=a.latency).start()
    radio_cmd = ["sudo", "-n", a.radio_script] if os.path.exists(a.radio_script) else None
    app = create_app(hub, a.version_file, radio_cmd)
    try:
        uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    finally:
        hub.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
