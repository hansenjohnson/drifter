"""Field test of the buoy -> boat radio link: live spectrogram, link diagnostics and buoy health.

    uv run --extra gui tdoa-fieldtest                 # drifter3 on radio port 3
    uv run --extra gui tdoa-fieldtest --host drifter2 --port 2
    uv run --extra gui tdoa-fieldtest --rfd /dev/rfd900    # and the 900 MHz link (RFD900x) beside it

Starts wfb_rx itself (src/install-wfb.sh --boat must have been run) and receives the stream with
tdoa.stream.rx. Shows signal strength, SNR, on-air and residual packet loss, error correction,
latency, the buoy's core voltage / throttling / temperature, GPS and PPS lock, and its radio
settings, each second; Record saves a per-second CSV of all of it plus the audio and status.
Distance to the buoy (and signal strength against it) is measured from the laptop's GPS if gpsd has
a fix, else from a fixed reference: --ref LAT,LON, typed in, or the buoy's position at the start.

Test calls and link settings are changed over ssh (tdoa-testcall, src/wfb-radio.sh), which needs
an IP connection to the buoy: shore Wi-Fi or a hotspot both join. The radio link is one-way. The
channel (2.4 or 5 GHz band) is changed on both ends: the buoy over ssh first, then the laptop's
adapter (as root: sudo, or pkexec asks for the password). "Survey channels" shows how busy each
channel is at the laptop (tdoa/stream/survey.py; the link drops out while it runs).

With --rfd the 900 MHz link runs alongside (src/install-rfd.sh, push.sh --rfd): the window runs the
bridge to the laptop's RFD900x itself (tdoa.stream.rfd) and receives the buoy's second, slower stream
on --rfd-udp-port. Its own boxes show the modems' signal and noise at both ends, radio errors, the
bridge's framing errors and lost datagrams, and the buoy's queue (datagrams dropped because the link
can't keep up), with its audio's packets, loss and latency; the plots overlay it on the Wi-Fi link's.
Its settings (air speed, power) are changed over the 900 MHz link itself (AT/RT commands), not ssh.
With both links, each has its own spectrogram, side by side, and a panel compares them over the last
minute; a checkbox beside "Start link" turns either one off during a test, and "Listen to" picks
which one Listen plays. --no-wfb: the 900 MHz link alone.
"""

from __future__ import annotations

import argparse
import csv
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget)

from ..stream import testcalls
from ..stream.rfd import Bridge, parse_ati5, rssi_dbm, set_commands
from ..stream.rx import DEFAULT_PLAY_CMD, Player, Receiver, UnitRecorder
from ..stream.status import GpsdWatcher
from ..stream.testcalls import distance_m
from ..stream.wfbstats import WfbReceiver, find_adapter
from .surveyview import SurveyWindow

REPO = Path(__file__).resolve().parents[4]
THROTTLE_BITS = {0: "UNDER-VOLTAGE now", 1: "frequency capped now", 2: "THROTTLED now", 3: "soft temp limit now",
                 16: "under-voltage since boot", 17: "freq capped since boot", 18: "throttled since boot",
                 19: "soft temp limit since boot"}
METRICS_FIELDS = ["time", "dt", "frames", "frags", "frags_lost", "raw_loss_pct", "fec_recovered", "lost_after_fec",
                  "dec_err", "rssi", "rssi_min", "rssi_max", "snr", "snr_min", "snr_max", "pkts", "lost",
                  "stream_loss_pct", "late", "latency_ms", "test_pkts", "fec_k", "fec_n", "mcs", "core_volts",
                  "throttled", "temp", "tx_power", "channel", "rx_channel",
                  "buoy_lat", "buoy_lon", "laptop_lat", "laptop_lon", "ref_lat", "ref_lon", "distance_m",
                  # the 900 MHz link (--rfd): the laptop's modem's RADIO_STATUS (rssi, noise: here; rem*: at the
                  # buoy), radio errors and corrections, the bridge's serial bytes and losses, the buoy's queue,
                  # and its audio stream
                  "rfd_rssi", "rfd_noise", "rfd_remrssi", "rfd_remnoise", "rfd_txbuf", "rfd_rxerrors", "rfd_fixed",
                  "rfd_bytes", "rfd_crc_err", "rfd_incomplete", "rfd_missing", "rfd_buoy_txbuf", "rfd_buoy_drops",
                  "rfd_buoy_queue", "rfd_pkts", "rfd_lost", "rfd_stream_loss_pct", "rfd_late", "rfd_latency_ms",
                  "rfd_rate"]
# air speeds offered (kbit/s; SiK S2): faster carries more audio, slower reaches further
RFD_AIR_SPEEDS = (64, 125, 224)  # S2 values SiK 3.57 accepts on the RFD900UX2 (also 12, too slow for audio)
# wfb channels offered in the window (wfb-radio.sh --channel accepts a few more); US, no radar detection
CHANNELS = (1, 6, 11, 149, 153, 157, 161, 165)
LINK_NAMES = {"wfb": "Wi-Fi", "rfd": "900 MHz"}
COLORS = {"ok": "#2e7d32", "warn": "#ef6c00", "bad": "#c62828", "dim": "#757575"}


def rx_block_timeout_ms(path: str = "/etc/default/drifter-wfb") -> int:
    """WFB_RX_BLOCK_TIMEOUT_MS from the radio settings (install-wfb.sh), default 6000."""
    try:
        for line in open(path):
            if line.startswith("WFB_RX_BLOCK_TIMEOUT_MS="):
                return int(line.split("=", 1)[1].split("#")[0])
    except (OSError, ValueError):
        pass
    return 6000


def channel_mhz(ch: int) -> int:
    """Centre frequency of a Wi-Fi channel number."""
    return 2484 if ch == 14 else 2407 + 5 * ch if ch < 14 else 5000 + 5 * ch


def channel_label(ch) -> str:
    """'165 (5.825 GHz)'; anything not a channel number as it is."""
    return f"{ch} ({channel_mhz(ch) / 1000:.3f} GHz)" if isinstance(ch, int) else str(ch)


def band(ch: int) -> str:
    return "2.4 GHz" if ch <= 14 else "5 GHz"


def iw_channel(info: str) -> int | None:
    """Channel number from `iw dev IF info` output."""
    for line in info.splitlines():
        w = line.split()
        if w[:1] == ["channel"] and len(w) > 1 and w[1].isdigit():
            return int(w[1])
    return None


def iface_channel(iface: str | None) -> int | None:
    """The channel a network interface is tuned to (no root needed), None if unknown."""
    if not iface:
        return None
    try:
        r = subprocess.run([shutil.which("iw") or "/usr/sbin/iw", "dev", iface, "info"],
                           capture_output=True, text=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return None
    return iw_channel(r.stdout)


def as_root(argv: list[str]) -> list[str]:
    """argv run as root: through sudo if it needs no password, else pkexec (asks for it in a window)."""
    try:
        if subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5).returncode == 0:
            return ["sudo", "-n", *argv]
    except (OSError, subprocess.SubprocessError):
        pass
    return ["pkexec", *argv]


def radio_text(r: dict) -> str:
    """One line for the buoy's reported radio settings."""
    out = f"channel {channel_label(r.get('ch', '?'))}, power {r.get('power', '?')}"
    if "fec" in r:
        k, n = r["fec"]
        out += (f"; FEC {k}/{n}, MCS {r.get('mcs', '?')}, STBC {'on' if r.get('stbc') else 'off'}, "
                f"LDPC {'on' if r.get('ldpc') else 'off'}" + ("" if r.get("live", True) else " (from settings)"))
    return out


def rfd_settings_text(transcript: str) -> str:
    """'buoy: air_speed 224, ...; laptop: ...' from the RTI5 / ATI5 replies of Bridge.at."""
    remote, _, local = transcript.partition("ATI5:")
    out = []
    for name, part in (("buoy", remote), ("laptop", local)):
        r = parse_ati5(part)
        keys = ("AIR_SPEED", "TXPOWER", "NETID", "MAVLINK", "SERIAL_SPEED", "RTSCTS", "MAX_WINDOW", "RSSI_IN_DBM")
        out.append(f"{name}: " + (", ".join(f"{k.lower()} {r[k][1]}" for k in keys if k in r) if r else "no answer"))
    return "; ".join(out)


