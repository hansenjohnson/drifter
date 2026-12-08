"""Channel survey window of the field test GUI: how busy each Wi-Fi channel is at the laptop.

Runs tdoa/receive/survey.py as root (it hops the wfb adapter over the channels and listens on each)
and shows, as each channel comes in, the airtime of the Wi-Fi frames heard there, the networks and how
strong they are, and our own wfb-ng frames apart.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

import pyqtgraph as pg
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QDoubleSpinBox, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ..receive import survey
from ..receive.wfbstats import find_adapter

SCRIPT = Path(survey.__file__).resolve()
LEVELS = ((5.0, "#2e7d32"), (20.0, "#ef6c00"), (float("inf"), "#c62828"))  # airtime % -> colour
OURS = "#29b6f6"
COLUMNS = ("Ch", "MHz", "Busy", "Frames/s", "Transmitters", "Strongest", "Networks (dBm, strongest first)", "Our wfb link")


def level_colour(pct: float) -> str:
    return next(c for top, c in LEVELS if pct < top)


def bar_positions(channels: list[int]) -> dict[int, int]:
    """x position of each channel's bar: in order, with a gap between the 2.4 and 5 GHz bands."""
    return {ch: i + (1 if ch > 14 and any(c <= 14 for c in channels) else 0) for i, ch in enumerate(channels)}


def networks_text(nets: list[dict], n: int = 5) -> str:
    out = ", ".join(f"{x['ssid'] or '(hidden)'} {x['rssi'] if x['rssi'] is not None else '?'}" for x in nets[:n])
    return out + (f" +{len(nets) - n} more" if len(nets) > n else "")


def quietest(results: dict[int, dict]) -> str:
    """'quietest: 2.4 GHz 9 (0.9 %), 5 GHz 149 (0.1 %)' over the channels surveyed."""
    parts = []
    for name, inband in (("2.4 GHz", lambda c: c <= 14), ("5 GHz", lambda c: c > 14)):
        ok = [r for c, r in results.items() if inband(c) and r.get("busy_pct") is not None]
        if ok:
            r = min(ok, key=lambda r: r["busy_pct"])
            parts.append(f"{name} {r['ch']} ({r['busy_pct']:.1f} %)")
    return "Quietest: " + ", ".join(parts) if parts else ""


class SurveyRunner(QObject):
    """Runs the survey in a thread and passes on each JSON line; stop() closes its stdin (it then stops and retunes)."""
    result = Signal(dict)
    finished = Signal(int, str)  # exit code, error text

    def __init__(self):
        super().__init__()
        self.proc: subprocess.Popen | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None

    def start(self, argv: Callable[[], list[str]]) -> None:
        self.proc = True  # running from now (the real Popen comes in the thread)

        def go():
            rc, err = 1, ""
            try:
                cmd = argv()
                p = self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE, text=True, bufsize=1)
                for line in p.stdout:
                    try:
                        self.result.emit(json.loads(line))
                    except ValueError:
                        pass
                err = p.stderr.read().strip()
                rc = p.wait()
                if rc in (126, 127) and cmd[0] == "pkexec":
                    err = "not run: the password prompt was cancelled"
            except OSError as e:
                err = f"failed: {e}"
            finally:
                self.proc = None
            self.finished.emit(rc, err)
        threading.Thread(target=go, daemon=True, name="survey").start()

    def stop(self) -> None:
        p = self.proc
        if isinstance(p, subprocess.Popen) and p.stdin:
            try:
                p.stdin.close()
            except OSError:
                pass


