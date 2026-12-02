"""Field test of the buoy -> boat radio link: live spectrogram, link diagnostics and buoy health.

    uv run --extra gui tdoa-fieldtest                          # drifter3 on radio port 3
    uv run --extra gui tdoa-fieldtest --host drifter2 --port 2
    uv run --extra gui tdoa-fieldtest --host drifter2,drifter3  # both at once

Starts wfb_rx itself, one per buoy on its radio port (its unit number), all on the laptop's one adapter
(src/install-wfb.sh --boat must have been run), and receives the streams with tdoa.stream.rx. Shows,
for each buoy, signal strength, SNR, on-air and residual packet loss, error correction, latency, the
buoy's core voltage / throttling / temperature, GPS and PPS lock, and its radio settings, each second:
a column of readouts and a spectrogram per buoy, and a curve per buoy in each plot (one colour per
buoy). Record saves a per-second CSV of all of it (a row per buoy, with its unit) plus each buoy's
audio and the status packets. Distance to each buoy (and signal strength against it) is measured
from the laptop's GPS if gpsd has a fix, else from a fixed reference: --ref LAT,LON, typed in, or a
buoy's position at the start.

Test calls and link settings are changed over ssh (tdoa-testcall, src/wfb-radio.sh), which needs
an IP connection to the buoys: shore Wi-Fi or a hotspot both join. They go to all buoys or one
("Send test calls and settings to"); test calls sent to all start at the same GPS time on each. The
radio link is one-way. The channel (2.4 or 5 GHz band) is changed on every buoy and the laptop: the
buoys over ssh first, then the laptop's adapter (as root: sudo, or pkexec asks for the password);
all buoys must share the laptop's channel. "Survey channels" shows how busy each channel is at the
laptop (tdoa/stream/survey.py; the link drops out while it runs).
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
from datetime import datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget)

from ..stream import testcalls
from ..stream.rx import DEFAULT_PLAY_CMD, Player, Receiver, UnitRecorder
from ..stream.status import GpsdWatcher, describe_storage
from ..stream.testcalls import distance_m
from ..stream.wfbstats import WfbReceiver, find_adapter
from .surveyview import SurveyWindow

REPO = Path(__file__).resolve().parents[4]
THROTTLE_BITS = {0: "UNDER-VOLTAGE now", 1: "frequency capped now", 2: "THROTTLED now", 3: "soft temp limit now",
                 16: "under-voltage since boot", 17: "freq capped since boot", 18: "throttled since boot",
                 19: "soft temp limit since boot"}
METRICS_FIELDS = ["time", "unit", "dt", "frames", "frags", "frags_lost", "raw_loss_pct", "fec_recovered", "lost_after_fec",
                  "dec_err", "rssi", "rssi_min", "rssi_max", "snr", "snr_min", "snr_max", "pkts", "lost",
                  "stream_loss_pct", "late", "latency_ms", "test_pkts", "fec_k", "fec_n", "mcs", "core_volts",
                  "throttled", "temp", "tx_power", "channel", "rx_channel",
                  "buoy_lat", "buoy_lon", "laptop_lat", "laptop_lon", "ref_lat", "ref_lon", "distance_m"]
# wfb channels offered in the window (wfb-radio.sh --channel accepts a few more); US, no radar detection
CHANNELS = (1, 6, 11, 149, 153, 157, 161, 165)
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
        n = int(fmax / (self.fs / self.nfft)) + 1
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


def series_plot(title: str, units: str) -> pg.PlotWidget:
    w = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem(utcOffset=0)})
    w.setTitle(title, size="9pt")
    w.setLabel("left", units)
    w.showGrid(x=True, y=True, alpha=0.25)
    w.addLegend(offset=(5, 5), labelTextSize="8pt")
    w.setMouseEnabled(x=False, y=True)
    return w


def parse_buoys(hosts: list[str] | None, port: int | None = None, unit: str | None = None) -> list[tuple[str, str, int]]:
    """[(host, unit, radio port)] from --host values (repeatable or comma-separated; default drifter3).
    The unit is the number in the host name (drifter2 -> 2) and the radio port the unit, as wfb-tx.sh
    picks it; --port and --unit override them for a single buoy."""
    names = [h.strip() for v in (hosts or ["drifter3"]) for h in v.split(",") if h.strip()]
    if len(set(names)) != len(names):
        raise ValueError("a buoy is listed twice")
    if len(names) > 1 and (port is not None or unit):
        raise ValueError("--port and --unit are for a single buoy")
    out = []
    for h in names:
        u = unit or (h[len("drifter"):].lstrip("-_") if h.startswith("drifter") else h)
        p = port if port is not None else (int(u) if u.isdigit() else 0)
        out.append((h, u, p))
    if len({u for _, u, _ in out}) != len(out) or len({p for _, _, p in out}) != len(out):
        raise ValueError("each buoy needs its own unit and radio port")
    return out


BUOY_COLORS = ("#29b6f6", "#ec407a", "#9ccc65", "#ffa726")  # one per buoy in the plots (cycled)


class Buoy:
    """One buoy's link (its own wfb_rx on its radio port) and what the window keeps for it."""

    def __init__(self, host: str, unit: str, port: int, key: str, udp_port: int, colour: str):
        self.host, self.unit, self.port, self.colour = host, unit, port, colour
        self.wfb = WfbReceiver(key, port, dest_port=udp_port, block_timeout_ms=rx_block_timeout_ms())
        self.waterfall = Waterfall()
        self.playout = Playout()
        self.recorder: UnitRecorder | None = None
        self.prev_stats = None
        self.packet_s: float | None = None  # audio per packet (stream_tx --frame-ms), from the stream
        self.pos: tuple[float, float] | None = None
        self.pkt_hist: deque[tuple[float, int]] = deque(maxlen=8)  # (dt, packets) of recent ticks
        self.link_error = ""


