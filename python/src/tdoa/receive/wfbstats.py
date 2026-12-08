"""Run wfb_rx (the boat side of the wfb-ng radio link) and collect its link statistics.

wfb_rx prints, once a second, one RX_ANT line per antenna (signal strength and SNR of the frames it
heard, and their MCS) and a PKT line (frames in, error-correction recovered / lost packets, and the
raw on-air loss of block fragments); a SESSION line whenever the transmitter's FEC block size (k/n)
is announced. LinkSecond sums one such report. Standard library only.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field

PKT_FIELDS = ("frames", "bytes", "dec_err", "session", "data", "uniq", "fec_recovered", "lost", "bad",
              "out", "out_bytes", "frags", "frags_lost")


@dataclass
class LinkSecond:
    t: float = 0.0                 # laptop time of the report
    frames: int = 0                # radio frames received
    dec_err: int = 0               # failed decryption (wrong key / foreign link)
    fec_recovered: int = 0         # packets rebuilt by error correction
    lost: int = 0                  # packets lost even after error correction
    bad: int = 0
    out: int = 0                   # packets forwarded to tdoa-stream-rx
    frags: int = 0                 # block fragments the link should have delivered ...
    frags_lost: int = 0            # ... and how many never arrived (raw on-air loss)
    rssi: tuple[int, int, int] | None = None   # (min, avg, max) dBm, best antenna
    snr: tuple[int, int, int] | None = None    # (min, avg, max) dB, best antenna
    antennas: dict = field(default_factory=dict)  # antenna id -> (count, rssi avg, snr avg)
    mcs: int | None = None         # modulation/coding index of the frames heard
    fec: tuple[int, int] | None = None  # (k, n) the transmitter currently uses

    @property
    def raw_loss(self) -> float | None:
        """Fraction of fragments lost on air, before error correction."""
        return self.frags_lost / self.frags if self.frags else None


def parse_line(line: str) -> tuple[str, int, dict] | None:
    """('ant' | 'pkt', timestamp, fields) for a wfb_rx statistics line, else None."""
    p = line.rstrip("\n").split("\t")
    try:
        if len(p) >= 3 and p[1] == "SESSION":
            epoch, fec_type, k, n = (int(x) for x in p[2].split(":"))
            return "session", int(p[0]), {"epoch": epoch, "fec_type": fec_type, "k": k, "n": n}
        if len(p) >= 5 and p[1] == "RX_ANT":
            freq, mcs, bw = (int(x) for x in p[2].split(":"))
            v = [int(x) for x in p[4].split(":")]
            return "ant", int(p[0]), {"freq": freq, "mcs": mcs, "bw": bw, "ant": p[3], "count": v[0],
                                      "rssi": tuple(v[1:4]), "snr": tuple(v[4:7])}
        if len(p) >= 3 and p[1] == "PKT":
            v = [int(x) for x in p[2].split(":")]
            return "pkt", int(p[0]), dict(zip(PKT_FIELDS, v))
    except ValueError:
        return None
    return None


def find_adapter() -> str | None:
    """Name of the network interface on the patched rtl88xxau_wfb driver, if plugged in."""
    try:
        devs = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return None
    for d in devs:
        if os.path.basename(os.path.realpath(f"/sys/class/net/{d}/device/driver")) == "rtl88xxau_wfb":
            return d
    return None


class WfbReceiver:
    """wfb_rx for one radio port as a child process, forwarding to 127.0.0.1:dest_port."""

    def __init__(self, key: str, radio_port: int, iface: str | None = None, dest_port: int = 5600,
                 binary: str = "wfb_rx", history: int = 3600, block_timeout_ms: int = 6000):
        # block_timeout_ms: how long to wait to repair a block; must cover the transmitter's block length
        self.cmd = [binary, "-K", key, "-p", str(radio_port), "-c", "127.0.0.1", "-u", str(dest_port),
                    "-T", str(block_timeout_ms)]
        self.fec: tuple[int, int] | None = None
        self.iface = iface
        self.seconds: deque[LinkSecond] = deque(maxlen=history)
        self.lines: deque[str] = deque(maxlen=50)  # recent non-statistics output, for error messages
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._ant: dict = {}

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        iface = self.iface or find_adapter()
        if iface is None:
            raise RuntimeError("no wfb-ng adapter (rtl88xxau_wfb) is plugged in")
        if not os.path.exists(self.cmd[2]):
            raise RuntimeError(f"no ground key at {self.cmd[2]}")
        self.proc = subprocess.Popen(self.cmd + [iface], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True, name="wfb_rx").start()

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    def feed(self, line: str, now: float | None = None) -> LinkSecond | None:
        """Process one output line; returns the LinkSecond a PKT line completes."""
        r = parse_line(line)
        if r is None:
            if line.strip():
                self.lines.append(line.rstrip())
            return None
        kind, _, f = r
        if kind == "session":
            self.fec = (f["k"], f["n"])
            return None
        if kind == "ant":
            self._ant[f["ant"]] = f
            return None
        s = LinkSecond(now if now is not None else time.time(),
                       **{k: f[k] for k in ("frames", "dec_err", "fec_recovered", "lost", "bad", "out", "frags", "frags_lost")})
        if self._ant:
            best = max(self._ant.values(), key=lambda a: a["rssi"][1])
            s.rssi, s.snr = best["rssi"], best["snr"]
            s.antennas = {a: (v["count"], v["rssi"][1], v["snr"][1]) for a, v in self._ant.items()}
            s.mcs = best["mcs"]
        s.fec = self.fec
        self._ant = {}
        with self._lock:
            self.seconds.append(s)
        return s

    def since(self, t: float) -> list[LinkSecond]:
        with self._lock:
            return [s for s in self.seconds if s.t > t]

    def _read(self) -> None:
        proc = self.proc
        for line in proc.stdout:
            self.feed(line)
