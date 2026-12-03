"""Reading and changing a buoy's settings, and restarting it, from the base station over ssh.

The radio link is one-way (buoys transmit, the base station listens), so this needs the buoy on the
same network as the base station (Wi-Fi). It uses the scripts already on the buoy: wfb-radio.sh for
the radio, tdoa.stream.testcalls for test calls, deploy.env for the recorder's settings (deploy.sh
reads it), and systemctl. The base station's user needs an ssh key the buoys accept (push.sh installs
it) and the buoys' admin user passwordless sudo (as push.sh already requires).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shlex
import socket
import time

from ..stream import testcalls

DRIFTER_USER = os.environ.get("DRIFTER_USER", "admin")
REMOTE_DIR = f"/home/{DRIFTER_USER}/drifter"
PROFILES = {(100, 200): "robust", (50, 100): "balanced", (8, 12): "fast"}
CHANNELS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 36, 40, 44, 48, 149, 153, 157, 161, 165)  # as wfb-radio.sh
ACTIONS = {
    "recording": "sudo -n systemctl restart deploy",
    "stream": "sudo -n systemctl restart stream",
    "radio": "sudo -n systemctl restart wfb-tx",
    "reboot": "sudo -n systemctl reboot",
    "shutdown": "sudo -n systemctl poweroff",
}


def host(unit: str) -> str:
    return f"drifter{unit}.local"


class ControlError(Exception):
    pass


async def ssh(unit: str, command: str, timeout: float = 30.0, input: bytes | None = None) -> str:
    """Run a shell command on the buoy (with `input` on its stdin); its output, or ControlError."""
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
        f"{DRIFTER_USER}@{host(unit)}", command,
        stdin=asyncio.subprocess.DEVNULL if input is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(input), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise ControlError(f"drifter {unit} did not answer within {timeout:.0f} s")
    text = out.decode(errors="replace").strip()
    if proc.returncode == 255:
        raise ControlError(f"cannot reach drifter {unit} over the network: {text.splitlines()[-1] if text else 'ssh failed'}")
    if proc.returncode != 0:
        raise ControlError(text or f"failed (exit {proc.returncode})")
    return text


def _port_open(name: str, port: int = 22, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((name, port), timeout=timeout):
            return True
    except OSError:
        return False


async def reachable(unit: str) -> bool:
    """Is the buoy's ssh port open from here (in a thread: resolving .local names can take a while)?"""
    return await asyncio.to_thread(_port_open, host(unit))


async def watch_reachability(hub, interval: float = 10.0) -> None:
    """Keep hub.reachable up to date for the units it knows."""
    while True:
        units = hub.units()
        results = await asyncio.gather(*(reachable(u) for u in units))
        now = time.time()
        for u, ok in zip(units, results):
            hub.reachable[u] = (ok, now)
        await asyncio.sleep(interval)


# --- settings ------------------------------------------------------------------------

READ_SETTINGS = f"""
cat /etc/default/drifter-wfb 2>/dev/null
echo @@deploy
grep -E '^(ADC_GAIN|PPS_GAIN)=' {REMOTE_DIR}/deploy.sh
cat {REMOTE_DIR}/deploy.env 2>/dev/null
echo @@testcall
cat {REMOTE_DIR}/testcall.json 2>/dev/null
echo
echo @@services
for s in deploy stream wfb-tx; do echo "$s=$(systemctl is-active $s)"; done
"""


def _assignments(text: str) -> dict[str, str]:
    """KEY=value lines (shell style, quotes and trailing comments dropped); later ones win."""
    out = {}
    for line in text.splitlines():
        m = re.match(r'\s*([A-Z_][A-Z0-9_]*)=("([^"]*)"|\'([^\']*)\'|([^\s#]*))', line)
        if m:
            out[m.group(1)] = next(g for g in m.groups()[2:] if g is not None)
    return out


def parse_settings(text: str) -> dict:
    parts = dict.fromkeys(("wfb", "deploy", "testcall", "services"), "")
    key = "wfb"
    for line in text.splitlines():
        if line.startswith("@@"):
            key = line[2:].strip()
            continue
        parts[key] = parts.get(key, "") + line + "\n"
    wfb, dep = _assignments(parts["wfb"]), _assignments(parts["deploy"])

    def num(d, k, default=None):
        try:
            return int(d[k])
        except (KeyError, ValueError):
            return default

    k, n = num(wfb, "WFB_FEC_K", 100), num(wfb, "WFB_FEC_N", 200)
    power = wfb.get("WFB_TXPOWER_INDEX", "20")
    tc = None
    if parts["testcall"].strip():
        try:
            s = testcalls.TestSchedule.from_dict(json.loads(parts["testcall"]))
            tc = {"kind": s.kind, "every": s.period, "level": s.level_db, "freq": s.f0 or None,
                  "describe": s.describe()}
        except (ValueError, TypeError, KeyError):
            tc = {"kind": "?", "describe": "unreadable schedule"}
    services = dict(l.split("=", 1) for l in parts["services"].split() if "=" in l)
    return {
        "channel": num(wfb, "WFB_CHANNEL"),
        "power": int(power) if power.isdigit() else power,
        "fec": [k, n],
        "profile": PROFILES.get((k, n), "custom"),
        "gain": num(dep, "ADC_GAIN"),
        "testcall": tc,
        "services": services,
    }


