"""Wi-Fi networks through NetworkManager (nmcli): list, add, remove, mirror a list, and the base hotspot.

A self-contained script (standard library only), run as root on the base station or on a buoy:

    echo '{"cmd": "list"}' | sudo python3 wifi_nm.py

tdoa.base.wifi sends this file's source over ssh (sudo -n python3 -c <source>) with the command as JSON
on stdin, so the buoys need nothing installed and passwords never appear on a command line it builds.
Prints one JSON object: the result, or {"error": ...}.

Commands:
  list {secrets}                  saved client networks, the hotspot, wlan0's state, networks in range
  add {ssid, psk, key_mgmt, priority}   add or update a network (by SSID: an existing profile is kept)
  remove {ssid}                   forget a network
  mirror {networks, backup}       make the saved client networks exactly `networks` (buoys), then run
                                  the `backup` script (net-backup.sh) if given and present
  hotspot {ssid, psk}             create or update the base station's hotspot profile

Only WPA personal (wpa-psk, sae) and open networks are managed; enterprise (802.1X) profiles and
access-point profiles are listed as unmanaged and never changed or removed by mirror.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

IFACE = "wlan0"
HOTSPOT = "drifterbase-hotspot"
MANAGED = ("wpa-psk", "sae", "")   # key-mgmt values handled here ("" = open)


class NmError(Exception):
    pass


def nmcli(*args: str) -> str:
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise NmError((r.stderr or r.stdout).strip() or f"nmcli {args[0]} failed")
    return r.stdout


def split_terse(line: str) -> list[str]:
    """Fields of an nmcli terse line (':' separated, '\\:' and '\\\\' escaped)."""
    out, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
            continue
        if c == ":":
            out.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur)
    return out


def check_psk(psk, key_mgmt: str = "wpa-psk") -> None:
    if psk in (None, "") and key_mgmt == "":
        return
    if not isinstance(psk, str) or not 8 <= len(psk) <= 63:
        raise NmError("password must be 8-63 characters (or empty for an open network)")


# --- reading -----------------------------------------------------------------------------

def keyed(text: str) -> dict[str, str]:
    """nmcli -t -e no -f ... output for one object: 'key:value' lines (a setting it lacks is left out;
    list values come as key[1], key[2], ...)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        k, sep, v = line.partition(":")
        if sep:
            base = k.split("[")[0]
            out[base] = f"{out[base]} | {v}" if base in out and "[" in k else v
    return out


FIELDS = ("connection.id", "802-11-wireless.ssid", "802-11-wireless.mode", "802-11-wireless-security.key-mgmt",
          "connection.autoconnect-priority")


def profiles(run=nmcli, secrets: bool = False) -> list[dict]:
    """Every Wi-Fi profile: name, uuid, ssid, mode, key_mgmt, priority, managed, active (and psk)."""
    active = set()
    for line in run("-t", "-f", "UUID,DEVICE", "connection", "show", "--active").splitlines():
        f = split_terse(line)
        if len(f) == 2 and f[1]:
            active.add(f[0])
    out = []
    for line in run("-t", "-f", "UUID,TYPE", "connection", "show").splitlines():
        f = split_terse(line)
        if len(f) != 2 or f[1] != "802-11-wireless":
            continue
        uuid = f[0]
        v = keyed(run("-e", "no", "-t", "-f", ",".join(FIELDS), "connection", "show", uuid))
        name, ssid, mode, km, prio = (v.get(k, "") for k in FIELDS)
        mode = mode or "infrastructure"
        p = {"name": name, "uuid": uuid, "ssid": ssid, "mode": mode, "key_mgmt": km,
             "priority": int(prio) if prio.lstrip("-").isdigit() else 0,
             "managed": mode == "infrastructure" and km in MANAGED, "active": uuid in active}
        if secrets and km in ("wpa-psk", "sae"):
            p["psk"] = run("-s", "-e", "no", "-g", "802-11-wireless-security.psk", "connection", "show", uuid).rstrip("\n")
        out.append(p)
    return out


