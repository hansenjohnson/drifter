"""Survey how busy each Wi-Fi channel is, with the laptop's wfb-ng adapter (monitor mode).

    sudo python3 python/src/tdoa/receive/survey.py                     # the wfb channels, 1 s each
    sudo python3 python/src/tdoa/receive/survey.py --channels 1,6,11 --dwell 3

Hops the adapter across the channels, listens on each for --dwell seconds and counts the 802.11 frames
it decodes: how many, from how many transmitters, which networks beacon there and how strongly, and the
airtime they take (each frame's length at its data rate, plus its preamble). That airtime is a lower
bound on how busy the channel is: it misses what the adapter can't decode and anything that isn't
Wi-Fi (Bluetooth, other radios). wfb-ng frames (transmitter address 57:42:..., the radio port in the
last byte) are counted apart: they are the buoys, not interference. On 2.4 GHz neighbouring channels
overlap, so a network on channel 3 also shows on 1 and 6. The driver gives no signal strength for
2.4 GHz frames at the old 1-11 Mbit/s (CCK) rates, which most beacons use (only for OFDM frames:
hal/phydm/phydm_phystatus.c), so many 2.4 GHz networks show no strength; their airtime still counts.

Measures at the laptop, which is what matters for the one-way link (the boat receives). Afterwards the
adapter goes back to the channel it was on; meanwhile the link is off its channel and the buoys' audio
drops out. Needs root (channel changes and raw capture). Standard library only and no tdoa imports, so
it runs as root straight from this file (the field test GUI's Survey button does that).
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

# as radio/wfb-radio.sh --channel: US, no radar detection needed
CHANNELS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 36, 40, 44, 48, 149, 153, 157, 161, 165)
ETH_P_ALL = 3
WFB_PREFIX = b"\x57\x42"  # wfb-ng's transmitter address: 57:42 + channel id (link id << 8 | radio port)

# radiotap fields, in bit order: bit -> (alignment, size)
RT_FIELDS = {0: (8, 8), 1: (1, 1), 2: (1, 1), 3: (2, 4), 4: (1, 2), 5: (1, 1), 6: (1, 1), 7: (2, 2),
             8: (2, 2), 9: (2, 2), 10: (1, 1), 11: (1, 1), 12: (1, 1), 13: (1, 1), 14: (2, 2), 15: (2, 2),
             16: (1, 1), 17: (1, 1), 18: (4, 8), 19: (1, 3), 20: (4, 8), 21: (2, 12), 22: (8, 12), 23: (2, 12),
             24: (2, 12), 25: (2, 6), 26: (1, 1), 27: (2, 4)}
RT_NS_RADIOTAP, RT_NS_VENDOR, RT_EXT = 1 << 29, 1 << 30, 1 << 31
RT_FLAG_SHORTPRE, RT_FLAG_FCS, RT_FLAG_BADFCS = 0x02, 0x10, 0x40
HT20_MBPS = (6.5, 13, 19.5, 26, 39, 52, 58.5, 65)               # per stream, long guard interval
VHT20_MBPS = (6.5, 13, 19.5, 26, 39, 52, 58.5, 65, 78, 86.7)    # per stream


def channel_mhz(ch: int) -> int:
    return 2484 if ch == 14 else 2407 + 5 * ch if ch < 14 else 5000 + 5 * ch


def parse_radiotap(pkt: bytes) -> tuple[int, dict] | None:
    """(header length, fields) of a radiotap header: flags, rate (Mbit/s), signal (dBm), mcs, vht.

    The RTL8812AU driver gives the signal per antenna, each in a radiotap namespace of its own after
    the main one; signal is then the strongest antenna's (as wfb_rx reports)."""
    if len(pkt) < 8 or pkt[0] != 0:
        return None
    hlen = struct.unpack_from("<H", pkt, 2)[0]
    if hlen < 8 or hlen > len(pkt):
        return None
    words, off = [], 4
    while True:
        if off + 4 > hlen:
            return None
        words.append(struct.unpack_from("<I", pkt, off)[0])
        off += 4
        if not words[-1] & RT_EXT:
            break
    info: dict = {"flags": 0, "rate": None, "signal": None, "mcs": None, "vht": None}
    antennas: list[int] = []
    for i, word in enumerate(words):
        # a word starts a new radiotap namespace (bits from 0 again) if it is the first or the previous one
        # said so; anything else (vendor data, bits 32+ of a namespace) we can't size, and comes last
        if i and not words[i - 1] & RT_NS_RADIOTAP:
            break
        for bit in range(29):
            if not word & (1 << bit):
                continue
            if bit not in RT_FIELDS:
                break
            align, size = RT_FIELDS[bit]
            off = (off + align - 1) // align * align
            if off + size > hlen:
                break
            if i == 0 and bit == 1:
                info["flags"] = pkt[off]
            elif i == 0 and bit == 2:
                info["rate"] = pkt[off] / 2 or None          # 500 kbit/s units
            elif bit == 5:
                v = struct.unpack_from("b", pkt, off)[0]
                if i == 0:
                    info["signal"] = v
                elif v != 0:                                  # 0: that antenna wasn't measured
                    antennas.append(v)
            elif i == 0 and bit == 19:
                info["mcs"] = tuple(pkt[off:off + 3])         # known, flags, index
            elif i == 0 and bit == 21:
                _, flags, bw = struct.unpack_from("<HBB", pkt, off)
                info["vht"] = (flags, bw, pkt[off + 4])       # flags, bandwidth code, user 0's mcs/nss
            off += size
        else:
            continue
        break  # a field we can't size: stop
    if antennas:
        info["signal"] = max(antennas) if info["signal"] is None else info["signal"]
    return hlen, info