def link_summary(rows: list[dict], prefix: str = "") -> dict:
    """Loss (%), packets/s, median latency (ms), latest signal (dBm) and margin over noise (dB) of one
    link across these per-second rows of metrics. prefix: "" for Wi-Fi, "rfd_" for 900 MHz."""
    def last(key: str):
        return next((r[key] for r in reversed(rows) if r.get(key) is not None), None)

    pkts = sum(r.get(prefix + "pkts") or 0 for r in rows)
    lost = sum(r.get(prefix + "lost") or 0 for r in rows)
    span = sum(r.get("dt") or 0 for r in rows)
    lat = sorted(r[prefix + "latency_ms"] for r in rows if r.get(prefix + "latency_ms") is not None)
    signal, snr, noise = last(prefix + "rssi"), last(prefix + "snr"), last(prefix + "noise")
    margin = snr if snr is not None else None if signal is None or noise is None else signal - noise
    return {"loss": 100 * lost / (pkts + lost) if pkts + lost else None, "rate": pkts / span if span else None,
            "latency": lat[len(lat) // 2] if lat else None, "signal": signal, "margin": margin}


def u16_delta(new: int, old: int | None) -> int | None:
    """Increase of a 16-bit counter that wraps (RADIO_STATUS rxerrors, fixed)."""
    return None if old is None else (new - old) & 0xFFFF


class StreamStats:
    """Per-update packets, loss, late packets and latency of one stream, from its Receiver's counters."""

    def __init__(self):
        self.prev = None
        self.hist: deque[tuple[float, int]] = deque(maxlen=8)  # (dt, packets) of recent updates

    def update(self, stats, dt: float) -> dict | None:
        if stats is None:
            return None
        p = self.prev
        rec = stats.received - (p.received if p else 0)
        lost = stats.lost - (p.lost if p else 0)
        late = stats.late - (p.late if p else 0)
        loss = 100 * lost / (rec + lost) if (rec + lost) else None
        lat = sorted(stats.latency[-max(1, rec):]) if stats.latency and rec else []
        self.prev = stats
        # averaged over 8 s: with big FEC blocks the audio comes in bursts (wfb_tx holds it while it
        # paces out recovery packets), so a single second can be empty on a healthy link
        self.hist.append((dt, rec))
        span = sum(d for d, _ in self.hist)
        return {"pkts": rec, "lost": lost, "late": late, "stream_loss_pct": loss,
                "latency_ms": 1e3 * lat[len(lat) // 2] if lat else None,
                "test_pkts": stats.test - (p.test if p else 0),
                "rate": sum(n for _, n in self.hist) / span if span else 0.0, "span": span}


def metrics_path(d: Path) -> Path:
    """d/metrics.csv, or a new metrics-<time>.csv if that one has other columns (an older version's)."""
    path = d / "metrics.csv"
    try:
        with open(path) as f:
            head = f.readline().strip()
    except OSError:
        return path
    return path if head in ("", ",".join(METRICS_FIELDS)) else d / f"metrics-{datetime.now():%H%M%S}.csv"


def parse_latlon(text: str) -> tuple[float, float] | None:
    """(lat, lon) from 'lat, lon' (comma or space separated), None if blank or invalid."""
    try:
        lat, lon = (float(v) for v in text.replace(",", " ").split())
    except ValueError:
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def throttle_text(flags: str | None) -> tuple[str, str]:
    """(description, colour key) of vcgencmd get_throttled flags such as '0x50000'."""
    if not flags:
        return "-", "dim"
    v = int(flags, 16)
    if v == 0:
        return "ok (0x0)", "ok"
    names = [n for b, n in THROTTLE_BITS.items() if v & (1 << b)]
    return f"{flags}: " + ", ".join(names), "bad" if v & 0xF else "warn"


class Waterfall:
    """Rolling spectrogram of the last `span` seconds; columns of dropped audio stay black."""

    def __init__(self, span: float = 30.0, nfft: int = 1024, hop: int = 256):
        self.span, self.nfft, self.hop = span, nfft, hop
        self.win = np.hanning(nfft)
        self.fs = None
        self.buf = np.zeros(0)
        self.valid = np.zeros(0, bool)
        self.cols: np.ndarray | None = None  # (n_cols, n_bins) dB, NaN = dropout

    def push(self, x: np.ndarray, valid: bool, fs: float) -> None:
        if self.fs is None or abs(fs - self.fs) > 1:
            self.fs = fs
            n_cols = int(self.span * fs / self.hop)
            self.cols = np.full((n_cols, self.nfft // 2 + 1), np.nan)
        self.buf = np.concatenate([self.buf, x])
        self.valid = np.concatenate([self.valid, np.full(x.size, valid)])
        new = []
        while self.buf.size >= self.nfft:
            frame, ok = self.buf[:self.nfft], self.valid[:self.nfft].mean() > 0.5
            spec = 20 * np.log10(np.abs(np.fft.rfft(frame * self.win)) + 1e-9) if ok else np.full(self.nfft // 2 + 1, np.nan)
            new.append(spec)
            self.buf, self.valid = self.buf[self.hop:], self.valid[self.hop:]
        if new:
            k = min(len(new), self.cols.shape[0])
            self.cols = np.concatenate([self.cols[k:], np.array(new[-k:])])

    def image(self, fmax: float, contrast: float) -> tuple[np.ndarray, float] | None:
        """(freq x time image in 0..contrast dB above the median level, top frequency).

        One overall median, not one per frequency, so steady tones stay visible."""
        if self.cols is None:
            return None
        n = min(int(fmax / (self.fs / self.nfft)) + 1, self.nfft // 2 + 1)  # a slow stream stops at its Nyquist
        s = self.cols[:, :n]
        if np.all(np.isnan(s)):
            return np.zeros((n, s.shape[0])), n * self.fs / self.nfft
        img = np.nan_to_num(s - np.nanmedian(s), nan=-1e3).T
        return np.clip(img, 0, contrast), n * self.fs / self.nfft


class Playout:
    """Hands received blocks on at a steady pace, `delay` seconds after their audio was captured.

    With big FEC blocks the audio arrives in bursts (wfb_tx holds it ~2 s while it paces out a block's
    recovery packets), so the spectrogram and the speaker would freeze and jump; held back by a bit
    more than that, they scroll and play smoothly. delay 0 = pass blocks on as they arrive."""

    def __init__(self, delay: float = 3.0):
        self.delay = delay
        self.q: deque = deque()

    def put(self, b) -> None:
        self.q.append(b)

    def due(self, b) -> float:
        end = b.t_first + b.samples.size / b.fs if b.t_first > 0 else b.arrival
        # by GPS time, so blocks come out as evenly as they were captured; never later than delay after
        # arrival, so a laptop clock behind GPS time can't hold them back
        return min(end, b.arrival) + self.delay

    def get(self, now: float) -> list:
        out = []
        while self.q and (self.delay <= 0 or self.due(self.q[0]) <= now):
            out.append(self.q.popleft())
        return out


class Runner(QObject):
    """Runs commands one after another in a thread, stopping at the first that fails, and reports their output.

    A step is an argv or (label, argv); argv may be a function returning one (called in the thread)."""
    done = Signal(str, str)  # tag, text

    def run(self, tag: str, *steps) -> None:
        def go():
            outs = []
            for step in steps:
                label, argv = step if isinstance(step, tuple) else ("", step)
                try:
                    r = subprocess.run(argv() if callable(argv) else argv, capture_output=True, text=True, timeout=120)
                    ok = r.returncode == 0
                    out = (r.stdout + r.stderr).strip() or ("ok" if ok else f"failed ({r.returncode})")
                except (OSError, subprocess.SubprocessError) as e:
                    ok, out = False, f"failed: {e}"
                outs.append(f"{label}: {out}" if label else out)
                if not ok:
                    break
            self.done.emit(tag, "\n".join(outs))
        threading.Thread(target=go, daemon=True).start()

    def call(self, tag: str, fn) -> None:
        """Run fn() (returning text) in a thread and report it the same way."""
        def go():
            try:
                out = fn()
            except Exception as e:  # reported in the window, not raised in a thread
                out = f"failed: {e}"
            self.done.emit(tag, out)
        threading.Thread(target=go, daemon=True).start()


def series_plot(title: str, units: str) -> pg.PlotWidget:
    w = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem(utcOffset=0)})
    w.setTitle(title, size="9pt")
    w.setLabel("left", units)
    w.showGrid(x=True, y=True, alpha=0.25)
    w.addLegend(offset=(5, 5), labelTextSize="8pt")
    w.setMouseEnabled(x=False, y=True)
    return w


class FieldTest(QMainWindow):
    def __init__(self, host: str, radio_port: int, unit: str, udp_port: int, key: str, ref: str = "",
                 rfd: str | None = None, rfd_udp_port: int = 5610, rfd_baud: int = 230400, wfb: bool = True,
                 rfd_latency: float = 2.0):
        super().__init__()
        self.setWindowTitle(f"Drifter field test: {host}" + (f" (radio port {radio_port})" if wfb else "")
                            + (" + 900 MHz" if rfd and wfb else " (900 MHz)" if rfd else ""))
        self.host, self.radio_port, self.unit, self.key = host, radio_port, unit, key
        # wait up to 6 s for a missing packet (wfb-ng repairs ~4 s FEC blocks); in-order packets pass at once
        self.rx = Receiver(udp_port, "127.0.0.1", latency_s=6.0)
        self.rx.start()
        self.wfb = WfbReceiver(key, radio_port, dest_port=udp_port, block_timeout_ms=rx_block_timeout_ms()) \
            if wfb else None
        # the 900 MHz link: our bridge to the laptop's modem, forwarding to its own receiver. No FEC
        # blocks to wait for: a missing packet is lost unless the radio's own retries bring it soon
        self.rfd = Bridge(rfd, rfd_baud, forward=("127.0.0.1", rfd_udp_port)) if rfd else None
        self.rfd_rx = Receiver(rfd_udp_port, "127.0.0.1", latency_s=rfd_latency).start() if rfd else None
        self.rfd_error = ""
        self.rfd_radio_prev: dict | None = None
        self.streams = {"wfb": StreamStats(), "rfd": StreamStats()}
        self.links = [k for k, on in (("wfb", wfb), ("rfd", rfd)) if on] or ["wfb"]
        self.source = self.links[0]   # what Listen plays
        self.rfd_recorder: UnitRecorder | None = None
        self.packet_s_rfd: float | None = None
        self.fs_rfd: float | None = None   # the 900 MHz stream's sample rate
        self.laptop_gps = GpsdWatcher()  # only if the laptop runs gpsd with a GPS
        self.laptop_gps.start()
        self.waterfalls = {k: Waterfall() for k in self.links}
        self.playouts = {k: Playout() for k in self.links}
        self.player: Player | None = None
        self.recorder: UnitRecorder | None = None
        self.metrics_f = self.metrics_w = self.status_f = None
        self.rows: deque[dict] = deque(maxlen=3600)
        self.packet_s: float | None = None  # audio per packet (stream_tx --frame-ms), from the stream
        self.buoy_pos: tuple[float, float] | None = None
        self.last_tick = time.time()
        self.link_error = ""
        self.rx_channel = iface_channel(find_adapter())  # the laptop's adapter; re-read every few seconds
        self.ticks = 0
        self.survey_w: SurveyWindow | None = None
        self.runner = Runner()
        self.runner.done.connect(self._command_done)

        # --- top bar
        self.link_b = QPushButton("Start link")
        self.link_b.clicked.connect(self.toggle_link)
        self.link_state = QLabel()
        self.record = QCheckBox("Record")
        self.record.setToolTip("Save per-second metrics (CSV), the received audio and the status packets")
        self.record.toggled.connect(self.toggle_record)
        self.out_dir = QLineEdit(str(Path.home() / "Documents" / f"{datetime.now():%Y-%m-%d}-fieldtest"))
        browse = QPushButton("…")
        browse.clicked.connect(lambda: self.out_dir.setText(QFileDialog.getExistingDirectory(self, "Save to") or self.out_dir.text()))
        self.listen = QCheckBox("Listen")
        self.listen.toggled.connect(self.toggle_listen)
        self.window_s = QComboBox()
        for label, s in (("2 min", 120), ("5 min", 300), ("15 min", 900), ("60 min", 3600)):
            self.window_s.addItem(label, s)
        self.window_s.setCurrentIndex(1)
        self.link_checks: dict[str, QCheckBox] = {}
        if len(self.links) == 2:
            for k in self.links:
                c = self.link_checks[k] = QCheckBox(LINK_NAMES[k])
                c.setToolTip(f"Run the {LINK_NAMES[k]} link; untick it to test the other one alone")
                c.toggled.connect(lambda on, key=k: self.set_link(key, on))
        top = QHBoxLayout()
        for w in (self.link_b, *self.link_checks.values(), self.link_state, QLabel("   "), self.record, self.out_dir,
                  browse, self.listen, QLabel("Plots:"), self.window_s):
            top.addWidget(w)
        top.setStretch(top.indexOf(self.out_dir), 1)  # the save folder takes the spare width

        # --- left: readouts and controls
        self.labels: dict[str, QLabel] = {}

        def box(title: str, keys: list[tuple[str, str]]) -> QGroupBox:
            g = QGroupBox(title)
            f = QFormLayout(g)
            f.setVerticalSpacing(1)
            f.setContentsMargins(6, 4, 6, 4)
            for k, label in keys:
                lab = QLabel("-")
                lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
                lab.setWordWrap(True)
                self.labels[k] = lab
                f.addRow(label, lab)
            return g

        left = QVBoxLayout()
        if len(self.links) == 2:
            cmp_box = QGroupBox("Wi-Fi vs 900 MHz (last 60 s)")
            cg = QGridLayout(cmp_box)
            cg.setContentsMargins(6, 4, 6, 4)
            cg.setVerticalSpacing(1)
            for col, k in enumerate(self.links, 1):
                cg.addWidget(QLabel(f"<b>{LINK_NAMES[k]}</b>"), 0, col)
            for i, (field_, title) in enumerate((("loss", "Packet loss"), ("rate", "Packets/s"), ("latency", "Latency"),
                                                 ("signal", "Signal"), ("margin", "Margin")), 1):
                cg.addWidget(QLabel(title), i, 0)
                for col, k in enumerate(self.links, 1):
                    self.labels[f"cmp_{k}_{field_}"] = lab = QLabel("-")
                    cg.addWidget(lab, i, col)
            left.addWidget(cmp_box)
        left.addWidget(box("Wi-Fi link (wfb_rx)", [("rssi", "Signal"), ("snr", "SNR"), ("frames", "Frames"),
                                                   ("block", "FEC block"), ("raw", "On-air loss"),
                                                   ("fec", "FEC recovered"), ("lostfec", "Lost after FEC")]))
        left.addWidget(box("Audio stream (Wi-Fi)",
                           [("pkts", "Packets"), ("loss", "Loss"), ("late", "Too late"),
                            ("latency", "Latency"), ("test", "Test call"), ("statusage", "Last status")]))
        if rfd:
            left.addWidget(box(f"900 MHz link (RFD900x, {rfd})",
                               [("rfd_rssi", "Signal"), ("rfd_rem", "At the buoy"), ("rfd_err", "Radio errors"),
                                ("rfd_serial", "Bridge"), ("rfd_buoy", "Buoy queue")]))
            left.addWidget(box("Audio stream (900 MHz)", [("rfd_pkts", "Packets"), ("rfd_loss", "Loss"),
                                                          ("rfd_late", "Too late"), ("rfd_latency", "Latency")]))
        left.addWidget(box("Buoy power", [("volts", "Core voltage"), ("throttled", "Power flags"),
                                          ("temp", "Temperature"), ("load", "CPU load"), ("disk", "Disk free"),
                                          ("rec", "Recorder")]))
        gps_box = box("Buoy GPS, clock and radio", [("fix", "Fix"), ("pos", "Position"), ("dist", "Distance"),
                                                     ("sync", "Clock"), ("radio", "Wi-Fi radio")])
        self.ref = QLineEdit(ref)
        self.ref.setPlaceholderText("lat, lon (blank: the laptop's GPS)")
        self.ref.setToolTip("Where distance is measured from when the laptop has no GPS fix")
        here = QPushButton("Buoy is here")
        here.setToolTip("Use the buoy's current position as the reference (start the range test next to it)")
        here.clicked.connect(lambda: self.buoy_pos and self.ref.setText(f"{self.buoy_pos[0]:.6f}, {self.buoy_pos[1]:.6f}"))
        rl = QHBoxLayout()
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.ref, 1)
        rl.addWidget(here)
        gps_box.layout().addRow("Reference", rl)
        left.addWidget(gps_box)

        tc = QGroupBox("Test calls (over ssh)")
        tg = QGridLayout(tc)
        self.tc_kind = QComboBox()
        self.tc_kind.addItems(testcalls.KINDS)
        self.tc_kind.setCurrentText("tone")
        self.tc_freq = QDoubleSpinBox(decimals=0, minimum=0, maximum=4000, value=600, suffix=" Hz")
        self.tc_freq.setToolTip("Tone frequency or sweep start; 0 = the kind's default")
        self.tc_dur = QDoubleSpinBox(decimals=2, minimum=0, maximum=30, value=0.3, suffix=" s")
        self.tc_every = QDoubleSpinBox(decimals=1, minimum=0, maximum=3600, value=1, suffix=" s")
        self.tc_every.setToolTip("Repeat period; 0 = once")
        self.tc_level = QDoubleSpinBox(decimals=0, minimum=-90, maximum=0, value=-20, suffix=" dBFS")
        self.tc_kind.currentTextChanged.connect(self._kind_changed)
        start, stop = QPushButton("Start"), QPushButton("Stop")
        start.clicked.connect(self.start_testcall)
        stop.clicked.connect(lambda: self._testcall(["--clear"]))
        tg.setContentsMargins(6, 4, 6, 4)
        tg.setVerticalSpacing(3)
        for i, (lab, w) in enumerate((("Kind", self.tc_kind), ("Freq", self.tc_freq), ("Length", self.tc_dur),
                                      ("Every", self.tc_every), ("Level", self.tc_level))):
            tg.addWidget(QLabel(lab), i // 2, 2 * (i % 2))
            tg.addWidget(w, i // 2, 2 * (i % 2) + 1)
        buttons = QHBoxLayout()
        buttons.addWidget(start)
        buttons.addWidget(stop)
        tg.addLayout(buttons, 2, 2, 1, 2)
        left.addWidget(tc)

        pw = QGroupBox("Wi-Fi link settings (buoy over ssh)")
        pg_ = QGridLayout(pw)
        pg_.setContentsMargins(6, 4, 6, 4)
        pg_.setVerticalSpacing(3)
        self.power = QSpinBox(minimum=1, maximum=63, value=20)
        self.power.setToolTip("Driver power index 1-63 (63 = max, ~0.5 dB/step, not calibrated in dBm). "
                              "Stay within FCC limits in the field.")
        self.power_default = QCheckBox("driver default")
        apply_b = QPushButton("Set")
        apply_b.clicked.connect(self.set_power)
        self.profile = QComboBox()
        for name, tip in (("robust", "FEC 100/200: rides through ~2 s dropouts; MCS 0, STBC, LDPC"),
                          ("balanced", "FEC 50/100: ~1 s dropouts; MCS 0, STBC, LDPC"),
                          ("fast", "FEC 8/12: ~0.1 s dropouts, least latency; MCS 1")):
            self.profile.addItem(name)
            self.profile.setItemData(self.profile.count() - 1, tip, Qt.ToolTipRole)
        profile_b = QPushButton("Set")
        profile_b.clicked.connect(self.set_profile)
        self.channel = QComboBox()
        for ch in CHANNELS:
            self.channel.addItem(f"{band(ch)}: {channel_label(ch)}", ch)
        if self.rx_channel in CHANNELS:
            self.channel.setCurrentIndex(CHANNELS.index(self.rx_channel))
        self.channel.setToolTip(
            "Retunes both ends: the buoy over ssh first (the radio link is one-way), then this laptop's adapter "
            "(as root: you may be asked for your password). Both are saved, so they stay on it after a reboot.\n"
            "On 2.4 GHz, keep away from the channel of the Wi-Fi or hotspot used for ssh. Without ssh: "
            "sudo src/wfb-radio.sh --channel N on each end.")
        channel_b = QPushButton("Set")
        channel_b.clicked.connect(self.set_channel)
        for col, w in enumerate((QLabel("Power"), self.power, self.power_default, apply_b)):
            pg_.addWidget(w, 0, col)
        pg_.addWidget(QLabel("Profile"), 1, 0)
        pg_.addWidget(self.profile, 1, 1, 1, 2)
        pg_.addWidget(profile_b, 1, 3)
        pg_.addWidget(QLabel("Channel"), 2, 0)
        pg_.addWidget(self.channel, 2, 1, 1, 2)
        pg_.addWidget(channel_b, 2, 3)
        survey_b = QPushButton("Survey channels…")
        survey_b.setToolTip("How busy each Wi-Fi channel is here, at the laptop (the receiving end): hops this laptop's "
                            "adapter over the channels for ~20 s, so the link drops out meanwhile. Needs your password.")
        survey_b.clicked.connect(self.open_survey)
        pg_.addWidget(survey_b, 3, 1, 1, 3)
        left.addWidget(pw)
        if rfd:
            rw = QGroupBox("900 MHz settings (over the 900 MHz link)")
            rg = QGridLayout(rw)
            rg.setContentsMargins(6, 4, 6, 4)
            rg.setVerticalSpacing(3)
            self.rfd_air = QComboBox()
            for v in RFD_AIR_SPEEDS:
                self.rfd_air.addItem(f"{v} kbit/s", v)
            self.rfd_air.setCurrentIndex(RFD_AIR_SPEEDS.index(64))  # the ADPCM stream fits; the longest range
            self.rfd_air.setToolTip("Air data rate (S2), the same on both modems; slower rates reach further. The "
                                    "5-bit ADPCM stream (4410 Hz, 160 ms packets) needs ~3.6 kB/s, which fits 64 kbit/s (~5 kB/s); "
                                    "uncompressed 4410 Hz (~11 kB/s) needs 224.")
            self.rfd_power = QSpinBox(minimum=1, maximum=30, value=20, suffix=" dBm")
            self.rfd_power.setToolTip("Transmit power (S4), set on both modems; 30 dBm (1 W) is the FCC limit "
                                      "with the 3 dBi antennas")
            set_b, read_b = QPushButton("Set"), QPushButton("Read")
            set_b.setToolTip("Writes both modems: the buoy's over the radio first (RT commands), then the laptop's. "
                             "The link pauses a few seconds while they restart.")
            set_b.clicked.connect(self.set_rfd)
            read_b.clicked.connect(self.read_rfd)
            for col, w in enumerate((QLabel("Air"), self.rfd_air, QLabel("Power"), self.rfd_power)):
                rg.addWidget(w, 0, col)
            rg.addWidget(set_b, 1, 2)
            rg.addWidget(read_b, 1, 3)
            left.addWidget(rw)
        self.cmd_msg = QLabel()
        self.cmd_msg.setWordWrap(True)
        left.addWidget(self.cmd_msg)
        left.addStretch()
        left.setSpacing(4)
        left.setContentsMargins(0, 0, 4, 0)
        inner = QWidget()
        inner.setLayout(left)
        left_w = QScrollArea()  # never cut off on a small screen
        left_w.setWidget(inner)
        left_w.setWidgetResizable(True)
        left_w.setFrameShape(QScrollArea.NoFrame)
        left_w.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        left_w.setMinimumWidth(400)
        left_w.setMaximumWidth(460)

        # --- right: spectrogram and plots
        self.fmax = QComboBox()
        for f in (250, 500, 1000, 2000, 4000):
            self.fmax.addItem(f"{f} Hz", f)
        self.fmax.setCurrentIndex(2)
        self.contrast = QDoubleSpinBox(decimals=0, minimum=5, maximum=60, value=30, suffix=" dB")
        self.smooth = QDoubleSpinBox(decimals=1, minimum=0, maximum=8, singleStep=0.5, value=3.0, suffix=" s")
        self.smooth.setToolTip("Show and play the audio this long after it was captured, so it scrolls smoothly: the "
                               "robust link delivers it in ~2 s bursts. 0 = as it arrives; ~4.5 s also hides the pause while "
                               "a block is repaired. Recording is not delayed.")
        self.smooth.valueChanged.connect(lambda v: [setattr(p, "delay", v) for p in self.playouts.values()])
        self.source_box = QComboBox()
        for name, key in (("Wi-Fi", "wfb"), ("900 MHz", "rfd")):
            if (key == "wfb" and wfb) or (key == "rfd" and rfd):
                self.source_box.addItem(name, key)
        self.source_box.setToolTip("Which link's audio Listen plays")
        self.source_box.currentIndexChanged.connect(lambda _: self.set_source(self.source_box.currentData()))
        sbar = QHBoxLayout()
        for w in (QLabel("<b>Spectrogram</b> (last 30 s; black = dropped audio)"),
                  *((QLabel("Listen to"), self.source_box) if self.source_box.count() > 1 else ()),
                  QLabel("Max freq"), self.fmax, QLabel("Smoothing"), self.smooth,
                  QLabel("Contrast"), self.contrast):
            sbar.addWidget(w)
        sbar.addStretch()
        self.specs: dict[str, pg.PlotWidget] = {}
        self.imgs: dict[str, pg.ImageItem] = {}
        specs_row = QHBoxLayout()
        specs_row.setContentsMargins(0, 0, 0, 0)
        for k in self.links:
            sp = self.specs[k] = pg.PlotWidget()
            sp.setTitle(LINK_NAMES[k], size="9pt")  # always: with one link it still says which
            sp.setLabel("left", "Hz")
            sp.setLabel("bottom", "seconds ago (plus the smoothing delay)")
            sp.setMouseEnabled(x=False, y=False)
            sp.setMinimumHeight(220)
            img = self.imgs[k] = pg.ImageItem(axisOrder="row-major")
            img.setColorMap(pg.colormap.get("magma"))
            sp.addItem(img)
            specs_row.addWidget(sp)
        specs_w = QWidget()
        specs_w.setLayout(specs_row)

        self.plots = {k: series_plot(t, u) for k, t, u in (
            # the legends name each curve's link; titles stay short enough not to be cut off
            ("rssi", "Signal strength", "dBm"), ("snr", "SNR / margin" if rfd else "SNR", "dB"),
            ("loss", "Packet loss", "%"),
            ("fec", "FEC / radio errors" if rfd else "Error correction", "packets/s"),
            ("pkts", "Audio stream", "packets/s, s"),
            ("power", "Buoy core voltage / temperature", "V, °C/50"), ("dist", "Distance to buoy", "m"))}
        # signal against distance (all history, not a time axis)
        self.plots["rssi_dist"] = w = pg.PlotWidget()
        w.setTitle("Signal vs distance", size="9pt")
        w.setLabel("left", "dBm")
        w.setLabel("bottom", "m")
        w.showGrid(x=True, y=True, alpha=0.25)
        w.addLegend(offset=(5, 5), labelTextSize="8pt")
        pen = lambda c, w=1.5, s=Qt.SolidLine: pg.mkPen(c, width=w, style=s)
        self.curves = {
            "rssi": self.plots["rssi"].plot(name="Wi-Fi avg", pen=pen("#29b6f6")),
            "rssi_min": self.plots["rssi"].plot(name="Wi-Fi min", pen=pen("#29b6f6", 1, Qt.DotLine)),
            "snr": self.plots["snr"].plot(name="Wi-Fi avg", pen=pen("#66bb6a")),
            "snr_min": self.plots["snr"].plot(name="Wi-Fi min", pen=pen("#66bb6a", 1, Qt.DotLine)),
            "raw_loss": self.plots["loss"].plot(name="Wi-Fi on air", pen=pen("#ffa726")),
            "stream_loss": self.plots["loss"].plot(name="Wi-Fi after FEC", pen=pen("#ef5350", 2)),
            "fec": self.plots["fec"].plot(name="Wi-Fi recovered", pen=pen("#ab47bc")),
            "lostfec": self.plots["fec"].plot(name="Wi-Fi lost", pen=pen("#ef5350")),
            "pps": self.plots["pkts"].plot(name="Wi-Fi packets/s", pen=pen("#26a69a")),
            "latency": self.plots["pkts"].plot(name="Wi-Fi latency s", pen=pen("#bdbdbd", 1)),
            "volts": self.plots["power"].plot(name="core V", pen=pen("#ffee58")),
            "temp": self.plots["power"].plot(name="temp/50", pen=pen("#ff7043", 1)),
            "dist": self.plots["dist"].plot(name="distance", pen=pen("#8d6e63", 2)),
            # by the band the laptop heard it on, to compare the two
            "rssi_dist_5": self.plots["rssi_dist"].plot(name="Wi-Fi 5 GHz", pen=None, symbol="o", symbolSize=4, symbolPen=None,
                                                        symbolBrush=pg.mkBrush(41, 182, 246, 120)),
            "rssi_dist_24": self.plots["rssi_dist"].plot(name="Wi-Fi 2.4 GHz", pen=None, symbol="o", symbolSize=4,
                                                         symbolPen=None, symbolBrush=pg.mkBrush(255, 167, 38, 120)),
        }
        if rfd:  # the 900 MHz link in magenta beside the Wi-Fi link's curves
            c9 = "#ec407a"
            self.curves.update({
                "rfd_rssi": self.plots["rssi"].plot(name="900 MHz", pen=pen(c9)),
                "rfd_noise": self.plots["rssi"].plot(name="900 MHz noise", pen=pen(c9, 1, Qt.DotLine)),
                "rfd_margin": self.plots["snr"].plot(name="900 MHz signal - noise", pen=pen(c9)),
                "rfd_stream_loss": self.plots["loss"].plot(name="900 MHz", pen=pen(c9, 2)),
                "rfd_rxerrors": self.plots["fec"].plot(name="900 MHz rx errors", pen=pen(c9, 1)),
                "rfd_pps": self.plots["pkts"].plot(name="900 MHz packets/s", pen=pen(c9)),
                "rfd_latency": self.plots["pkts"].plot(name="900 MHz latency s", pen=pen(c9, 1, Qt.DashLine)),
                "rssi_dist_900": self.plots["rssi_dist"].plot(name="900 MHz", pen=None, symbol="o", symbolSize=4,
                                                              symbolPen=None, symbolBrush=pg.mkBrush(236, 64, 122, 140)),
            })
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        for i, k in enumerate(self.plots):
            grid.addWidget(self.plots[k], i // 4, i % 4)
        for k in list(self.plots)[1:]:
            if k != "rssi_dist":
                self.plots[k].setXLink(self.plots["rssi"])
        right = QVBoxLayout()
        right.addLayout(sbar)
        right.addWidget(specs_w, 3)
        gw = QWidget()
        gw.setLayout(grid)
        right.addWidget(gw, 4)
        right_w = QWidget()
        right_w.setLayout(right)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left_w)
        split.addWidget(right_w)
        split.setSizes([400, 1400])
        central = QWidget()
        cl = QVBoxLayout(central)
        cl.addLayout(top)
        cl.addWidget(split, 1)
        self.setCentralWidget(central)

        self.fast = QTimer(self, interval=100)
        self.fast.timeout.connect(self._drain)
        self.fast.start()
        self.slow = QTimer(self, interval=1000)
        self.slow.timeout.connect(self._tick)
        self.slow.start()
        self.toggle_link()

    # --- link, recording, listening ------------------------------------------------

    def links_running(self) -> bool:
        return any(link is not None and link.running for link in (self.wfb, self.rfd))

    def _link(self, key: str):
        return self.wfb if key == "wfb" else self.rfd

    def _start_link(self, key: str) -> str | None:
        """Start one link if it isn't running; what went wrong, if it couldn't."""
        link = self._link(key)
        if link is None or link.running:
            return None
        try:
            link.start()
        except RuntimeError as e:
            if key == "wfb":
                self.link_error = str(e)
                return f"Wi-Fi link not started: {e}. (Packets sent to UDP port {self.rx.port} by other means still show.)"
            self.rfd_error = str(e)
            return f"900 MHz link not started: {e}"
        if key == "wfb":
            self.link_error = ""
        else:
            self.rfd_error = ""
        return None

    def toggle_link(self) -> None:
        """Start the links (both, with --rfd), or stop them if any is running."""
        if self.links_running():
            for link in (self.wfb, self.rfd):
                if link is not None and link.running:
                    link.stop()
        else:
            msgs = [m for m in (self._start_link(k) for k in self.links) if m]
            if msgs:
                self.statusBar().showMessage(" ".join(msgs))
        self._show_link_state()

    def set_link(self, key: str, on: bool) -> None:
        """Turn one link on or off, leaving the other as it is."""
        if on:
            msg = self._start_link(key)
            if msg:
                self.statusBar().showMessage(msg)
        else:
            link = self._link(key)
            if link is not None and link.running:
                link.stop()
        self._show_link_state()

    def surveying(self) -> bool:
        return self.survey_w is not None and self.survey_w.runner.running

    def _show_link_state(self) -> None:
        parts = []
        if self.wfb is not None and self.wfb.running:
            ch = " (channel survey running)" if self.surveying() else \
                f", channel {channel_label(self.rx_channel)}" if self.rx_channel else ""
            parts.append(f"wfb_rx on {find_adapter()}, radio port {self.radio_port}{ch}")
        if self.rfd is not None and self.rfd.running:
            parts.append(f"900 MHz on {self.rfd.device}")
        self.link_state.setText("; ".join(parts) or "link stopped")
        self.link_b.setText("Stop link" if self.links_running() else "Start link")
        for k, c in self.link_checks.items():  # what is really running (a link can fail to start)
            c.blockSignals(True)
            c.setChecked(self._link(k).running)
            c.blockSignals(False)

    def _read_rx_channel(self) -> None:
        self.rx_channel = iface_channel(find_adapter())
        self._show_link_state()

    def toggle_record(self, on: bool) -> None:
        if on:
            d = Path(self.out_dir.text())
            d.mkdir(parents=True, exist_ok=True)
            self.recorder = UnitRecorder(str(d), self.unit)
            if self.rfd_rx is not None:
                self.rfd_recorder = UnitRecorder(str(d / "rfd"), self.unit)  # rfd/unit<U>/stream-*.wav
            path = metrics_path(d)
            new = not path.exists()
            self.metrics_f = open(path, "a", newline="")
            self.metrics_w = None
            self._metrics_new = new
            self.status_f = open(d / "status.jsonl", "a")
            self.statusBar().showMessage(f"Recording to {d}")
        else:
            for f in (self.metrics_f, self.status_f):
                if f:
                    f.close()
            for r in (self.recorder, self.rfd_recorder):
                if r:
                    r.close()
            self.recorder = self.rfd_recorder = self.metrics_f = self.metrics_w = self.status_f = None
            self.statusBar().showMessage("Recording stopped")

    def toggle_listen(self, on: bool) -> None:
        if not on and self.player:
            self.player.close()
            self.player = None

    def set_source(self, key: str) -> None:
        """Play the other link's stream (its own sample rate: start the player afresh)."""
        if key == self.source or key is None:
            return
        self.source = key
        if self.player:
            self.player.close()
            self.player = None

    # --- commands over ssh ----------------------------------------------------------

    def _kind_changed(self, kind: str) -> None:
        d, f0, _ = testcalls.DEFAULTS[kind]
        self.tc_dur.setValue(d)
        self.tc_freq.setValue(f0 if kind in ("tone", "chirp") else 0)

    def start_testcall(self) -> None:
        args = [self.tc_kind.currentText(), "--at", "+3", "--duration", f"{self.tc_dur.value():g}",
                "--level", f"{self.tc_level.value():g}"]
        if self.tc_every.value():
            args += ["--every", f"{self.tc_every.value():g}"]
        if self.tc_freq.value():
            args += ["--freq", f"{self.tc_freq.value():g}"]
        self._testcall(args)

    def _testcall(self, args: list[str]) -> None:
        self.cmd_msg.setText("test call: sending…")
        self.runner.run("test call", [sys.executable, "-m", "tdoa.stream.testcalls", *args, "--hosts", self.host])

    def set_power(self) -> None:
        value = "default" if self.power_default.isChecked() else str(self.power.value())
        self.cmd_msg.setText("power: sending…")
        self.runner.run("power", [str(REPO / "src" / "wfb-radio.sh"), "--power", value, "--hosts", self.host])

    def set_profile(self) -> None:
        self.cmd_msg.setText("profile: sending…")
        self.runner.run("profile", [str(REPO / "src" / "wfb-radio.sh"), "--profile", self.profile.currentText(),
                                    "--hosts", self.host])

    def open_survey(self) -> None:
        if self.survey_w is None:
            self.survey_w = SurveyWindow(as_root, on_done=self._read_rx_channel)
        self.survey_w.show()
        self.survey_w.raise_()
        self.survey_w.activateWindow()

    def set_channel(self) -> None:
        ch = str(self.channel.currentData())
        script = str(REPO / "src" / "wfb-radio.sh")
        self.cmd_msg.setText(f"channel: retuning {self.host}, then this laptop…")
        # the buoy first: once it has moved, the laptop must follow, and the buoy is only reachable over ssh
        self.runner.run("channel", [script, "--channel", ch, "--hosts", self.host],
                        ("laptop", lambda: as_root([script, "--channel", ch])))

    def set_rfd(self) -> None:
        if self.rfd is None or not self.rfd.running:
            self.cmd_msg.setText("900 MHz: start the link first")
            return
        settings = {2: int(self.rfd_air.currentData()), 4: self.rfd_power.value()}
        rt, at = set_commands(settings, remote=True, local=True)
        self.cmd_msg.setText("900 MHz: setting the buoy's modem over the radio, then the laptop's…")
        # if the buoy's modem doesn't answer, the laptop's is left alone (they would stop hearing each other)
        self.runner.call("900 MHz", lambda: self.rfd.at(at, remote_first=rt))

    def read_rfd(self) -> None:
        if self.rfd is None or not self.rfd.running:
            self.cmd_msg.setText("900 MHz: start the link first")
            return
        self.cmd_msg.setText("900 MHz: reading both modems' settings…")
        self.runner.call("900 MHz settings", lambda: rfd_settings_text(self.rfd.at(["ATI5"], remote_first=["RTI5"])))

    def _command_done(self, tag: str, text: str) -> None:
        self.cmd_msg.setText(f"{tag}: {text}")
        if tag == "channel":
            self._read_rx_channel()

    # --- data ------------------------------------------------------------------------

    def _receivers(self) -> list[tuple[str, Receiver]]:
        return [("wfb", self.rx)] + ([("rfd", self.rfd_rx)] if self.rfd_rx is not None else [])

    def _drain(self) -> None:
        for name, rx in self._receivers():
            n = 0
            while n < 500:
                try:
                    b = rx.blocks.get_nowait()
                except queue.Empty:
                    break
                n += 1
                if b.unit != self.unit:
                    continue
                if b.valid:
                    if name == "wfb":
                        self.packet_s = b.samples.size / b.fs
                    else:
                        self.packet_s_rfd, self.fs_rfd = b.samples.size / b.fs, b.fs
                rec = self.recorder if name == "wfb" else self.rfd_recorder
                if rec:
                    rec.write(b)
                if name in self.playouts:
                    self.playouts[name].put(b)
        now = time.time()
        for name, playout in self.playouts.items():
            for b in playout.get(now):
                self.waterfalls[name].push(b.samples, b.valid, b.fs)
                if name == self.source and self.listen.isChecked() and b.valid:  # gaps: the player already played silence
                    if self.player is None:
                        self.player = Player(DEFAULT_PLAY_CMD, int(round(b.fs)))
                    if not self.player.write(b.samples):
                        self.listen.setChecked(False)
                        self.statusBar().showMessage(f"Listen: the audio player exited ({DEFAULT_PLAY_CMD.split()[0]})")
        for name, rx in self._receivers():
            while not rx.statuses.empty():
                u, st, t = rx.statuses.get()
                if self.status_f and u == self.unit:
                    # the same status packet can come over both links: "via" tells them apart
                    self.status_f.write(json.dumps({"arrival": round(t, 3), "unit": u, "via": name, **st}) + "\n")
                    self.status_f.flush()
        fmax, contrast = float(self.fmax.currentData()), self.contrast.value()
        for name, wf in self.waterfalls.items():
            res = wf.image(fmax, contrast)
            if res is None:
                continue
            img, ftop = res
            self.imgs[name].setImage(img, autoLevels=False, levels=(0, contrast))
            self.imgs[name].setRect(QRectF(-wf.span, 0, wf.span, ftop))
            self.specs[name].setXRange(-wf.span, 0, padding=0)
            self.specs[name].setYRange(0, fmax, padding=0)   # the same scale for both links

    def _set(self, key: str, text: str, colour: str | None = None) -> None:
        lab = self.labels[key]
        lab.setText(text)
        lab.setStyleSheet(f"color: {COLORS[colour]}; font-weight: bold" if colour else "")

    def _tick(self) -> None:
        now = time.time()
        dt, since = now - self.last_tick, self.last_tick
        self.last_tick = now
        self.ticks += 1
        if self.ticks % 5 == 0:  # iw takes a few ms
            self._read_rx_channel()
        row = {"time": round(now, 3), "dt": round(dt, 3), "rx_channel": self.rx_channel}

        # radio link
        secs = self.wfb.since(since) if self.wfb is not None else []
        if self.wfb is None:
            self._set("rssi", "Wi-Fi link off (--no-wfb)", "dim")
        elif secs:
            frames = sum(s.frames for s in secs)
            frags, frags_lost = sum(s.frags for s in secs), sum(s.frags_lost for s in secs)
            fec, lost = sum(s.fec_recovered for s in secs), sum(s.lost for s in secs)
            last = secs[-1]
            row.update(frames=frames, frags=frags, frags_lost=frags_lost, fec_recovered=fec, lost_after_fec=lost,
                       dec_err=sum(s.dec_err for s in secs))
            if last.rssi:
                row.update(rssi_min=last.rssi[0], rssi=last.rssi[1], rssi_max=last.rssi[2],
                           snr_min=last.snr[0], snr=last.snr[1], snr_max=last.snr[2])
                if last.rssi[1] > -10:  # a few metres away at high power: the receiver is overloaded
                    self._set("rssi", f"{last.rssi[1]} dBm: saturated, not a real reading (too close or too much power)", "warn")
                else:
                    self._set("rssi", f"{last.rssi[1]} dBm (min {last.rssi[0]}, max {last.rssi[2]})")
                self._set("snr", f"{last.snr[1]} dB (min {last.snr[0]})", "ok" if last.snr[1] > 15 else "warn" if last.snr[1] > 8 else "bad")
            else:
                self._set("rssi", "no frames heard", "bad")
                self._set("snr", "-")
            raw = 100 * frags_lost / frags if frags else None
            row["raw_loss_pct"] = raw
            self._set("frames", f"{frames / dt:.0f}/s" + (f", {row['dec_err']} undecryptable (wrong key?)" if row["dec_err"] else ""))
            self._set("raw", f"{raw:.1f}%" if raw is not None else "-", None if raw is None else "ok" if raw < 5 else "warn" if raw < 25 else "bad")
            self._set("fec", f"{fec / dt:.1f}/s")
            self._set("lostfec", f"{lost / dt:.1f}/s", "ok" if lost == 0 else "bad")
            if last.fec:
                k, n = last.fec
                audio = f" (~{k * self.packet_s:.1f} s of audio)" if self.packet_s else ""
                self._set("block", f"{k}/{n}{audio}" + (f", MCS {last.mcs}" if last.mcs is not None else ""))
                row.update(fec_k=k, fec_n=n)
            if last.mcs is not None:
                row["mcs"] = last.mcs
        elif self.wfb.running:
            self._set("rssi", "no report from wfb_rx", "warn")
        else:
            msg = self.wfb.lines[-1] if self.wfb.lines else (self.link_error or "link stopped")
            self._set("rssi", msg, "bad" if self.link_error or self.wfb.lines else "dim")

        # audio streams
        self._stream_tick("wfb", self.rx, "", self.packet_s, row, dt)
        if self.rfd_rx is not None:
            self._stream_tick("rfd", self.rfd_rx, "rfd_", self.packet_s_rfd, row, dt)
            self._rfd_tick(row, since, dt)

        # status from the buoy: the latest, over whichever link brought it
        st, at = max((rx.status.get(self.unit, (None, 0.0)) for _, rx in self._receivers()), key=lambda v: v[1])
        if st:
            age = now - at
            self._set("statusage", f"{age:.0f} s ago", "ok" if age < 12 else "bad")
            pi, gps, ch, rec_ = st.get("pi") or {}, st.get("gps") or {}, st.get("chrony") or {}, st.get("rec") or {}
            if "volts" in pi:
                self._set("volts", f"{pi['volts']:.3f} V")
                row["core_volts"] = pi["volts"]
            text, col = throttle_text(pi.get("throttled"))
            self._set("throttled", text, col)
            row["throttled"] = pi.get("throttled")
            if "temp" in pi:
                self._set("temp", f"{pi['temp']:.1f} °C", "ok" if pi["temp"] < 60 else "warn" if pi["temp"] < 75 else "bad")
                row["temp"] = pi["temp"]
            self._set("load", f"{pi.get('load', '-')}")
            self._set("disk", f"{st['disk_gb']:.1f} GB" if "disk_gb" in st else "-")
            self._set("rec", f"file {rec_.get('file', '-')}, {rec_.get('xruns', 0)} overruns" if rec_ else "no audio",
                      "ok" if rec_ and not rec_.get("xruns") else "bad")
            mode = gps.get("mode", 0)
            sats = gps.get("sats")
            # gpsd doesn't always report how many it sees (0), only how many it uses
            seen = f"{sats[0]} of {sats[1]} satellites" if sats and sats[1] >= sats[0] > 0 else f"{sats[0]} satellites" if sats else ""
            self._set("fix", f"{mode}D" + (f", {seen}" if seen else ""), "ok" if mode >= 2 else "bad")
            if "lat" in gps and mode >= 2:
                self.buoy_pos = (gps["lat"], gps["lon"])
                self._set("pos", f"{gps['lat']:.6f}, {gps['lon']:.6f}")
                row.update(buoy_lat=gps["lat"], buoy_lon=gps["lon"])
                t = self.laptop_gps.tpv
                fixed = parse_latlon(self.ref.text())
                if t and t.get("mode", 0) >= 2 and "lat" in t:
                    d = distance_m((t["lat"], t["lon"]), self.buoy_pos)
                    self._set("dist", f"{d:.0f} m (from the laptop's GPS)")
                    row.update(distance_m=round(d, 1), laptop_lat=t["lat"], laptop_lon=t["lon"])
                elif fixed:
                    d = distance_m(fixed, self.buoy_pos)
                    self._set("dist", f"{d:.0f} m (from the reference)")
                    row.update(distance_m=round(d, 1), ref_lat=fixed[0], ref_lon=fixed[1])
                else:
                    self._set("dist", "- (set a reference below, or run gpsd with a USB GPS on the laptop)", "dim")
            elif "lat" not in gps:
                self._set("dist", "- (buoy has no GPS fix)", "dim")
            self._set("sync", "locked to PPS" if ch.get("locked") else f"{ch.get('ref', '?')} {ch.get('leap', '')}",
                      "ok" if ch.get("locked") else "bad")
            radio = st.get("radio") or {}
            if radio:
                ch = radio.get("ch")
                if ch and self.rx_channel and ch != self.rx_channel and not self.surveying():
                    self._set("radio", f"buoy on {channel_label(ch)}, laptop on {channel_label(self.rx_channel)}: "
                                       "they can't hear each other (Channel: Set retunes both)", "bad")
                else:
                    self._set("radio", radio_text(radio), None if radio.get("mode") == "monitor" else "bad")
                row.update(tx_power=radio.get("power"), channel=ch)
            else:
                self._set("radio", "not reported (update the buoy: ./push.sh)", "dim")
            test_ = st.get("test")
            self._set("test", f"{test_['call']} ({row.get('test_pkts', 0) / dt:.0f} pkts/s)" if test_ else "off")
            if self.rfd is not None:
                b = st.get("rfd")
                if b:
                    row.update(rfd_buoy_txbuf=b.get("txbuf"), rfd_buoy_drops=b.get("drops"), rfd_buoy_queue=b.get("queue"))
                    per_s = b.get("drops", 0) / max(1, b.get("secs", 5))
                    buf = f", modem buffer {b['txbuf']}% free" if b.get("txbuf") is not None else ""
                    self._set("rfd_buoy", f"{per_s:.1f} dropped/s (link too slow), {b.get('queue', 0)} waiting{buf}"
                              if per_s else f"keeping up, {b.get('queue', 0)} waiting{buf}",
                              "bad" if per_s >= 1 else "warn" if per_s else "ok")
                else:
                    self._set("rfd_buoy", "not reported (bridge not running on the buoy? push.sh --rfd)", "dim")
        else:
            self._set("statusage", "no status yet", "bad")

        # history and plots
        self.rows.append(row)
        if len(self.links) == 2:
            self._compare(now)
        self._plot(now)
        if self.metrics_f:
            if self.metrics_w is None:
                self.metrics_w = csv.DictWriter(self.metrics_f, fieldnames=METRICS_FIELDS, extrasaction="ignore")
                if self._metrics_new:
                    self.metrics_w.writeheader()
            self.metrics_w.writerow(row)
            self.metrics_f.flush()

    def _stream_tick(self, name: str, rx: Receiver, prefix: str, packet_s: float | None, row: dict, dt: float) -> None:
        """Packets, loss, late packets and latency of one link's audio stream: labels and metrics."""
        r = self.streams[name].update(rx.stats().get(self.unit), dt)
        if r is None:
            return
        row.update({prefix + k: r[k] for k in ("pkts", "lost", "stream_loss_pct", "latency_ms", "late")})
        if not prefix:
            row["test_pkts"] = r["test_pkts"]
        late, loss, med = r["late"], r["stream_loss_pct"], r["latency_ms"]
        self._set(prefix + "late", f"{late} (arrived after their gap was filled)" if late else "0", "warn" if late else None)
        expect = 1 / packet_s if packet_s else 25.0
        self._set(prefix + "pkts", f"{r['rate']:.0f}/s over {r['span']:.0f} s (expect {expect:.0f})",
                  "ok" if r["rate"] > 0.9 * expect else "warn" if r["rate"] else "bad")
        self._set(prefix + "loss", f"{loss:.1f}%" if loss is not None else "-",
                  None if loss is None else "ok" if loss < 1 else "warn" if loss < 10 else "bad")
        self._set(prefix + "latency", f"{med:.0f} ms (laptop clock)" if med is not None else "-")

    def _compare(self, now: float) -> None:
        """The side-by-side panel: each link over the last minute."""
        rows = [r for r in self.rows if r["time"] > now - 60]
        for key, prefix in (("wfb", ""), ("rfd", "rfd_")):
            s = link_summary(rows, prefix)
            fmt = lambda v, f: f.format(v) if v is not None else "-"
            loss = s["loss"]
            self._set(f"cmp_{key}_loss", fmt(loss, "{:.1f}%"),
                      None if loss is None else "ok" if loss < 1 else "warn" if loss < 10 else "bad")
            self._set(f"cmp_{key}_rate", fmt(s["rate"], "{:.0f}"))
            self._set(f"cmp_{key}_latency", fmt(s["latency"], "{:.0f} ms"))
            self._set(f"cmp_{key}_signal", fmt(s["signal"], "{:.0f} dBm"))
            self._set(f"cmp_{key}_margin", fmt(s["margin"], "{:.0f} dB"))

    def _rfd_tick(self, row: dict, since: float, dt: float) -> None:
        """The 900 MHz link from the laptop's end: its modem's RADIO_STATUS and the bridge's counters."""
        if self.fs_rfd:
            row["rfd_rate"] = round(self.fs_rfd)
        secs = self.rfd.since(since)
        if not secs:
            if self.rfd.running:
                self._set("rfd_serial", "no report from the bridge", "warn")
            else:
                msg = self.rfd.lines[-1] if self.rfd.lines else (self.rfd_error or "link stopped")
                self._set("rfd_rssi", msg, "bad" if self.rfd_error or self.rfd.lines else "dim")
            return
        tot = lambda k: sum(getattr(s, k) for s in secs)
        crc, lost = tot("crc_err"), tot("incomplete") + tot("missing")
        row.update(rfd_bytes=tot("bytes_in"), rfd_crc_err=crc, rfd_incomplete=tot("incomplete"),
                   rfd_missing=tot("missing"))
        self._set("rfd_serial", f"{tot('bytes_in') / dt / 1000:.1f} kB/s in, {tot('datagrams') / dt:.0f} datagrams/s; "
                                f"{crc} bad frames, {lost} datagrams lost",
                  "ok" if not crc and not lost else "warn" if lost < 3 else "bad")
        r = next((s.radio for s in reversed(secs) if s.radio), None)
        if r is None:
            age = secs[-1].radio_age
            self._set("rfd_rssi", "no RADIO_STATUS from the modem yet (MAVLink framing on? tdoa-rfd set --preset drifter)"
                      if age is None else f"no report from the modem for {age:.0f} s", "warn")
            return
        rs, ns = rssi_dbm(r["rssi"], self.rfd.rssi_in_dbm), rssi_dbm(r["noise"], self.rfd.rssi_in_dbm)
        rrs, rns = rssi_dbm(r["remrssi"], self.rfd.rssi_in_dbm), rssi_dbm(r["remnoise"], self.rfd.rssi_in_dbm)
        row.update(rfd_rssi=rs, rfd_noise=ns, rfd_remrssi=rrs, rfd_remnoise=rns, rfd_txbuf=r["txbuf"])
        margin = rs - ns
        self._set("rfd_rssi", f"{rs:.0f} dBm, noise {ns:.0f} dBm ({margin:.0f} dB above it)",
                  "ok" if margin > 20 else "warn" if margin > 10 else "bad")
        self._set("rfd_rem", f"{rrs:.0f} dBm, noise {rns:.0f} dBm (the buoy hearing this end)")
        p = self.rfd_radio_prev
        self.rfd_radio_prev = r
        if p is not None:
            errs, fixed = u16_delta(r["rxerrors"], p["rxerrors"]), u16_delta(r["fixed"], p["fixed"])
            row.update(rfd_rxerrors=errs, rfd_fixed=fixed)
            self._set("rfd_err", f"{errs / dt:.1f}/s received in error, {fixed / dt:.1f}/s corrected",
                      "ok" if errs == 0 else "warn" if errs < 5 * dt else "bad")

    def _plot(self, now: float) -> None:
        span = float(self.window_s.currentData())
        rows = [r for r in self.rows if r["time"] > now - span]
        t = np.array([r["time"] for r in rows])
        col = lambda k: np.array([np.nan if r.get(k) is None else float(r[k]) for r in rows])
        for key, field_ in (("rssi", "rssi"), ("rssi_min", "rssi_min"), ("snr", "snr"), ("snr_min", "snr_min"),
                            ("raw_loss", "raw_loss_pct"), ("stream_loss", "stream_loss_pct"),
                            ("volts", "core_volts"), ("dist", "distance_m")):
            self.curves[key].setData(t, col(field_), connect="finite")
        # counts per update, as rates: updates can come late (they did when playback blocked the GUI)
        dt = np.nan_to_num(col("dt"), nan=1.0).clip(0.2)
        for key, field_ in (("fec", "fec_recovered"), ("lostfec", "lost_after_fec"), ("pps", "pkts")):
            self.curves[key].setData(t, col(field_) / dt, connect="finite")
        self.curves["latency"].setData(t, col("latency_ms") / 1e3, connect="finite")
        self.curves["temp"].setData(t, col("temp") / 50, connect="finite")
        pts = {"rssi_dist_5": [], "rssi_dist_24": []}
        for r in self.rows:
            if r.get("distance_m") is not None and r.get("rssi") is not None:
                ch = r.get("rx_channel") or r.get("channel") or 165
                pts["rssi_dist_24" if ch <= 14 else "rssi_dist_5"].append((r["distance_m"], r["rssi"]))
        for key, p in pts.items():
            self.curves[key].setData([x for x, _ in p], [y for _, y in p])
        if "rfd_rssi" in self.curves:
            for key, field_ in (("rfd_rssi", "rfd_rssi"), ("rfd_noise", "rfd_noise"),
                                ("rfd_stream_loss", "rfd_stream_loss_pct")):
                self.curves[key].setData(t, col(field_), connect="finite")
            self.curves["rfd_margin"].setData(t, col("rfd_rssi") - col("rfd_noise"), connect="finite")
            self.curves["rfd_rxerrors"].setData(t, col("rfd_rxerrors") / dt, connect="finite")
            self.curves["rfd_pps"].setData(t, col("rfd_pkts") / dt, connect="finite")
            self.curves["rfd_latency"].setData(t, col("rfd_latency_ms") / 1e3, connect="finite")
            p9 = [(r["distance_m"], r["rfd_rssi"]) for r in self.rows
                  if r.get("distance_m") is not None and r.get("rfd_rssi") is not None]
            self.curves["rssi_dist_900"].setData([x for x, _ in p9], [y for _, y in p9])
        losses = np.concatenate([col("raw_loss_pct"), col("stream_loss_pct"), col("rfd_stream_loss_pct")])
        top = np.nanmax(losses) if np.isfinite(losses).any() else 0
        self.plots["loss"].setYRange(0, max(5.0, 1.1 * top), padding=0)  # 0-5 % at least, never negative
        self.plots["rssi"].setXRange(now - span, now, padding=0)

    def closeEvent(self, e) -> None:
        self.fast.stop()
        self.slow.stop()
        for link in (self.wfb, self.rfd):
            if link is not None:
                link.stop()
        if self.survey_w:
            self.survey_w.close()  # stops a running survey, which retunes back
        if self.record.isChecked():
            self.toggle_record(False)
        if self.player:
            self.player.close()
        self.rx.stop()
        if self.rfd_rx is not None:
            self.rfd_rx.stop()
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-fieldtest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="drifter3", help="buoy, for test calls and power over ssh")
    ap.add_argument("--port", type=int, help="its wfb-ng radio port (default: the unit number in --host)")
    ap.add_argument("--unit", help="its unit id in the stream (default: from --host)")
    ap.add_argument("--udp-port", type=int, default=5600)
    ap.add_argument("--key", default=str(Path.home() / ".config/drifter/wfb/gs.key"))
    ap.add_argument("--ref", default="", metavar="LAT,LON",
                    help="measure distance from here when the laptop has no GPS (can be changed in the window)")
    ap.add_argument("--rfd", metavar="DEVICE", help="also run the 900 MHz link through the RFD900x modem here "
                    "(src/install-rfd.sh --boat names it /dev/rfd900)")
    ap.add_argument("--rfd-udp-port", type=int, default=5610)
    ap.add_argument("--rfd-baud", type=int, default=230400, help="the modem's serial speed (S1)")
    ap.add_argument("--rfd-latency", type=float, default=2.0,
                    help="how long to wait for a missing 900 MHz packet before filling its gap (s)")
    ap.add_argument("--no-wfb", action="store_true", help="the 900 MHz link only (needs --rfd)")
    a = ap.parse_args(argv)
    if a.no_wfb and not a.rfd:
        ap.error("--no-wfb needs --rfd")
    if a.ref and parse_latlon(a.ref) is None:
        ap.error("--ref must be LAT,LON in degrees")
    unit = a.unit or (a.host[len("drifter"):].lstrip("-_") if a.host.startswith("drifter") else a.host)
    port = a.port if a.port is not None else (int(unit) if unit.isdigit() else 0)
    pg.setConfigOptions(imageAxisOrder="row-major", antialias=True)
    app = QApplication(sys.argv[:1])
    w = FieldTest(a.host, port, unit, a.udp_port, a.key, a.ref, rfd=a.rfd, rfd_udp_port=a.rfd_udp_port,
                  rfd_baud=a.rfd_baud, wfb=not a.no_wfb, rfd_latency=a.rfd_latency)
    avail = app.primaryScreen().availableGeometry()
    w.resize(min(1800, avail.width()), min(980, avail.height() - 40))  # leave room for the title bar
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