def device(run=nmcli) -> dict:
    try:
        v = keyed(run("-e", "no", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS", "device", "show", IFACE))
    except NmError as e:
        return {"iface": IFACE, "state": "missing", "error": str(e)}
    st = v.get("GENERAL.STATE", "")
    return {"iface": IFACE, "state": st.split("(")[-1].rstrip(")") if "(" in st else st,
            "connection": v.get("GENERAL.CONNECTION") or None,
            "ip": [a.split("/")[0] for a in v.get("IP4.ADDRESS", "").split(" | ") if a] or None}


def in_range(run=nmcli) -> list[dict]:
    seen: dict[str, dict] = {}
    try:
        text = run("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", IFACE, "--rescan", "no")
    except NmError:
        return []
    for line in text.splitlines():
        f = split_terse(line)
        if len(f) != 3 or not f[0]:
            continue
        sig = int(f[1]) if f[1].isdigit() else 0
        if f[0] not in seen or sig > seen[f[0]]["signal"]:
            seen[f[0]] = {"ssid": f[0], "signal": sig, "security": f[2] or "open"}
    return sorted(seen.values(), key=lambda n: -n["signal"])


def stations() -> int:
    for iw in ("iw", "/usr/sbin/iw"):
        try:
            r = subprocess.run([iw, "dev", IFACE, "station", "dump"], capture_output=True, text=True, timeout=10)
            return sum(1 for l in r.stdout.splitlines() if l.startswith("Station "))
        except (OSError, subprocess.TimeoutExpired):
            continue
    return 0


def cmd_list(req: dict, run=nmcli) -> dict:
    ps = profiles(run, secrets=bool(req.get("secrets")))
    hs = next((p for p in ps if p["name"] == HOTSPOT), None)
    if hs is None:
        hs = next((p for p in ps if p["mode"] == "ap"), None)
    dev = device(run)
    return {"networks": [p for p in ps if p["mode"] != "ap"],
            "hotspot": None if hs is None else {"ssid": hs["ssid"], "psk": hs.get("psk"), "active": hs["active"],
                                                "name": hs["name"]},
            "device": dev, "in_range": in_range(run),
            "clients": stations() if hs and hs["active"] else 0}


def same_psk(a, b, ssid: str) -> bool:
    """Same WPA key? A profile may hold the 64-hex-digit key derived from the password (Raspberry Pi
    Imager writes it that way) rather than the password itself."""
    if a == b:
        return True
    import hashlib
    for raw, other in ((a, b), (b, a)):
        if isinstance(raw, str) and len(raw) == 64 and isinstance(other, str) and 8 <= len(other) <= 63:
            if hashlib.pbkdf2_hmac("sha1", other.encode(), ssid.encode(), 4096, 32).hex() == raw.lower():
                return True
    return False


# --- changing ------------------------------------------------------------------------------

def _security_args(km: str, psk) -> list[str]:
    return [] if km == "" else ["wifi-sec.key-mgmt", km, "wifi-sec.psk", psk]


def add(net: dict, existing: list[dict] | None = None, run=nmcli) -> str | None:
    """Add or update one network; what changed, or None."""
    ssid = net.get("ssid")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32:
        raise NmError("network name must be 1-32 bytes")
    psk = net.get("psk") or ""
    km = net.get("key_mgmt")
    km = ("wpa-psk" if psk else "") if km is None else km
    if km not in MANAGED:
        raise NmError(f"unsupported security {km!r}")
    check_psk(psk, km)
    prio = int(net.get("priority", 0))
    existing = profiles(run, secrets=True) if existing is None else existing
    same = [p for p in existing if p["ssid"] == ssid and p["mode"] == "infrastructure"]
    if any(not p["managed"] for p in same):
        raise NmError(f"{ssid} uses enterprise security: change it on the Pi itself")
    if not same:
        run("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", ssid, "ssid", ssid,
            "connection.autoconnect", "yes", "connection.autoconnect-priority", str(prio), *_security_args(km, psk))
        return f"added {ssid}"
    p, extra = same[0], same[1:]
    for q in extra:  # one profile per network
        run("connection", "delete", "uuid", q["uuid"])
    if (p["key_mgmt"] == "") != (km == ""):  # open <-> secured: replace the profile
        run("connection", "delete", "uuid", p["uuid"])
        run("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", ssid, "ssid", ssid,
            "connection.autoconnect", "yes", "connection.autoconnect-priority", str(prio), *_security_args(km, psk))
        return f"replaced {ssid}"
    mods = []
    if p["priority"] != prio:
        mods += ["connection.autoconnect-priority", str(prio)]
    if km and (not same_psk(p.get("psk"), psk, ssid) or p["key_mgmt"] != km):
        mods += ["wifi-sec.key-mgmt", km, "wifi-sec.psk", psk]
    if not mods:
        return f"removed duplicate profiles of {ssid}" if extra else None
    run("connection", "modify", "uuid", p["uuid"], "connection.autoconnect", "yes", *mods)
    return f"updated {ssid}"


def remove(ssid: str, existing: list[dict] | None = None, run=nmcli) -> str | None:
    existing = profiles(run) if existing is None else existing
    gone = [p for p in existing if p["ssid"] == ssid and p["mode"] == "infrastructure" and p["managed"]]
    for p in gone:
        run("connection", "delete", "uuid", p["uuid"])
    return f"removed {ssid}" if gone else None


def mirror(networks: list[dict], backup: str | None = None, run=nmcli) -> list[str]:
    if not networks:
        raise NmError("refusing to remove every network")
    existing = profiles(run, secrets=True)
    wanted = {n["ssid"] for n in networks}
    changed = []
    for n in networks:
        c = add(n, existing, run)
        if c:
            changed.append(c)
    for p in existing:
        if p["managed"] and p["mode"] == "infrastructure" and p["ssid"] not in wanted:
            run("connection", "delete", "uuid", p["uuid"])
            changed.append(f"removed {p['ssid']}")
    if changed and backup and os.access(backup, os.X_OK):
        subprocess.run([backup], capture_output=True, timeout=60)
    return changed


def hotspot(ssid: str, psk: str, run=nmcli) -> str:
    if not isinstance(ssid, str) or not ssid or len(ssid.encode()) > 32:
        raise NmError("hotspot name must be 1-32 bytes")
    check_psk(psk)
    ps = profiles(run)
    hs = next((p for p in ps if p["name"] == HOTSPOT), None)
    if any(p["ssid"] == ssid and p["mode"] == "infrastructure" for p in ps):
        raise NmError(f"{ssid} is also a saved network; choose another hotspot name")
    # WPA2-AES only, without management frame protection: the Pi's brcmfmac access point needs this
    settings = ["802-11-wireless.ssid", ssid, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", psk,
                "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp", "wifi-sec.pmf", "disable"]
    if hs is None:
        run("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", HOTSPOT, "ssid", ssid,
            "connection.autoconnect", "no", "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "802-11-wireless.channel", "6", "ipv4.method", "shared", "ipv6.method", "disabled", *settings)
        return f"made hotspot {ssid}"
    run("connection", "modify", "uuid", hs["uuid"], *settings)
    if hs["active"]:
        run("connection", "up", "uuid", hs["uuid"])
    return f"hotspot {ssid} updated"


def handle(req: dict, run=nmcli) -> dict:
    cmd = req.get("cmd")
    if cmd == "list":
        return cmd_list(req, run)
    if cmd == "add":
        return {"changed": [c for c in [add(req, None, run)] if c]}
    if cmd == "remove":
        return {"changed": [c for c in [remove(req.get("ssid"), None, run)] if c]}
    if cmd == "mirror":
        return {"changed": mirror(req.get("networks") or [], req.get("backup"), run)}
    if cmd == "hotspot":
        return {"changed": [hotspot(req.get("ssid"), req.get("psk"), run)]}
    raise NmError(f"unknown command {cmd!r}")


def main() -> int:
    try:
        out = handle(json.loads(sys.stdin.read() or "{}"))
    except (NmError, ValueError, TypeError, subprocess.TimeoutExpired) as e:
        out = {"error": str(e)}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