async def read_settings(unit: str) -> dict:
    return parse_settings(await ssh(unit, READ_SETTINGS))


def _check_int(name: str, v, lo: int, hi: int) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ControlError(f"{name} must be a whole number")
    if not lo <= v <= hi:
        raise ControlError(f"{name} must be {lo}-{hi}")
    return v


def settings_commands(change: dict, now: float | None = None) -> list[tuple[str, str]]:
    """(description, shell command) for each requested change; ControlError if one is invalid."""
    cmds = []
    if change.get("power") is not None:
        p = _check_int("power", change["power"], 1, 63)
        cmds.append((f"radio power {p}", f"sudo -n {REMOTE_DIR}/wfb-radio.sh --power {p}"))
    if change.get("profile") is not None:
        prof = change["profile"]
        if prof not in PROFILES.values():
            raise ControlError(f"profile must be one of {', '.join(PROFILES.values())}")
        cmds.append((f"link profile {prof}", f"sudo -n {REMOTE_DIR}/wfb-radio.sh --profile {prof}"))
    if change.get("gain") is not None:
        g = _check_int("gain", change["gain"], 0, 104)
        f = shlex.quote(f"{REMOTE_DIR}/deploy.env")
        # deploy.sh reads deploy.env; recording restarts (a new dep_NN folder) so every file's log has its gain
        cmds.append((f"hydrophone gain {g} ({g / 2 - 12:+.1f} dB); recording restarted",
                     f"touch {f} && sed -i '/^ADC_GAIN=/d' {f} && echo 'ADC_GAIN=\"{g}\"' >> {f} && "
                     "sudo -n systemctl restart deploy"))
    if "testcall" in change and change["testcall"] is not None:
        tc = change["testcall"]
        py = f"PYTHONPATH={REMOTE_DIR}/py python3 -m tdoa.stream.testcalls"
        if tc in ("off", {}) or (isinstance(tc, dict) and tc.get("kind") in (None, "off")):
            cmds.append(("test calls off", f"{py} --clear"))
        else:
            if not isinstance(tc, dict) or tc.get("kind") not in testcalls.KINDS:
                raise ControlError(f"test call kind must be off or one of {', '.join(testcalls.KINDS)}")
            every = _check_int("test call period", tc.get("every", 10), 1, 3600)
            longest = math.ceil(testcalls.DEFAULTS[tc["kind"]][0])  # the call must end before the next one
            if every < longest:
                raise ControlError(f"test call period must be at least {longest} s for a {tc['kind']} "
                                   f"(it lasts {testcalls.DEFAULTS[tc['kind']][0]:g} s)")
            level = _check_int("test call level", tc.get("level", -20), -60, 0)
            # start on a whole multiple of the period, so every buoy given the same period calls together
            now = time.time() if now is None else now
            start = math.ceil((now + 5) / every) * every
            freq = f" --freq {_check_int('test call frequency', tc['freq'], 10, 4000)}" if tc.get("freq") else ""
            cmds.append((f"test calls: {tc['kind']} every {every} s at {level} dBFS",
                         f"{py} {tc['kind']} --at {start} --every {every} --level {level}{freq}"))
    return cmds


async def apply_settings(unit: str, change: dict) -> list[str]:
    done = []
    for what, cmd in settings_commands(change):
        try:
            await ssh(unit, cmd, timeout=60)
        except ControlError as e:
            raise ControlError(f"{what}: {e}" + (f" (already done: {'; '.join(done)})" if done else ""))
        done.append(what)
    return done


async def action(unit: str, what: str) -> str:
    if what not in ACTIONS:
        raise ControlError(f"unknown action {what!r}")
    try:
        await ssh(unit, ACTIONS[what], timeout=30)
    except ControlError as e:
        # reboot and shutdown cut the connection as they go
        if what not in ("reboot", "shutdown") or "did not answer" in str(e):
            raise
    return {"recording": "recording restarted (a new dep_NN folder)", "stream": "stream restarted",
            "radio": "radio transmitter restarted", "reboot": "rebooting (back in about a minute)",
            "shutdown": "shutting down: unplug once its green LED has stopped flashing"}[what]


async def set_channel(units: list[str], channel, base_cmd: list[str]) -> list[str]:
    """Move every buoy, then the base station, to a new channel. All buoys must be reachable first:
    one left behind would be cut off (the link is one-way, so it could not be told afterwards)."""
    ch = int(channel) if str(channel).isdigit() else None
    if ch not in CHANNELS:
        raise ControlError(f"channel must be one of {', '.join(map(str, CHANNELS))}")
    ok = await asyncio.gather(*(reachable(u) for u in units))
    missing = [u for u, r in zip(units, ok) if not r]
    if missing:
        raise ControlError(f"not changing the channel: cannot reach drifter {', '.join(missing)} over the network")
    done = []
    for u in units:
        await ssh(u, f"sudo -n {REMOTE_DIR}/wfb-radio.sh --channel {ch}", timeout=60)
        done.append(f"drifter {u}")
    proc = await asyncio.create_subprocess_exec(*base_cmd, "--channel", str(ch), stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        raise ControlError(f"base station: {out.decode(errors='replace').strip()} (moved: {', '.join(done)})")
    done.append("base station")
    return done