class SurveyWindow(QWidget):
    def __init__(self, as_root: Callable[[list[str]], list[str]], on_done: Callable[[], None] = lambda: None,
                 parent: QWidget | None = None):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle("Channel survey (at the laptop)")
        self.as_root, self.on_done = as_root, on_done
        self.runner = SurveyRunner()
        self.runner.result.connect(self._result)
        self.runner.finished.connect(self._finished)
        self.results: dict[int, dict] = {}
        self.channels: list[int] = []
        self.pos: dict[int, int] = {}
        self.rows: dict[int, int] = {}
        self.home: int | None = None
        self.done: dict | None = None
        self.error = ""

        self.dwell = QDoubleSpinBox(decimals=1, minimum=0.5, maximum=10, singleStep=0.5, value=1.0, suffix=" s")
        self.dwell.setToolTip("How long to listen on each channel: longer catches bursty traffic better")
        self.go = QPushButton("Start survey")
        self.go.clicked.connect(self.toggle)
        self.status = QLabel("Not run yet")
        self.status.setWordWrap(True)
        top = QHBoxLayout()
        for w in (QLabel("Listen"), self.dwell, QLabel("per channel"), self.go):
            top.addWidget(w)
        top.addWidget(self.status, 1)
        note = QLabel(
            "Hops this laptop's wfb adapter over the wfb channels and adds up the airtime of the Wi-Fi frames it decodes "
            "on each: a lower bound on how busy the channel is (Bluetooth and other non-Wi-Fi signals aren't seen; on "
            "2.4 GHz a network also shows on its neighbouring channels, and \"?\" = no signal strength: the driver gives "
            "none for 1-11 Mbit/s frames, which most 2.4 GHz beacons use). Our buoys' frames are counted apart (blue). "
            "While it runs the link is off its channel, so the buoys' audio drops out; then the adapter goes back. "
            "Needs root (asks for your password).")
        note.setWordWrap(True)
        note.setStyleSheet("color: #9e9e9e")

        self.plot = pg.PlotWidget()
        self.plot.setTitle("Airtime of decoded Wi-Fi frames (2.4 GHz left, 5 GHz right)", size="9pt")
        self.plot.setLabel("left", "% of the time")
        self.plot.setLabel("bottom", "channel")
        self.plot.showGrid(y=True, alpha=0.25)
        self.plot.setMouseEnabled(x=False, y=False)
        self.bars = pg.BarGraphItem(x=[0], height=[0], width=0.7, brushes=[pg.mkBrush(0, 0, 0, 0)])
        self.ours = pg.BarGraphItem(x=[0], y0=[0], height=[0], width=0.7, brush=pg.mkBrush(OURS))
        self.plot.addItem(self.bars)
        self.plot.addItem(self.ours)
        key = QLabel(f"<span style='color:{LEVELS[0][1]}'>■</span> under 5 %  "
                     f"<span style='color:{LEVELS[1][1]}'>■</span> 5-20 %  "
                     f"<span style='color:{LEVELS[2][1]}'>■</span> over 20 %  "
                     f"<span style='color:{OURS}'>■</span> our wfb link")
        self.best = QLabel()
        self.best.setStyleSheet("font-weight: bold")
        keys = QHBoxLayout()
        keys.addWidget(key)
        keys.addStretch()
        keys.addWidget(self.best)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        h = self.table.horizontalHeader()
        for i in range(len(COLUMNS)):
            h.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(6, QHeaderView.Stretch)

        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(note)
        lay.addWidget(self.plot, 2)
        lay.addLayout(keys)
        lay.addWidget(self.table, 3)
        self.resize(1100, 760)

    # --- running ------------------------------------------------------------------

    def toggle(self) -> None:
        if self.runner.running:
            self.runner.stop()
            self.status.setText("Stopping (retuning back)…")
            return
        self.results, self.done, self.error = {}, None, ""
        self._layout(list(survey.CHANNELS))
        d = self.dwell.value()
        iface = find_adapter()
        cmd = [sys.executable, "-I", str(SCRIPT), "--json", "--stop-on-eof", "--dwell", f"{d:g}"]
        cmd += ["--iface", iface] if iface else []
        self.runner.start(lambda: self.as_root(cmd))
        self.go.setText("Stop")
        self.dwell.setEnabled(False)
        n = len(survey.CHANNELS)
        self._status(f"Waiting for the password prompt, then about {n * (d + 0.1):.0f} s for {n} channels "
                     "(the buoys' audio drops out meanwhile)…")

    def _status(self, text: str, colour: str | None = None) -> None:
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {colour}; font-weight: bold" if colour else "")

    def _layout(self, channels: list[int]) -> None:
        self.channels = channels
        self.pos = bar_positions(channels)
        self.plot.getAxis("bottom").setTicks([[(self.pos[c], str(c)) for c in channels]])
        self.plot.setXRange(-0.7, max(self.pos.values()) + 0.7, padding=0)
        self.table.setRowCount(len(channels))
        self.rows = {c: i for i, c in enumerate(channels)}
        for c, i in self.rows.items():
            for col, text in enumerate((str(c), str(survey.channel_mhz(c)), "", "", "", "", "", "")):
                self.table.setItem(i, col, QTableWidgetItem(text))
        self._draw()

    def _result(self, obj: dict) -> None:
        if "start" in obj:
            self.home = obj["start"].get("channel")
            self._layout(obj["start"]["channels"])
        elif "done" in obj:
            self.done = obj["done"]
        elif "ch" in obj:
            self.results[obj["ch"]] = obj
            self._row(obj)
            self._draw()
            i = self.channels.index(obj["ch"]) + 1 if obj["ch"] in self.channels else len(self.results)
            self._status(f"Surveying: channel {obj['ch']} done ({i} of {len(self.channels)})…")
        elif "error" in obj:
            self.error = obj["error"]

    def _row(self, r: dict) -> None:
        i = self.rows.get(r["ch"])
        if i is None:
            return
        if "error" in r:
            self.table.setItem(i, 6, QTableWidgetItem(f"could not tune: {r['error']}"))
            return
        w = r["wfb"]
        ours = (f"port {', '.join(map(str, w['ports']))}: {w['frames'] / r['dwell']:.0f}/s, {w['rssi_median']} dBm, "
                f"{w['busy_pct']:.1f} %" if w["frames"] else "")
        texts = (f"{r['busy_pct']:.1f} %", f"{r['frames'] / r['dwell']:.0f}", str(r["transmitters"]),
                 f"{r['rssi_max']} dBm" if r["rssi_max"] is not None else "-", networks_text(r["networks"]), ours)
        for col, text in enumerate(texts, start=2):
            item = QTableWidgetItem(text)
            if col == 6 and r["networks"]:
                item.setToolTip("\n".join(f"{n['ssid'] or '(hidden)'}  {n['bssid']}  {n['rssi']} dBm" for n in r["networks"]))
            self.table.setItem(i, col, item)
        self.table.item(i, 2).setForeground(QColor(level_colour(r["busy_pct"])))

    def _draw(self) -> None:
        ok = [r for r in self.results.values() if "error" not in r and r["ch"] in self.pos]
        if not ok:
            self.bars.setOpts(x=[0], height=[0], brushes=[pg.mkBrush(0, 0, 0, 0)])
            self.ours.setOpts(x=[0], y0=[0], height=[0])
            self.plot.setYRange(0, 5, padding=0)
            return
        x = [self.pos[r["ch"]] for r in ok]
        other = [r["busy_pct"] for r in ok]
        mine = [r["wfb"]["busy_pct"] or 0 for r in ok]
        self.bars.setOpts(x=x, height=other, brushes=[pg.mkBrush(level_colour(v)) for v in other])
        self.ours.setOpts(x=x, y0=other, height=mine)
        self.plot.setYRange(0, max(5.0, 1.1 * max(a + b for a, b in zip(other, mine))), padding=0)

    def _finished(self, rc: int, err: str) -> None:
        self.go.setText("Start survey")
        self.dwell.setEnabled(True)
        self.best.setText(quietest(self.results))
        restored = (self.done or {}).get("restored")
        if self.error or (err and not self.done):
            self._status(self.error or err, "#c62828")
        elif self.done and self.home is not None and restored != self.home:
            self._status(f"Adapter NOT back on channel {self.home} (now {restored}): the link is down until it is "
                         "(Channel: Set in the main window)", "#c62828")
        else:
            stopped = "Stopped" if (self.done or {}).get("stopped") else "Done"
            self._status(f"{stopped}: {len(self.results)} channels; adapter back on {restored}", "#2e7d32")
        self.on_done()

    def closeEvent(self, e) -> None:
        self.runner.stop()  # it retunes back as it stops
        super().closeEvent(e)
