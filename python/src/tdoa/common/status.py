"""Health and position summary of a buoy, for the status packets (standard library only).

Every source is optional: on a laptop (tests, --source test) missing tools just leave fields out.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time


def _run(cmd: list[str], timeout: float = 3.0) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def chrony() -> dict | None:
    """Reference, leap status and offsets from `chronyc -c tracking` (CSV form)."""
    out = _run(["chronyc", "-c", "tracking"])
    if not out:
        return None
    f = out.strip().split(",")
    if len(f) < 14:
        return None
    try:
        return {"ref": f[1], "stratum": int(f[2]), "off": float(f[4]), "rms": float(f[6]),
                "ppm": float(f[7]), "leap": f[13], "locked": f[1] == "PPS" and f[13] == "Normal"}
    except ValueError:
        return None


def pi_health() -> dict:
    """Core voltage, throttling flags and SoC temperature (vcgencmd), and load average."""
    out: dict = {}
    if v := _run(["vcgencmd", "measure_volts", "core"]):
        try:
            out["volts"] = float(v.strip().split("=")[1].rstrip("V"))
        except (IndexError, ValueError):
            pass
    if v := _run(["vcgencmd", "get_throttled"]):
        # bits: 0 under-voltage now, 2 throttled now, 16 under-voltage since boot, 18 throttled since boot
        out["throttled"] = v.strip().split("=")[-1]
    if v := _run(["vcgencmd", "measure_temp"]):
        try:
            out["temp"] = float(v.strip().split("=")[1].split("'")[0])
        except (IndexError, ValueError):
            pass
    try:
        out["load"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    return out


def wfb_radio() -> dict | None:
    """Channel and transmit power of the wfb-ng adapter (patched rtl88xxau_wfb driver), if present."""
    iw = shutil.which("iw") or "/usr/sbin/iw"
    try:
        devs = os.listdir("/sys/class/net")
    except OSError:
        return None
    for dev in devs:
        drv = os.path.realpath(f"/sys/class/net/{dev}/device/driver")
        if os.path.basename(drv) != "rtl88xxau_wfb":
            continue
        out = _run([iw, "dev", dev, "info"]) or ""
        radio: dict = {"if": dev}
        for line in out.splitlines():
            w = line.split()
            if w[:1] == ["channel"] and len(w) > 1:
                radio["ch"] = int(w[1])
            elif w[:1] == ["txpower"] and len(w) > 1:
                # the driver reports a forced power index as negative "dBm"; positive = its own default
                v = float(w[1])
                radio["power"] = int(round(-v)) if v < 0 else "default"
            elif w[:1] == ["type"] and len(w) > 1:
                radio["mode"] = w[1]
        radio.update(wfb_link_settings())
        return radio
    return None


def _settings(path: str = "/etc/default/drifter-wfb") -> dict[str, str]:
    out = {}
    try:
        with open(path) as f:
            for line in f:
                k, sep, v = line.partition("=")
                if sep and k.strip().startswith("WFB_"):
                    out[k.strip()] = v.split("#")[0].strip()
    except OSError:
        pass
    return out


def wfb_link_settings() -> dict:
    """FEC and radio coding of the running wfb_tx (via wfb_tx_cmd), else from the settings file."""
    conf = _settings()
    port = conf.get("WFB_CONTROL_PORT", "8000")
    cmd = shutil.which("wfb_tx_cmd") or "/usr/local/bin/wfb_tx_cmd"
    live = {}
    for what in ("get_fec", "get_radio"):
        out = _run([cmd, port, what], timeout=2)
        for line in (out or "").splitlines():
            k, _, v = line.partition("=")
            if v.strip().lstrip("-").isdigit():
                live[k.strip()] = int(v)
    if "k" in live and "mcs_index" in live:
        return {"fec": [live["k"], live["n"]], "mcs": live["mcs_index"], "stbc": live["stbc"], "ldpc": live["ldpc"],
                "live": True}
    try:
        return {"fec": [int(conf.get("WFB_FEC_K", 100)), int(conf.get("WFB_FEC_N", 200))],
                "mcs": int(conf.get("WFB_MCS", 0)), "stbc": int(conf.get("WFB_STBC", 1)),
                "ldpc": int(conf.get("WFB_LDPC", 1)), "live": False}
    except ValueError:
        return {}


def uptime_s() -> float | None:
    try:
        with open("/proc/uptime") as f:
            return round(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def disk_free_gb(path: str) -> float | None:
    try:
        return round(shutil.disk_usage(path).free / 1e9, 2)
    except OSError:
        return None


def _boottime() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def drive_mount(mount_dir: str) -> dict:
    """Is the external drive mounted on mount_dir and readable? state: ok, stale (mounted but its device
    is gone or reading fails: the drive dropped off USB) or missing (nothing mounted there)."""
    mount_dir = os.path.normpath(mount_dir)
    src = (_run(["findmnt", "-no", "SOURCE", mount_dir]) or "").strip()
    if not src:
        return {"state": "missing"}
    # ls in a subprocess with a timeout: reading a dead mount can block
    ok = os.path.exists(src) and _run(["ls", mount_dir], timeout=5) is not None
    return {"state": "ok" if ok else "stale", "dev": src}


def recorder_state(path: str) -> dict | None:
    """What recorder.py (or deploy.sh before it starts) last wrote to its state file, with ages in s."""
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    now = _boottime()
    out = {k: st.get(k) for k in ("store", "writing", "paused", "file", "free_gb", "err") if st.get(k) is not None}
    if isinstance(st.get("boot"), (int, float)):
        out["age"] = round(now - st["boot"], 1)  # > a few s: the recorder is not running
    if isinstance(st.get("last_write"), (int, float)):
        out["wrote"] = round(now - st["last_write"], 1)  # since the last successful write to disk
    return out


def storage(state_file: str | None, mount_dir: str) -> dict | None:
    """Recording health for the status packet: the recorder's state plus the drive's mount."""
    out = recorder_state(state_file) if state_file else None
    out = dict(out or {})
    out["drive"] = drive_mount(mount_dir)["state"]
    return out


# the recorder rewrites its state every second and flushes to disk every second
STATE_STALE_S = 10.0
WRITE_STALE_S = 10.0


def describe_storage(st: dict | None) -> tuple[str, bool]:
    """One-line recording health from a status packet, and whether it is all right.

    Older buoy code sends no "store": then only free space ("disk_gb") is known.
    """
    st = st or {}
    s = st.get("store")
    if not s:
        return (f"{st['disk_gb']:.0f}G" if "disk_gb" in st else "-"), True
    free = f" {s['free_gb']:.0f}G" if s.get("free_gb") is not None else ""
    where = "SD card" if s.get("store") == "sd" else "drive"
    if s.get("age") is not None and s["age"] > STATE_STALE_S:
        why = f" ({s['err']})" if s.get("err") else ""
        return f"NOT RECORDING: recorder stopped {s['age']:.0f}s ago{why}", False
    if s.get("paused") == "starting":
        return f"NOT RECORDING: {s.get('err') or 'starting'}", False
    if s.get("err"):
        return f"NOT RECORDING: {s['err']}", False
    if s.get("paused") == "full":
        return f"NOT RECORDING: {where} full{free}", False
    if s.get("wrote") is not None and s["wrote"] > WRITE_STALE_S:
        return f"NOT RECORDING: no write for {s['wrote']:.0f}s", False
    if s.get("store") == "sd":
        return f"on SD card (drive {s.get('drive', '?')}){free}", False
    if s.get("drive") not in (None, "ok"):
        return f"drive {s['drive']}{free}", False
    return f"drive ok{free}", True


def code_version(path: str) -> str | None:
    """First word of the VERSION file push.sh writes (the git commit)."""
    try:
        with open(path) as f:
            return (f.readline().split() or [None])[0]
    except OSError:
        return None


class GpsdWatcher(threading.Thread):
    """Keeps the latest position fix and satellite counts from gpsd's JSON socket."""

    def __init__(self, host: str = "127.0.0.1", port: int = 2947):
        super().__init__(daemon=True, name="gpsd")
        self.addr = (host, port)
        self.tpv: dict | None = None
        self.sky: dict | None = None
        self.tpv_at = 0.0

    def run(self) -> None:
        while True:
            try:
                with socket.create_connection(self.addr, timeout=10) as s:
                    s.sendall(b'?WATCH={"enable":true,"json":true}\n')
                    for line in s.makefile("r", errors="replace"):
                        if '"class":"TPV"' not in line and '"class":"SKY"' not in line:
                            continue  # gpsd also reports PPS, TOFF, ... every second; skip the parsing
                        try:
                            d = json.loads(line)
                        except ValueError:
                            continue
                        if d.get("class") == "TPV":
                            self.tpv, self.tpv_at = d, time.time()
                        elif d.get("class") == "SKY" and ("uSat" in d or "satellites" in d):
                            self.sky = d
            except OSError:
                pass
            time.sleep(5)

    def summary(self) -> dict | None:
        if self.tpv is None:
            return None
        t = self.tpv
        out = {"mode": t.get("mode", 0), "age": round(time.time() - self.tpv_at, 1)}
        for k in ("lat", "lon"):
            if k in t:
                out[k] = round(t[k], 6)
        if "speed" in t:
            out["speed"] = round(t["speed"], 2)
        if self.sky:
            sats = self.sky.get("satellites") or []
            out["sats"] = [self.sky.get("uSat", sum(1 for s in sats if s.get("used"))),
                           self.sky.get("nSat", len(sats))]
        return out


def snapshot(gpsd: GpsdWatcher | None, data_dir: str, version_file: str, state_file: str | None = None) -> dict:
    """Everything except recorder/stream counters, which the caller adds."""
    out = {"t": round(time.time(), 3), "host": socket.gethostname()}
    for key, value in (("ver", code_version(version_file)), ("up", uptime_s()),
                       ("gps", gpsd.summary() if gpsd else None), ("chrony", chrony()),
                       ("pi", pi_health() or None), ("disk_gb", disk_free_gb(data_dir)),
                       ("store", storage(state_file, data_dir) if state_file else None),
                       ("radio", wfb_radio())):
        if value is not None:
            out[key] = value
    return out