def airtime_us(nbytes: int, info: dict) -> float:
    """Time on air of a frame of nbytes (802.11 header to FCS) at the rate in its radiotap fields."""
    if info.get("mcs"):
        _, flags, idx = info["mcs"]
        rate = HT20_MBPS[idx % 8] * (idx // 8 + 1) * (2.077 if flags & 3 == 1 else 1) * (10 / 9 if flags & 4 else 1)
        return 36 + nbytes * 8 / rate
    if info.get("vht"):
        flags, bw, mcs_nss = info["vht"]
        mcs, nss = mcs_nss >> 4, max(1, mcs_nss & 0xF)
        scale = 1 if bw == 0 else 2.077 if bw <= 3 else 4.5 if bw <= 10 else 9.0
        rate = VHT20_MBPS[min(mcs, 9)] * nss * scale * (10 / 9 if flags & 4 else 1)
        return 40 + nbytes * 8 / rate
    rate = info.get("rate") or 6.0
    if rate in (1.0, 2.0, 5.5, 11.0):  # DSSS / CCK: long or short preamble
        return (96 if info["flags"] & RT_FLAG_SHORTPRE else 192) + nbytes * 8 / rate
    return 20 + nbytes * 8 / rate      # OFDM


def mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def parse_80211(frame: bytes) -> dict | None:
    """type, subtype, transmitter (addr2, if the frame has one), and bssid / ssid of beacons."""
    if len(frame) < 10:
        return None
    fc = frame[0]
    ftype, sub = (fc >> 2) & 3, fc >> 4
    out: dict = {"type": ftype, "subtype": sub, "addr2": None}
    if ftype == 1 and sub in (12, 13):  # CTS, ACK: receiver address only
        return out
    if len(frame) >= 16:
        out["addr2"] = frame[10:16]
    if ftype == 0 and sub in (5, 8) and len(frame) >= 36:  # probe response, beacon
        out["bssid"] = frame[16:22]
        i, ssid = 36, None
        while i + 2 <= len(frame):
            eid, n = frame[i], frame[i + 1]
            if eid == 0:
                raw = frame[i + 2:i + 2 + n]
                ssid = raw.decode("utf-8", "replace") if raw.strip(b"\0") else ""
                break
            i += 2 + n
        out["ssid"] = ssid
    return out


class ChannelStats:
    """What was heard on one channel."""

    def __init__(self, ch: int):
        self.ch = ch
        self.frames = self.bad = 0
        self.airtime = 0.0                     # µs, others' frames (and frames too damaged to read)
        self.tx: set[bytes] = set()
        self.rssi: list[int] = []
        self.nets: dict[bytes, list] = {}      # bssid -> [ssid, strongest dBm]
        self.wfb = 0
        self.wfb_airtime = 0.0
        self.wfb_ports: set[int] = set()
        self.wfb_rssi: list[int] = []

    def add(self, pkt: bytes) -> None:
        r = parse_radiotap(pkt)
        if r is None:
            return
        hlen, info = r
        frame = pkt[hlen:]
        air = airtime_us(len(frame) + (0 if info["flags"] & RT_FLAG_FCS else 4), info)
        f = None if info["flags"] & RT_FLAG_BADFCS else parse_80211(frame)
        if f is None:
            self.bad += 1
            self.airtime += air
            return
        a2, sig = f["addr2"], info["signal"]
        if a2 and a2[:2] == WFB_PREFIX:
            self.wfb += 1
            self.wfb_airtime += air
            self.wfb_ports.add(a2[5])
            if sig is not None:
                self.wfb_rssi.append(sig)
            return
        self.frames += 1
        self.airtime += air
        if sig is not None:
            self.rssi.append(sig)
        if a2:
            self.tx.add(a2)
        if "bssid" in f:
            net = self.nets.setdefault(f["bssid"], [f["ssid"], sig])
            if f["ssid"] and not net[0]:
                net[0] = f["ssid"]
            if sig is not None and (net[1] is None or sig > net[1]):
                net[1] = sig

    def result(self, dwell: float) -> dict:
        med = lambda v: sorted(v)[len(v) // 2] if v else None
        nets = sorted(({"ssid": s if s is not None else "?", "bssid": mac(b), "rssi": r} for b, (s, r) in self.nets.items()),
                      key=lambda n: -999 if n["rssi"] is None else -n["rssi"])
        return {"ch": self.ch, "mhz": channel_mhz(self.ch), "dwell": round(dwell, 2),
                "frames": self.frames, "bad": self.bad, "transmitters": len(self.tx),
                "busy_pct": round(100 * self.airtime / (dwell * 1e6), 2) if dwell > 0 else None,
                "rssi_max": max(self.rssi) if self.rssi else None, "rssi_median": med(self.rssi),
                "networks": nets,
                "wfb": {"frames": self.wfb, "ports": sorted(self.wfb_ports), "rssi_median": med(self.wfb_rssi),
                        "busy_pct": round(100 * self.wfb_airtime / (dwell * 1e6), 2) if dwell > 0 else None}}


def find_adapter() -> str | None:
    """The interface on the patched rtl88xxau_wfb driver (as tdoa.receive.wfbstats.find_adapter)."""
    try:
        devs = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return None
    for d in devs:
        if os.path.basename(os.path.realpath(f"/sys/class/net/{d}/device/driver")) == "rtl88xxau_wfb":
            return d
    return None


IW = shutil.which("iw") or "/usr/sbin/iw"


def iw_info(iface: str) -> str:
    return subprocess.run([IW, "dev", iface, "info"], capture_output=True, text=True, timeout=5).stdout


def current_channel(iface: str) -> int | None:
    for line in iw_info(iface).splitlines():
        w = line.split()
        if w[:1] == ["channel"] and len(w) > 1 and w[1].isdigit():
            return int(w[1])
    return None


def set_channel(iface: str, ch: int) -> None:
    r = subprocess.run([IW, "dev", iface, "set", "channel", str(ch), "HT20"], capture_output=True, text=True, timeout=5)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"iw failed ({r.returncode})")


def table_row(r: dict) -> str:
    if "error" in r:
        return f"{r['ch']:>4} {channel_mhz(r['ch']):>5}  {r['error']}"
    nets = ", ".join(f"{n['ssid'] or '(hidden)'} {n['rssi']}" for n in r["networks"][:3])
    more = f" +{len(r['networks']) - 3}" if len(r["networks"]) > 3 else ""
    w = r["wfb"]
    ours = f"  [wfb port {','.join(map(str, w['ports']))}: {w['frames']} frames, {w['rssi_median']} dBm]" if w["frames"] else ""
    strongest = f"{r['rssi_max']} dBm" if r["rssi_max"] is not None else "-"
    return (f"{r['ch']:>4} {r['mhz']:>5} {r['busy_pct']:>6.1f}% {r['frames'] / r['dwell']:>8.0f} {r['transmitters']:>5}"
            f" {strongest:>9}  {nets}{more}{ours}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="survey.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iface", help="default: the adapter on the rtl88xxau_wfb driver")
    ap.add_argument("--channels", default=",".join(map(str, CHANNELS)), help="comma separated (default: %(default)s)")
    ap.add_argument("--dwell", type=float, default=1.0, help="seconds on each channel (default 1)")
    ap.add_argument("--json", action="store_true", help="one JSON object per line (for the field test GUI)")
    ap.add_argument("--stop-on-eof", action="store_true", help="stop (and retune back) when stdin closes")
    a = ap.parse_args(argv)
    try:
        channels = [int(c) for c in a.channels.split(",") if c.strip()]
    except ValueError:
        ap.error("--channels must be numbers, e.g. 1,6,11")
    if not 0.1 <= a.dwell <= 60:
        ap.error("--dwell must be 0.1-60 s")
    out = lambda obj: print(json.dumps(obj), flush=True)
    fail = lambda msg: (out({"error": msg}) if a.json else print(msg, file=sys.stderr)) or 1
    if os.geteuid() != 0:
        return fail("needs root (channel changes and raw capture): run it with sudo")
    iface = a.iface or find_adapter()
    if not iface:
        return fail("no wfb-ng adapter (rtl88xxau_wfb) is plugged in")
    if "type monitor" not in iw_info(iface):
        return fail(f"{iface} is not in monitor mode (sudo wfb-setup.sh)")
    home = current_channel(iface)

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if a.stop_on_eof:
        threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()

    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    s.bind((iface, 0))
    s.setblocking(False)

    def drain(st: ChannelStats | None) -> None:
        while True:
            try:
                pkt = s.recv(65535)
            except BlockingIOError:
                return
            if st:
                st.add(pkt)

    if a.json:
        out({"start": {"iface": iface, "channel": home, "channels": channels, "dwell": a.dwell}})
    else:
        print(f"{iface}: {len(channels)} channels, {a.dwell:g} s each (was on {home})\n"
              f"{'ch':>4} {'MHz':>5} {'busy':>7} {'frames/s':>8} {'tx':>5} {'strongest':>9}  networks (dBm)")
    try:
        for ch in channels:
            if stop.is_set():
                break
            try:
                set_channel(iface, ch)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                r = {"ch": ch, "mhz": channel_mhz(ch), "error": str(e)}
            else:
                time.sleep(0.05)
                drain(None)  # frames from the last channel
                st = ChannelStats(ch)
                t0 = time.monotonic()
                while not stop.is_set() and (left := t0 + a.dwell - time.monotonic()) > 0:
                    if select.select([s], [], [], min(left, 0.2))[0]:
                        drain(st)
                r = st.result(time.monotonic() - t0)
            out(r) if a.json else print(table_row(r), flush=True)
    finally:
        s.close()
        restored = None
        if home is not None:
            try:
                set_channel(iface, home)
                restored = current_channel(iface)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                print(f"could not retune {iface} to {home}: {e}", file=sys.stderr)
        done = {"done": {"restored": restored, "stopped": stop.is_set()}}
        out(done) if a.json else print(f"back on {restored}" if restored == home else f"NOT back on {home} (now {restored})")
    return 0 if restored == home else 1


if __name__ == "__main__":
    raise SystemExit(main())