class FieldTest(QMainWindow):
    def __init__(self, buoys: list[tuple[str, str, int]], udp_port: int, key: str, ref: str = ""):
        super().__init__()
        self.buoys = [Buoy(h, u, p, key, udp_port, BUOY_COLORS[i % len(BUOY_COLORS)])
                      for i, (h, u, p) in enumerate(buoys)]
        self.by_unit = {b.unit: b for b in self.buoys}
        self.multi = len(self.buoys) > 1
        self.setWindowTitle("Drifter field test: " + ", ".join(f"{b.host} (radio port {b.port})" for b in self.buoys))
        self.key = key
        # one receiver for all buoys (each wfb_rx forwards here; packets carry their unit). It waits up
        # to 6 s for a missing packet (wfb-ng repairs ~4 s FEC blocks); in-order packets pass at once
        self.rx = Receiver(udp_port, "127.0.0.1", latency_s=6.0)
        self.rx.start()
        self.laptop_gps = GpsdWatcher()  # only if the laptop runs gpsd with a GPS
        self.laptop_gps.start()
        self.player: Player | None = None
        self.source = self.buoys[0]   # whose audio Listen plays
        self.metrics_f = self.metrics_w = self.status_f = None
        self.rows: deque[dict] = deque(maxlen=3600 * len(self.buoys))  # one per buoy per second
        self.last_tick = time.time()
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
        self.record.setToolTip("Save per-second metrics (CSV, a row per buoy), the received audio and the status packets")
        self.record.toggled.connect(self.toggle_record)
        self.out_dir = QLineEdit(str(Path.home() / "Documents" / f"{datetime.now():%Y-%m-%d}-fieldtest"))
        browse = QPushButton("…")
        browse.clicked.connect(lambda: self.out_dir.setText(QFileDialog.getExistingDirectory(self, "Save to") or self.out_dir.text()))
        self.listen = QCheckBox("Listen")
        self.listen.toggled.connect(self.toggle_listen)
        self.source_box = QComboBox()
        for b in self.buoys:
            self.source_box.addItem(b.host, b.unit)
        self.source_box.setToolTip("Which buoy Listen plays")
        self.source_box.currentIndexChanged.connect(lambda _: self.set_source(self.source_box.currentData()))
        self.window_s = QComboBox()
        for label, s in (("2 min", 120), ("5 min", 300), ("15 min", 900), ("60 min", 3600)):
            self.window_s.addItem(label, s)
        self.window_s.setCurrentIndex(1)
        top = QHBoxLayout()
        for w in (self.link_b, self.link_state, QLabel("   "), self.record, self.out_dir, browse, self.listen,
                  *((self.source_box,) if self.multi else ()), QLabel("Plots:"), self.window_s):
            top.addWidget(w)
        top.setStretch(top.indexOf(self.out_dir), 1)  # the save folder takes the spare width

        # --- left: readouts (a column per buoy) and controls
        self.labels: dict[tuple[str, str], QLabel] = {}

        def box(title: str, keys: list[tuple[str, str]]) -> QGroupBox:
            g = QGroupBox(title)
            grid = QGridLayout(g)
            grid.setVerticalSpacing(1)
            grid.setContentsMargins(6, 4, 6, 4)
            row0 = 0
            if self.multi:
                for c, b in enumerate(self.buoys, 1):
                    grid.addWidget(QLabel(f"<b style='color:{b.colour}'>{b.host}</b>"), 0, c)
                row0 = 1
            for i, (k, label) in enumerate(keys, row0):
                grid.addWidget(QLabel(label), i, 0, Qt.AlignTop)
                for c, b in enumerate(self.buoys, 1):
                    lab = QLabel("-")
                    lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
                    lab.setWordWrap(True)
                    self.labels[(b.unit, k)] = lab
                    grid.addWidget(lab, i, c, Qt.AlignTop)
            for c in range(1, len(self.buoys) + 1):
                grid.setColumnStretch(c, 1)
            return g

        left = QVBoxLayout()
        left.addWidget(box("Radio link (wfb_rx)", [("rssi", "Signal"), ("snr", "SNR"), ("frames", "Frames"),
                                                   ("block", "FEC block"), ("raw", "On-air loss"),
                                                   ("fec", "FEC recovered"), ("lostfec", "Lost after FEC")]))
        left.addWidget(box("Audio stream", [("pkts", "Packets"), ("loss", "Loss"), ("late", "Too late"),
                                            ("latency", "Latency"), ("test", "Test call"), ("statusage", "Last status")]))
        left.addWidget(box("Buoy power", [("volts", "Core voltage"), ("throttled", "Power flags"),
                                          ("temp", "Temperature"), ("load", "CPU load"), ("disk", "Recording to"),
                                          ("rec", "Recorder")]))
        gps_box = box("Buoy GPS, clock and radio", [("fix", "Fix"), ("pos", "Position"), ("dist", "Distance"),
                                                     ("sync", "Clock"), ("radio", "Radio")])
        self.ref = QLineEdit(ref)
        self.ref.setPlaceholderText("lat, lon (blank: the laptop's GPS)")
        self.ref.setToolTip("Where distance is measured from when the laptop has no GPS fix")
        rl = QHBoxLayout()
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(QLabel("Reference"))
        rl.addWidget(self.ref, 1)
        for b in self.buoys:
            here = QPushButton(f"{b.host} is here" if self.multi else "Buoy is here")
            here.setToolTip("Use this buoy's current position as the reference (start the range test next to it)")
            here.clicked.connect(lambda _=False, b=b: b.pos and self.ref.setText(f"{b.pos[0]:.6f}, {b.pos[1]:.6f}"))
            rl.addWidget(here)
        gl = gps_box.layout()
        gl.addLayout(rl, gl.rowCount(), 0, 1, len(self.buoys) + 1)
        left.addWidget(gps_box)

        # which buoys the test call, power and profile go to (the channel always goes to all of them)
        self.target = QComboBox()
        if self.multi:
            self.target.addItem("all buoys", ",".join(b.host for b in self.buoys))
        for b in self.buoys:
            self.target.addItem(b.host, b.host)
        self.target.setToolTip("Where Test calls, Power and Profile are sent. Test calls sent to all buoys start at "
                               "the same GPS time on each.")
        if self.multi:
            tl = QHBoxLayout()
            tl.addWidget(QLabel("Send test calls and settings to"))
            tl.addWidget(self.target, 1)
            left.addLayout(tl)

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

        pw = QGroupBox("Buoy link settings (over ssh)")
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
            "Retunes every buoy and this laptop: the buoys over ssh first (the radio link is one-way), then this "
            "laptop's adapter (as root: you may be asked for your password). All buoys share the laptop's one "
            "adapter, so they must all be on the same channel. Saved, so they stay on it after a reboot.\n"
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
        extra = 230 * (len(self.buoys) - 1)  # a readout column per buoy
        left_w.setMinimumWidth(400 + extra)
        left_w.setMaximumWidth(460 + extra)

        # --- right: a spectrogram per buoy, and plots
        self.fmax = QComboBox()
        for f in (250, 500, 1000, 2000, 4000):
            self.fmax.addItem(f"{f} Hz", f)
        self.fmax.setCurrentIndex(2)
        self.contrast = QDoubleSpinBox(decimals=0, minimum=5, maximum=60, value=30, suffix=" dB")
        self.smooth = QDoubleSpinBox(decimals=1, minimum=0, maximum=8, singleStep=0.5, value=3.0, suffix=" s")
        self.smooth.setToolTip("Show and play the audio this long after it was captured, so it scrolls smoothly: the "
                               "robust link delivers it in ~2 s bursts. 0 = as it arrives; ~4.5 s also hides the pause while "
                               "a block is repaired. Recording is not delayed.")
        self.smooth.valueChanged.connect(lambda v: [setattr(b.playout, "delay", v) for b in self.buoys])
        sbar = QHBoxLayout()
        for w in (QLabel("<b>Spectrogram</b> (last 30 s; black = dropped audio)"), QLabel("Max freq"), self.fmax,
                  QLabel("Smoothing"), self.smooth,
                  QLabel("Contrast"), self.contrast):
            sbar.addWidget(w)
        sbar.addStretch()
        self.specs: dict[str, pg.PlotWidget] = {}
        self.imgs: dict[str, pg.ImageItem] = {}
        specs_row = QHBoxLayout()
        specs_row.setContentsMargins(0, 0, 0, 0)
        for b in self.buoys:
            sp = self.specs[b.unit] = pg.PlotWidget()
            if self.multi:
                sp.setTitle(f"<span style='color:{b.colour}'>{b.host}</span>", size="9pt")
            sp.setLabel("left", "Hz")
            sp.setLabel("bottom", "seconds ago (plus the smoothing delay)")
            sp.setMouseEnabled(x=False, y=False)
            sp.setMinimumHeight(220)
            img = self.imgs[b.unit] = pg.ImageItem(axisOrder="row-major")
            img.setColorMap(pg.colormap.get("magma"))
            sp.addItem(img)
            specs_row.addWidget(sp)
        specs_w = QWidget()
        specs_w.setLayout(specs_row)

        self.plots = {k: series_plot(t, u) for k, t, u in (
            ("rssi", "Signal strength", "dBm"), ("snr", "SNR", "dB"), ("loss", "Packet loss", "%"),
            ("fec", "Error correction", "packets/s"), ("pkts", "Stream", "packets/s, s"),
            ("power", "Buoy core voltage / temperature", "V, °C/50"), ("dist", "Distance to buoy", "m"))}
        # signal against distance (all history, not a time axis)
        self.plots["rssi_dist"] = w = pg.PlotWidget()
        w.setTitle("Signal vs distance", size="9pt")
        w.setLabel("left", "dBm")
        w.setLabel("bottom", "m")
        w.showGrid(x=True, y=True, alpha=0.25)
        w.addLegend(offset=(5, 5), labelTextSize="8pt")
        # one buoy: a colour per curve; several: a colour per buoy, the line style telling its curves apart
        curves = (("rssi", "rssi", "avg", "#29b6f6", 1.5, Qt.SolidLine),
                  ("rssi_min", "rssi", "min", "#29b6f6", 1, Qt.DotLine),
                  ("snr", "snr", "avg", "#66bb6a", 1.5, Qt.SolidLine),
                  ("snr_min", "snr", "min", "#66bb6a", 1, Qt.DotLine),
                  ("raw_loss", "loss", "on air", "#ffa726", 1, Qt.DashLine),
                  ("stream_loss", "loss", "after FEC", "#ef5350", 2, Qt.SolidLine),
                  ("fec", "fec", "recovered", "#ab47bc", 1.5, Qt.SolidLine),
                  ("lostfec", "fec", "lost", "#ef5350", 1.5, Qt.DashLine),
                  ("pps", "pkts", "packets/s", "#26a69a", 1.5, Qt.SolidLine),
                  ("latency", "pkts", "latency s", "#bdbdbd", 1, Qt.DotLine),
                  ("volts", "power", "core V", "#ffee58", 1.5, Qt.SolidLine),
                  ("temp", "power", "temp/50", "#ff7043", 1, Qt.DashLine),
                  ("dist", "dist", "distance", "#8d6e63", 2, Qt.SolidLine))
        self.curves: dict[tuple[str, str], pg.PlotDataItem] = {}
        for b in self.buoys:
            for key, plot, name, colour, width, style in curves:
                self.curves[(b.unit, key)] = self.plots[plot].plot(
                    name=f"{b.host} {name}" if self.multi else name,
                    pen=pg.mkPen(b.colour if self.multi else colour, width=width, style=style))
            # by the band the laptop heard it on, to compare the two: 5 GHz dots, 2.4 GHz triangles
            for key, sym, name, colour in (("rssi_dist_5", "o", "5 GHz", "#29b6f6"), ("rssi_dist_24", "t", "2.4 GHz", "#ffa726")):
                c = pg.mkColor(b.colour if self.multi else colour)
                c.setAlpha(130)
                self.curves[(b.unit, key)] = self.plots["rssi_dist"].plot(
                    name=f"{b.host} {name}" if self.multi else name, pen=None, symbol=sym, symbolSize=5,
                    symbolPen=None, symbolBrush=pg.mkBrush(c))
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
        split.setSizes([400 + extra, 1400 - extra])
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
        return any(b.wfb.running for b in self.buoys)

    def toggle_link(self) -> None:
        """Start a wfb_rx per buoy (all on the laptop's one adapter), or stop them if any is running."""
        if self.links_running():
            for b in self.buoys:
                b.wfb.stop()
        else:
            msgs = []
            for b in self.buoys:
                try:
                    b.wfb.start()
                    b.link_error = ""
                except RuntimeError as e:
                    b.link_error = str(e)
                    msgs.append(f"{b.host}: {e}")
            if msgs:
                self.statusBar().showMessage(f"Radio link not started: {'; '.join(msgs)}. (Packets sent to UDP port "
                                             f"{self.rx.port} by other means still show.)")
        self.link_b.setText("Stop link" if self.links_running() else "Start link")
        self._show_link_state()

    def surveying(self) -> bool:
        return self.survey_w is not None and self.survey_w.runner.running

    def _show_link_state(self) -> None:
        ports = [str(b.port) for b in self.buoys if b.wfb.running]
        ch = " (channel survey running)" if self.surveying() else \
            f", channel {channel_label(self.rx_channel)}" if self.rx_channel else ""
        self.link_state.setText(f"wfb_rx on {find_adapter()}, radio port{'s' if len(ports) > 1 else ''} "
                                f"{', '.join(ports)}{ch}" if ports else "link stopped")

    def _read_rx_channel(self) -> None:
        self.rx_channel = iface_channel(find_adapter())
        self._show_link_state()

    def toggle_record(self, on: bool) -> None:
        if on:
            d = Path(self.out_dir.text())
            d.mkdir(parents=True, exist_ok=True)
            for b in self.buoys:
                b.recorder = UnitRecorder(str(d), b.unit)  # d/unit<U>/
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
            for b in self.buoys:
                if b.recorder:
                    b.recorder.close()
                b.recorder = None
            self.metrics_f = self.metrics_w = self.status_f = None
            self.statusBar().showMessage("Recording stopped")

    def toggle_listen(self, on: bool) -> None:
        if not on and self.player:
            self.player.close()
            self.player = None

    def set_source(self, unit: str | None) -> None:
        """Listen to another buoy (the player restarts on its stream)."""
        b = self.by_unit.get(unit)
        if b is None or b is self.source:
            return
        self.source = b
        if self.player:
            self.player.close()
            self.player = None

    # --- commands over ssh ----------------------------------------------------------

    def targets(self) -> str:
        """The buoys the test call, power and profile controls go to (comma-separated hosts)."""
        return self.target.currentData()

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
        self.cmd_msg.setText(f"test call: sending to {self.targets()}…")
        self.runner.run("test call", [sys.executable, "-m", "tdoa.stream.testcalls", *args, "--hosts", self.targets()])

    def set_power(self) -> None:
        value = "default" if self.power_default.isChecked() else str(self.power.value())
        self.cmd_msg.setText(f"power: sending to {self.targets()}…")
        self.runner.run("power", [str(REPO / "src" / "wfb-radio.sh"), "--power", value, "--hosts", self.targets()])

    def set_profile(self) -> None:
        self.cmd_msg.setText(f"profile: sending to {self.targets()}…")
        self.runner.run("profile", [str(REPO / "src" / "wfb-radio.sh"), "--profile", self.profile.currentText(),
                                    "--hosts", self.targets()])

    def open_survey(self) -> None:
        if self.survey_w is None:
            self.survey_w = SurveyWindow(as_root, on_done=self._read_rx_channel)
        self.survey_w.show()
        self.survey_w.raise_()
        self.survey_w.activateWindow()

    def set_channel(self) -> None:
        ch = str(self.channel.currentData())
        script = str(REPO / "src" / "wfb-radio.sh")
        hosts = ",".join(b.host for b in self.buoys)
        self.cmd_msg.setText(f"channel: retuning {hosts}, then this laptop…")
        # the buoys first: once they have moved, the laptop must follow, and they are only reachable over ssh
        self.runner.run("channel", [script, "--channel", ch, "--hosts", hosts],
                        ("laptop", lambda: as_root([script, "--channel", ch])))

    def _command_done(self, tag: str, text: str) -> None:
        self.cmd_msg.setText(f"{tag}: {text}")
        if tag == "channel":
            self._read_rx_channel()

    # --- data ------------------------------------------------------------------------

    def _drain(self) -> None:
        n = 0
        while n < 1000:
            try:
                blk = self.rx.blocks.get_nowait()
            except queue.Empty:
                break
            n += 1
            b = self.by_unit.get(blk.unit)
            if b is None:
                continue
            if blk.valid:
                b.packet_s = blk.samples.size / blk.fs
            if b.recorder:
                b.recorder.write(blk)
            b.playout.put(blk)
        now = time.time()
        for b in self.buoys:
            for blk in b.playout.get(now):
                b.waterfall.push(blk.samples, blk.valid, blk.fs)
                if b is self.source and self.listen.isChecked() and blk.valid:  # gaps: the player already played silence
                    if self.player is None:
                        self.player = Player(DEFAULT_PLAY_CMD, int(round(blk.fs)))
                    if not self.player.write(blk.samples):
                        self.listen.setChecked(False)
                        self.statusBar().showMessage(f"Listen: the audio player exited ({DEFAULT_PLAY_CMD.split()[0]})")
        while not self.rx.statuses.empty():
            u, st, t = self.rx.statuses.get()
            if self.status_f and u in self.by_unit:
                self.status_f.write(json.dumps({"arrival": round(t, 3), "unit": u, **st}) + "\n")
                self.status_f.flush()
        fmax, contrast = float(self.fmax.currentData()), self.contrast.value()
        for b in self.buoys:
            res = b.waterfall.image(fmax, contrast)
            if res is None:
                continue
            img, ftop = res
            wf = b.waterfall
            self.imgs[b.unit].setImage(img, autoLevels=False, levels=(0, contrast))
            self.imgs[b.unit].setRect(QRectF(-wf.span, 0, wf.span, ftop))
            self.specs[b.unit].setXRange(-wf.span, 0, padding=0)
            self.specs[b.unit].setYRange(0, ftop, padding=0)

    def _set(self, b: Buoy, key: str, text: str, colour: str | None = None) -> None:
        lab = self.labels[(b.unit, key)]
        lab.setText(text)
        lab.setStyleSheet(f"color: {COLORS[colour]}; font-weight: bold" if colour else "")

    def _tick(self) -> None:
        now = time.time()
        dt, since = now - self.last_tick, self.last_tick
        self.last_tick = now
        self.ticks += 1
        if self.ticks % 5 == 0:  # iw takes a few ms
            self._read_rx_channel()
        stats = self.rx.stats()
        rows = [self._tick_buoy(b, now, dt, since, stats.get(b.unit)) for b in self.buoys]
        self.rows.extend(rows)
        self._plot(now)
        if self.metrics_f:
            if self.metrics_w is None:
                self.metrics_w = csv.DictWriter(self.metrics_f, fieldnames=METRICS_FIELDS, extrasaction="ignore")
                if self._metrics_new:
                    self.metrics_w.writeheader()
            self.metrics_w.writerows(rows)
            self.metrics_f.flush()

    def _tick_buoy(self, b: Buoy, now: float, dt: float, since: float, stats) -> dict:
        """One buoy's readouts for the last second; its row of metrics."""
        row = {"time": round(now, 3), "unit": b.unit, "dt": round(dt, 3), "rx_channel": self.rx_channel}

        # radio link
        secs = b.wfb.since(since)
        if secs:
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
                    self._set(b, "rssi", f"{last.rssi[1]} dBm: saturated, not a real reading (too close or too much power)", "warn")
                else:
                    self._set(b, "rssi", f"{last.rssi[1]} dBm (min {last.rssi[0]}, max {last.rssi[2]})")
                self._set(b, "snr", f"{last.snr[1]} dB (min {last.snr[0]})", "ok" if last.snr[1] > 15 else "warn" if last.snr[1] > 8 else "bad")
            else:
                self._set(b, "rssi", "no frames heard", "bad")
                self._set(b, "snr", "-")
            raw = 100 * frags_lost / frags if frags else None
            row["raw_loss_pct"] = raw
            self._set(b, "frames", f"{frames / dt:.0f}/s" + (f", {row['dec_err']} undecryptable (wrong key?)" if row["dec_err"] else ""))
            self._set(b, "raw", f"{raw:.1f}%" if raw is not None else "-", None if raw is None else "ok" if raw < 5 else "warn" if raw < 25 else "bad")
            self._set(b, "fec", f"{fec / dt:.1f}/s")
            self._set(b, "lostfec", f"{lost / dt:.1f}/s", "ok" if lost == 0 else "bad")
            if last.fec:
                k, n = last.fec
                audio = f" (~{k * b.packet_s:.1f} s of audio)" if b.packet_s else ""
                self._set(b, "block", f"{k}/{n}{audio}" + (f", MCS {last.mcs}" if last.mcs is not None else ""))
                row.update(fec_k=k, fec_n=n)
            if last.mcs is not None:
                row["mcs"] = last.mcs
        elif b.wfb.running:
            self._set(b, "rssi", "no report from wfb_rx", "warn")
        else:
            msg = b.wfb.lines[-1] if b.wfb.lines else (b.link_error or "link stopped")
            self._set(b, "rssi", msg, "bad" if b.link_error or b.wfb.lines else "dim")

        # audio stream
        if stats is not None:
            p = b.prev_stats
            rec = stats.received - (p.received if p else 0)
            lost = stats.lost - (p.lost if p else 0)
            test = stats.test - (p.test if p else 0)
            late = stats.late - (p.late if p else 0)
            loss = 100 * lost / max(1, rec + lost) if (rec + lost) else None
            lat = sorted(stats.latency[-max(1, rec):]) if stats.latency and rec else []
            med = 1e3 * lat[len(lat) // 2] if lat else None
            row.update(pkts=rec, lost=lost, stream_loss_pct=loss, latency_ms=med, test_pkts=test, late=late)
            self._set(b, "late", f"{late} (arrived after their gap was filled)" if late else "0", "warn" if late else None)
            # averaged over 8 s: with big FEC blocks the audio comes in bursts (wfb_tx holds it while it
            # paces out recovery packets), so a single second can be empty on a healthy link
            b.pkt_hist.append((dt, rec))
            rate = sum(n for _, n in b.pkt_hist) / sum(d for d, _ in b.pkt_hist)
            expect = 1 / b.packet_s if b.packet_s else 25.0
            self._set(b, "pkts", f"{rate:.0f}/s over {sum(d for d, _ in b.pkt_hist):.0f} s (expect {expect:.0f})",
                      "ok" if rate > 0.9 * expect else "warn" if rate else "bad")
            self._set(b, "loss", f"{loss:.1f}%" if loss is not None else "-", None if loss is None else "ok" if loss < 1 else "warn" if loss < 10 else "bad")
            self._set(b, "latency", f"{med:.0f} ms (laptop clock)" if med is not None else "-")
            b.prev_stats = stats

        # status from the buoy
        st, at = self.rx.status.get(b.unit, (None, None))
        if st:
            age = now - at
            self._set(b, "statusage", f"{age:.0f} s ago", "ok" if age < 12 else "bad")
            pi, gps, ch, rec_ = st.get("pi") or {}, st.get("gps") or {}, st.get("chrony") or {}, st.get("rec") or {}
            if "volts" in pi:
                self._set(b, "volts", f"{pi['volts']:.3f} V")
                row["core_volts"] = pi["volts"]
            text, col = throttle_text(pi.get("throttled"))
            self._set(b, "throttled", text, col)
            row["throttled"] = pi.get("throttled")
            if "temp" in pi:
                self._set(b, "temp", f"{pi['temp']:.1f} °C", "ok" if pi["temp"] < 60 else "warn" if pi["temp"] < 75 else "bad")
                row["temp"] = pi["temp"]
            self._set(b, "load", f"{pi.get('load', '-')}")
            store_text, store_ok = describe_storage(st)
            self._set(b, "disk", store_text, "ok" if store_ok else "bad")
            self._set(b, "rec", f"file {rec_.get('file', '-')}, {rec_.get('xruns', 0)} overruns" if rec_ else "no audio",
                      "ok" if rec_ and not rec_.get("xruns") else "bad")
            mode = gps.get("mode", 0)
            sats = gps.get("sats")
            # gpsd doesn't always report how many it sees (0), only how many it uses
            seen = f"{sats[0]} of {sats[1]} satellites" if sats and sats[1] >= sats[0] > 0 else f"{sats[0]} satellites" if sats else ""
            self._set(b, "fix", f"{mode}D" + (f", {seen}" if seen else ""), "ok" if mode >= 2 else "bad")
            if "lat" in gps and mode >= 2:
                b.pos = (gps["lat"], gps["lon"])
                self._set(b, "pos", f"{gps['lat']:.6f}, {gps['lon']:.6f}")
                row.update(buoy_lat=gps["lat"], buoy_lon=gps["lon"])
                t = self.laptop_gps.tpv
                fixed = parse_latlon(self.ref.text())
                if t and t.get("mode", 0) >= 2 and "lat" in t:
                    d = distance_m((t["lat"], t["lon"]), b.pos)
                    self._set(b, "dist", f"{d:.0f} m (from the laptop's GPS)")
                    row.update(distance_m=round(d, 1), laptop_lat=t["lat"], laptop_lon=t["lon"])
                elif fixed:
                    d = distance_m(fixed, b.pos)
                    self._set(b, "dist", f"{d:.0f} m (from the reference)")
                    row.update(distance_m=round(d, 1), ref_lat=fixed[0], ref_lon=fixed[1])
                else:
                    self._set(b, "dist", "- (set a reference below, or run gpsd with a USB GPS on the laptop)", "dim")
            elif "lat" not in gps:
                self._set(b, "dist", "- (buoy has no GPS fix)", "dim")
            self._set(b, "sync", "locked to PPS" if ch.get("locked") else f"{ch.get('ref', '?')} {ch.get('leap', '')}",
                      "ok" if ch.get("locked") else "bad")
            radio = st.get("radio") or {}
            if radio:
                ch = radio.get("ch")
                if ch and self.rx_channel and ch != self.rx_channel and not self.surveying():
                    self._set(b, "radio", f"buoy on {channel_label(ch)}, laptop on {channel_label(self.rx_channel)}: "
                                          "they can't hear each other (Channel: Set retunes both)", "bad")
                else:
                    self._set(b, "radio", radio_text(radio), None if radio.get("mode") == "monitor" else "bad")
                row.update(tx_power=radio.get("power"), channel=ch)
            else:
                self._set(b, "radio", "not reported (update the buoy: ./push.sh)", "dim")
            test_ = st.get("test")
            self._set(b, "test", f"{test_['call']} ({row.get('test_pkts', 0) / dt:.0f} pkts/s)" if test_ else "off")
        else:
            self._set(b, "statusage", "no status yet", "bad")
        return row

    def _plot(self, now: float) -> None:
        span = float(self.window_s.currentData())
        top = 0.0
        for b in self.buoys:
            rows = [r for r in self.rows if r["unit"] == b.unit and r["time"] > now - span]
            t = np.array([r["time"] for r in rows])
            col = lambda k: np.array([np.nan if r.get(k) is None else float(r[k]) for r in rows])
            c = lambda key: self.curves[(b.unit, key)]
            for key, field_ in (("rssi", "rssi"), ("rssi_min", "rssi_min"), ("snr", "snr"), ("snr_min", "snr_min"),
                                ("raw_loss", "raw_loss_pct"), ("stream_loss", "stream_loss_pct"),
                                ("volts", "core_volts"), ("dist", "distance_m")):
                c(key).setData(t, col(field_), connect="finite")
            # counts per update, as rates: updates can come late (they did when playback blocked the GUI)
            dt = np.nan_to_num(col("dt"), nan=1.0).clip(0.2)
            for key, field_ in (("fec", "fec_recovered"), ("lostfec", "lost_after_fec"), ("pps", "pkts")):
                c(key).setData(t, col(field_) / dt, connect="finite")
            c("latency").setData(t, col("latency_ms") / 1e3, connect="finite")
            c("temp").setData(t, col("temp") / 50, connect="finite")
            pts = {"rssi_dist_5": [], "rssi_dist_24": []}
            for r in self.rows:
                if r["unit"] == b.unit and r.get("distance_m") is not None and r.get("rssi") is not None:
                    ch = r.get("rx_channel") or r.get("channel") or 165
                    pts["rssi_dist_24" if ch <= 14 else "rssi_dist_5"].append((r["distance_m"], r["rssi"]))
            for key, p in pts.items():
                c(key).setData([x for x, _ in p], [y for _, y in p])
            losses = np.concatenate([col("raw_loss_pct"), col("stream_loss_pct")])
            if np.isfinite(losses).any():
                top = max(top, float(np.nanmax(losses)))
        self.plots["loss"].setYRange(0, max(5.0, 1.1 * top), padding=0)  # 0-5 % at least, never negative
        self.plots["rssi"].setXRange(now - span, now, padding=0)

    def closeEvent(self, e) -> None:
        self.fast.stop()
        self.slow.stop()
        for b in self.buoys:
            b.wfb.stop()
        if self.survey_w:
            self.survey_w.close()  # stops a running survey, which retunes back
        if self.record.isChecked():
            self.toggle_record(False)
        if self.player:
            self.player.close()
        self.rx.stop()
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-fieldtest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", action="append", metavar="HOST",
                    help="buoy to receive (repeatable, or comma-separated: --host drifter2,drifter3; default drifter3); "
                         "test calls and settings go to it over ssh")
    ap.add_argument("--port", type=int, help="its wfb-ng radio port, for a single buoy (default: the unit number in --host)")
    ap.add_argument("--unit", help="its unit id in the stream, for a single buoy (default: from --host)")
    ap.add_argument("--udp-port", type=int, default=5600)
    ap.add_argument("--key", default=str(Path.home() / ".config/drifter/wfb/gs.key"))
    ap.add_argument("--ref", default="", metavar="LAT,LON",
                    help="measure distance from here when the laptop has no GPS (can be changed in the window)")
    a = ap.parse_args(argv)
    if a.ref and parse_latlon(a.ref) is None:
        ap.error("--ref must be LAT,LON in degrees")
    try:
        buoys = parse_buoys(a.host, a.port, a.unit)
    except ValueError as e:
        ap.error(str(e))
    pg.setConfigOptions(imageAxisOrder="row-major", antialias=True)
    app = QApplication(sys.argv[:1])
    w = FieldTest(buoys, a.udp_port, a.key, a.ref)
    avail = app.primaryScreen().availableGeometry()
    w.resize(min(1800 + 230 * (len(buoys) - 1), avail.width()), min(980, avail.height() - 40))  # room for the title bar
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
