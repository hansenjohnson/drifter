"""The base station's Wi-Fi networks, and keeping the buoys' networks the same.

The base station's saved networks (NetworkManager) are the list: the settings page adds and removes them
here, and every buoy is made to hold exactly that list, plus the base station's own hotspot at the
lowest priority, so a buoy joins the hotspot only when none of the others is in range. The buoys never
make a network of their own. Buoys that are off or out of reach are synced once they are reachable again.

The work is done by wifi_nm.py, as root: locally with sudo, on a buoy over ssh (control.ssh).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import time
from pathlib import Path

from . import control

SOURCE = (Path(__file__).parent / "wifi_nm.py").read_text()
HOTSPOT_PRIORITY = -10      # on the buoys: the base hotspot only when nothing else is in range
NET_BACKUP = f"{control.REMOTE_DIR}/net-backup.sh"   # backs up the buoy's profiles against power cuts
RETRY_FILE = "/run/drifterbase-wifi-retry"            # wifi-fallback.sh: leave the hotspot now


class WifiError(Exception):
    pass


def _result(text: str) -> dict:
    try:
        out = json.loads(text.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise WifiError(text.strip() or "no answer")
    if "error" in out:
        raise WifiError(out["error"])
    return out


async def run_local(cmd: dict, timeout: float = 60.0) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "sudo", "-n", "python3", "-c", SOURCE, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(cmd).encode()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise WifiError("NetworkManager did not answer")
    return _result(out.decode(errors="replace"))


async def run_remote(unit: str, cmd: dict, timeout: float = 90.0) -> dict:
    try:
        text = await control.ssh(unit, f"sudo -n python3 -c {shlex.quote(SOURCE)}", timeout,
                                 input=json.dumps(cmd).encode())
    except control.ControlError as e:
        raise WifiError(str(e))
    return _result(text)


async def retry_now() -> None:
    proc = await asyncio.create_subprocess_exec("sudo", "-n", "touch", RETRY_FILE)
    if await proc.wait() != 0:
        raise WifiError("could not ask the Wi-Fi fallback to retry")


def desired(state: dict) -> list[dict]:
    """The buoys' networks, from the base station's `list` with secrets."""
    nets = [{"ssid": n["ssid"], "psk": n.get("psk") or "", "key_mgmt": n["key_mgmt"],
             "priority": max(n["priority"], HOTSPOT_PRIORITY + 1)}
            for n in state["networks"] if n["managed"] and n["mode"] == "infrastructure"]
    hs = state.get("hotspot")
    if hs and hs.get("psk") and all(n["ssid"] != hs["ssid"] for n in nets):
        nets.append({"ssid": hs["ssid"], "psk": hs["psk"], "key_mgmt": "wpa-psk", "priority": HOTSPOT_PRIORITY})
    return sorted(nets, key=lambda n: (-n["priority"], n["ssid"]))


def fingerprint(nets: list[dict]) -> str:
    return hashlib.sha256(json.dumps(nets, sort_keys=True).encode()).hexdigest()


def public(state: dict) -> dict:
    """The base station's state for the page: no saved passwords except the hotspot's (needed to join it)."""
    nets = [{k: v for k, v in n.items() if k != "psk"} for n in state["networks"]]
    return {**state, "networks": nets}


class WifiSync:
    def __init__(self, hub, local=run_local, remote=run_remote):
        self.hub = hub
        self.local, self.remote = local, remote
        self.status: dict[str, dict] = {}   # unit -> {fp, t, ok, changed, error}
        self._lock = asyncio.Lock()

    async def state(self, secrets: bool = False) -> dict:
        return await self.local({"cmd": "list", "secrets": secrets})

    async def sync_unit(self, unit: str, nets: list[dict], fp: str) -> dict:
        try:
            r = await self.remote(unit, {"cmd": "mirror", "networks": nets, "backup": NET_BACKUP})
            st = {"fp": fp, "t": time.time(), "ok": True, "changed": r.get("changed", []), "error": None}
        except WifiError as e:
            st = {**self.status.get(unit, {}), "t": time.time(), "ok": False, "error": str(e)}
        self.status[unit] = st
        return st

    async def sync_all(self, force: bool = False) -> dict[str, dict]:
        """Sync every reachable buoy whose networks are out of date (all of them with force)."""
        async with self._lock:
            nets = desired(await self.state(secrets=True))
            if not nets:
                raise WifiError("the base station has no networks to give the drifters")
            fp = fingerprint(nets)
            todo = [u for u in self.hub.units()
                    if (self.hub.reachable.get(u) or (False,))[0]
                    and (force or self.status.get(u, {}).get("fp") != fp or not self.status[u].get("ok"))]
            await asyncio.gather(*(self.sync_unit(u, nets, fp) for u in todo))
            return {u: self.status[u] for u in todo}

    def unit_status(self, fp: str | None) -> dict[str, dict]:
        out = {}
        for u in self.hub.units():
            st = self.status.get(u)
            reach = (self.hub.reachable.get(u) or (None,))[0]
            if st and st.get("ok") and st.get("fp") == fp:
                state = "synced"
            elif st and not st.get("ok") and reach:
                state = "error"
            else:
                state = "waiting" if reach is False else "pending"
            out[u] = {"state": state, "t": st.get("t") if st else None, "error": st.get("error") if st else None,
                      "changed": st.get("changed") if st else None, "reachable": reach}
        return out

    async def loop(self, interval: float = 30.0) -> None:
        await asyncio.sleep(15)   # let watch_reachability find the buoys first
        while True:
            try:
                await self.sync_all()
            except WifiError:
                pass
            await asyncio.sleep(interval)
