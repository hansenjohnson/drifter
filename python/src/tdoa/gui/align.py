"""tdoa-align: line up multi-drifter events by hand, to get ground truth for the TDOA algorithms.

    uv run --extra gui tdoa-align events/ --recordings ~/Documents/2026-04-20

events/ is a tdoa-events output folder. For each event the window shows:

  - every drifter's audio, band-passed to the sound class's band (zero-phase, so nothing shifts), each drawn
    relative to that drifter's arrival time, so a good alignment lines the sound up at 0 on every row;
  - for every drifter against the reference drifter, the correlation over the allowed TDOAs, with its
    highest peaks (dots), each pair's own highest peak (red), the joint choice (green), and the current
    hand TDOA (the yellow line, which can be dragged).

Move a drifter by dragging its trace (Shift-drag pans), by dragging its yellow line, by clicking a peak, or
with the arrow keys (1 sample; Shift: one cycle of the sound; Ctrl: 1 ms). Then give a verdict:

  A aligned    U unsure    X different (not the same sound on every drifter: a matching error)
  Backspace clears it. N / P next and previous event. J joint choice, H highest peaks, O detector onsets.
  Up / Down select a drifter, R makes it the reference, Space plays it, F refits the view and switches the
  correlations between ±25 ms around the hand TDOA and every allowed lag.

Verdicts save at once to events.alignments.csv next to events.csv (tdoa.analysis.alignments), and
`tdoa-align report events/` scores the algorithms against them.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QHBoxLayout, QLabel,
                               QLineEdit, QMainWindow, QMessageBox, QPushButton, QSpinBox, QSplitter,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
from scipy import signal

from ..analysis import classes, extract, xcorr
from ..analysis.alignments import AlignmentStore, alignments_path
from ..analysis.associate import Event, read_events
from ..analysis.events import EventCorrelations, event_correlations
from ..analysis.io import DEFAULT_UNIT, scan
from ..analysis.session import Session
from .player import Player, prepare

UNIT_COLOURS = ["#4dd0e1", "#ffb74d", "#aed581", "#f06292", "#9575cd", "#fff176", "#4db6ac", "#e57373"]
VERDICT_COLOURS = {"aligned": "#2e7d32", "unsure": "#f9a825", "different": "#c62828"}
DISPLAY_PAD_S = 1.0     # audio shown beyond the class's TDOA window on each side
CORR_HALF_MS = 25.0     # correlation plots show this much either side of the hand TDOA (F: all lags)


def utc(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


class DragBox(pg.ViewBox):
    """Left-drag reports horizontal motion (to move a trace) instead of panning; Shift-drag pans."""

    def __init__(self, on_start, on_drag, **kw):
        super().__init__(**kw)
        self.on_start, self.on_drag = on_start, on_drag

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() != Qt.LeftButton or ev.modifiers() & Qt.ShiftModifier:
            return super().mouseDragEvent(ev, axis)
        ev.accept()
        if ev.isStart():
            self.on_start(self.mapSceneToView(ev.buttonDownScenePos()))
        p, p0 = self.mapSceneToView(ev.scenePos()), self.mapSceneToView(ev.lastScenePos())
        self.on_drag(p.x() - p0.x())


class EventData:
    """One event's audio and correlations, computed when it is first shown."""

    def __init__(self, win: "AlignWindow", ev: Event):
        self.ev = ev
        self.cls = classes.get(ev.kind)
        self.units = ev.units
        self.onsets = {u: ev.t(u) for u in self.units}
        self.ec: EventCorrelations | str = event_correlations(win.session, ev, win.busy)
        self.traces: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}  # t, band-passed, raw
        for u in self.units:
            t0 = self.onsets[u] - self.cls.tdoa_pre_s - DISPLAY_PAD_S
            t1 = self.onsets[u] + self.cls.tdoa_post_s + DISPLAY_PAD_S
            x, fs, info = extract.segment(win.session, u, t0, t1, snap_to_samples=True)
            if not x.size:
                continue
            lo, hi = self.cls.band
            sos = signal.butter(4, [lo, min(hi, 0.45 * fs)], "bandpass", fs=fs, output="sos")
            y = signal.sosfiltfilt(sos, x.astype(np.float64))
            self.traces[u] = (info.t0 + np.arange(x.size) / fs, y, x)
        self.fs = info.fs if self.traces else 0.0
        self.indep, self.joint = {}, {}
        if not isinstance(self.ec, str):
            self.indep = {p: c.estimate().tdoa for p, c in self.ec.corrs.items()}
            self.joint = {p: e.tdoa for p, e in xcorr.joint_tdoas(self.ec.corrs)[0].items()}

    def pair(self, a: str, b: str) -> tuple[xcorr.PairCorrelation | None, float]:
        """(correlation, sign) for tdoa_ab: tdoa_ab = sign * the stored pair's TDOA."""
        if isinstance(self.ec, str):
            return None, 1.0
        if (a, b) in self.ec.corrs:
            return self.ec.corrs[(a, b)], 1.0
        return self.ec.corrs.get((b, a)), -1.0

    def tdoa(self, which: dict, a: str, b: str) -> float:
        if (a, b) in which:
            return which[(a, b)]
        if (b, a) in which:
            return -which[(b, a)]
        return math.nan

    def arrivals_from(self, which: dict, ref: str) -> dict[str, float]:
        """Arrival times implied by pair TDOAs against the reference (onsets where there are none)."""
        out = {ref: self.onsets[ref]}
        for u in self.units:
            if u != ref:
                t = self.tdoa(which, ref, u)
                out[u] = out[ref] - t if math.isfinite(t) else self.onsets[u]
        return out

    def fringe(self, u: str) -> float | None:
        """Spacing of the correlation fringes (one cycle of the sound as the pairs see it), from unit u's
        pairs: the median gap between neighbouring peaks."""
        gaps = []
        for v in self.units:
            pc, _ = self.pair(u, v) if v != u else (None, 1.0)
            if pc is not None:
                t = np.sort([x for x, _ in pc.peaks(8)])
                gaps += list(np.diff(t))
        gaps = [g for g in gaps if g > 0]
        return float(np.median(gaps)) if gaps else None

    def period(self, u: str, arrival: float) -> float:
        """One cycle of the sound on unit u: the correlation fringe spacing, else its dominant frequency."""
        f = self.fringe(u)
        if f is not None and f < 0.1:
            return f
        if u not in self.traces:
            return 0.005
        t, y, _ = self.traces[u]
        sel = (t >= arrival) & (t < arrival + max(self.cls.tdoa_post_s, 0.02))
        if sel.sum() < 16:
            return 0.005
        spec = np.abs(np.fft.rfft(y[sel] * np.hanning(sel.sum())))
        f = np.fft.rfftfreq(sel.sum(), 1 / self.fs)
        band = (f >= self.cls.band[0]) & (f <= self.cls.band[1])
        fpk = f[band][np.argmax(spec[band])] if band.any() else 0.0
        return 1.0 / fpk if fpk > 0 else 0.005


class AlignWindow(QMainWindow):
    def __init__(self, events_dir: str | Path, session: Session, busy_rows: list[dict] | None = None):
        super().__init__()
        self.dir = Path(events_dir)
        self.session = session
        with open(self.dir / "events.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        self.events = [e for e in read_events(rows) if e.n_units > 1]
        busy_rows = busy_rows if busy_rows is not None else rows
        self.busy = {u: extract.busy_intervals(busy_rows, u, pad_s=0.05) for u in session.units}
        self.store = AlignmentStore.load(alignments_path(self.dir / "events.csv"))
        self.settings = QSettings("drifter", "tdoa-align")
        self.player = Player(self)
        self.cache: dict[int, EventData] = {}
        self.data: EventData | None = None
        self.arrivals: dict[str, float] = {}
        self.ref: str = ""
        self.sel: str = ""
        self.dirty = False
        self._drag_unit: str | None = None
        self._updating = False
        self.full_lags = False
        self.setWindowTitle(f"tdoa-align: {self.dir}")
        self._build()
        self.refresh_list()
        self.step_event(0, from_start=True)

    # --- layout --------------------------------------------------------------------------------------

    def _build(self) -> None:
        left = QWidget()
        lv = QVBoxLayout(left)
        filt = QHBoxLayout()
        self.kind_f = QComboBox()
        self.kind_f.addItem("All kinds", "")
        for k in sorted({e.kind for e in self.events}):
            self.kind_f.addItem(classes.get(k).label, k)
        self.min_units = QSpinBox(minimum=2, maximum=16, value=3, prefix="units ≥ ")
        self.show_f = QComboBox()
        for text, k in (("Not reviewed", "todo"), ("Reviewed", "done"), ("All", "all")):
            self.show_f.addItem(text, k)
        for w in (self.kind_f, self.show_f):
            w.currentIndexChanged.connect(self.refresh_list)
        self.min_units.valueChanged.connect(self.refresh_list)
        for w in (self.kind_f, self.min_units, self.show_f):
            filt.addWidget(w)
        lv.addLayout(filt)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Event", "Kind", "Units", "First onset (UTC)", "Verdict"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.NoFocus)  # arrow keys belong to the traces
        self.table.verticalHeader().hide()
        self.table.itemSelectionChanged.connect(self._table_selected)
        lv.addWidget(self.table, 1)
        self.count = QLabel()
        lv.addWidget(self.count)

        self.traces = pg.PlotWidget(viewBox=DragBox(self._drag_start, self._drag))
        self.traces.setMouseEnabled(x=True, y=False)
        self.traces.setLabel("bottom", "time from each drifter's arrival", "s")
        self.traces.addLine(x=0, pen=pg.mkPen("#ffffff60", style=Qt.DashLine))
        self.legend = self.traces.addLegend(offset=(10, 10))
        self.corr = pg.GraphicsLayoutWidget()
        self.info = QTableWidget(0, 5)
        self.info.setHorizontalHeaderLabels(["Pair", "Hand TDOA (ms)", "Joint − hand", "Highest − hand",
                                             "Corr at hand"])
        self.info.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.info.setFocusPolicy(Qt.NoFocus)
        self.info.verticalHeader().hide()
        self.info.setMaximumHeight(170)

        opts = QHBoxLayout()
        self.overlay = QCheckBox("Overlay traces")
        self.envelope = QCheckBox("Envelopes")
        for w in (self.overlay, self.envelope):
            w.toggled.connect(self.draw_traces)
            opts.addWidget(w)
        for text, slot in (("Joint (J)", lambda: self.use("joint")), ("Highest (H)", lambda: self.use("highest")),
                           ("Onsets (O)", lambda: self.use("onsets")), ("Fit (F)", lambda: self.fit(True))):
            b = QPushButton(text)
            b.clicked.connect(slot)
            opts.addWidget(b)
        opts.addStretch(1)
        self.status = QLabel()
        opts.addWidget(self.status)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("<b>A</b> aligned  <b>U</b> unsure  <b>X</b> different  <b>⌫</b> clear  ·  "
                             "<b>N</b>/<b>P</b> next/previous  ·  ←/→ 1 sample, Shift one cycle, Ctrl 1 ms  ·  "
                             "↑/↓ drifter, <b>R</b> reference, Space play"))
        self.notes = QLineEdit(placeholderText="notes on this event")
        self.notes.editingFinished.connect(self._notes_changed)
        bar.addWidget(self.notes, 1)
        bar.addWidget(QLabel("By"))
        self.aligner = QLineEdit(self.settings.value("aligner", ""), placeholderText="your name")
        self.aligner.setMaximumWidth(110)
        self.aligner.editingFinished.connect(lambda: self.settings.setValue("aligner", self.aligner.text()))
        bar.addWidget(self.aligner)
        self.advance = QCheckBox("Advance", checked=True)
        bar.addWidget(self.advance)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.addLayout(opts)
        split = QSplitter(Qt.Vertical)
        split.addWidget(self.traces)
        split.addWidget(self.corr)
        split.addWidget(self.info)
        split.setSizes([500, 350, 150])
        rv.addWidget(split, 1)
        rv.addLayout(bar)
        main = QSplitter(Qt.Horizontal)
        main.addWidget(left)
        main.addWidget(right)
        main.setSizes([420, 1400])
        self.setCentralWidget(main)

        keys = {"A": lambda: self.set_verdict("aligned"), "U": lambda: self.set_verdict("unsure"),
                "X": lambda: self.set_verdict("different"), "Backspace": self.clear_verdict,
                "N": lambda: self.step_event(1), "P": lambda: self.step_event(-1),
                "J": lambda: self.use("joint"), "H": lambda: self.use("highest"), "O": lambda: self.use("onsets"),
                "F": lambda: self.fit(True), "R": self.make_reference, "Space": self.play,
                "Up": lambda: self.select_unit(-1), "Down": lambda: self.select_unit(1),
                "Left": lambda: self.nudge(-1, "sample"), "Right": lambda: self.nudge(1, "sample"),
                "Shift+Left": lambda: self.nudge(-1, "cycle"), "Shift+Right": lambda: self.nudge(1, "cycle"),
                "Ctrl+Left": lambda: self.nudge(-1, "ms"), "Ctrl+Right": lambda: self.nudge(1, "ms")}
        for k, fn in keys.items():
            QShortcut(QKeySequence(k), self, fn)

    # --- event list ----------------------------------------------------------------------------------

    def visible_events(self) -> list[Event]:
        kind, show = self.kind_f.currentData(), self.show_f.currentData()
        out = []
        for e in self.events:
            if (kind and e.kind != kind) or e.n_units < self.min_units.value():
                continue
            done = self.store.get(e) is not None
            if (show == "todo" and done) or (show == "done" and not done):
                continue
            out.append(e)
        return out

    def refresh_list(self) -> None:
        cur = self.data.ev.id if self.data else None
        self.shown = self.visible_events()
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.shown))
        for i, e in enumerate(self.shown):
            a = self.store.get(e)
            vals = [str(e.id), e.kind, ",".join(e.units), utc(e.t_first), a.verdict if a else ""]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j == 4 and a:
                    it.setBackground(QColor(VERDICT_COLOURS[a.verdict]))
                self.table.setItem(i, j, it)
            if e.id == cur:
                self.table.selectRow(i)
        self.table.blockSignals(False)
        self.table.resizeColumnsToContents()
        n = sum(self.store.get(e) is not None for e in self.events if e.n_units >= self.min_units.value())
        total = sum(e.n_units >= self.min_units.value() for e in self.events)
        self.count.setText(f"{len(self.shown)} shown · {n} of {total} events with ≥ {self.min_units.value()} "
                           f"units reviewed · saving to {self.store.path.name}")

    def _table_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if rows:
            self.show_event(self.shown[rows[0].row()])

    def step_event(self, step: int, from_start: bool = False) -> None:
        if not self.shown:
            self.refresh_list()
        if not self.shown:
            self.status.setText("No events to show with these filters.")
            return
        ids = [e.id for e in self.shown]
        if from_start or self.data is None or self.data.ev.id not in ids:
            i = 0 if step >= 0 else len(ids) - 1
            if self.data is not None and not from_start:  # it left the list (reviewed): the next one moved up
                later = [k for k, e in enumerate(self.shown) if e.t_first > self.data.ev.t_first]
                i = later[0] if later and step >= 0 else max(0, (later[0] if later else len(ids)) - 1)
        else:
            i = min(max(ids.index(self.data.ev.id) + step, 0), len(ids) - 1)
        self.table.selectRow(i)
        self.table.scrollToItem(self.table.item(i, 0))
        self.show_event(self.shown[i])

    # --- one event -----------------------------------------------------------------------------------

    def show_event(self, ev: Event) -> None:
        if self.data is not None and self.data.ev.id == ev.id:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            if ev.id not in self.cache:
                self.cache[ev.id] = EventData(self, ev)
        finally:
            QApplication.restoreOverrideCursor()
        self.data = d = self.cache[ev.id]
        self.ref = self.sel = d.units[0]
        a = self.store.get(ev)
        if a is not None and a.arrivals:
            self.arrivals = dict(a.arrivals)
        else:
            self.arrivals = d.arrivals_from(d.joint, self.ref) if d.joint else dict(d.onsets)
        self.notes.setText(a.notes if a else "")
        self.dirty = False
        self.draw_traces()
        self.draw_corr()
        self.fit()
        self.update_info()

    def use(self, which: str) -> None:
        d = self.data
        if d is None:
            return
        if which == "onsets":
            self.arrivals = dict(d.onsets)
        else:
            src = d.joint if which == "joint" else d.indep
            if not src:
                self.status.setText("No correlations for this event.")
                return
            self.arrivals = d.arrivals_from(src, self.ref)
        self.changed()

    def changed(self) -> None:
        self.dirty = True
        self.draw_traces()
        self.update_corr_lines()
        self.update_info()

    # --- moving drifters -----------------------------------------------------------------------------

    def move(self, u: str, dx_s: float) -> None:
        """Move unit u's trace right by dx_s on screen (its arrival time gets earlier)."""
        if u in self.arrivals:
            self.arrivals[u] -= dx_s
            self.changed()

    def nudge(self, sign: int, step: str) -> None:
        d = self.data
        if d is None or not self.sel:
            return
        dt = {"sample": 1 / d.fs if d.fs else 1e-4, "ms": 1e-3,
              "cycle": d.period(self.sel, self.arrivals[self.sel])}[step]
        self.move(self.sel, sign * dt)

    def _row_of_y(self, y: float) -> str | None:
        if not self.data:
            return None
        if self.overlay.isChecked():
            return self.sel
        k = int(round(-y / 2.0))
        return self.data.units[k] if 0 <= k < len(self.data.units) else None

    def _drag_start(self, p) -> None:
        self._drag_unit = self._row_of_y(p.y())
        if self._drag_unit:
            self.sel = self._drag_unit

    def _drag(self, dx: float) -> None:
        if self._drag_unit:
            self.move(self._drag_unit, dx)

    def select_unit(self, step: int) -> None:
        if self.data:
            us = self.data.units
            self.sel = us[(us.index(self.sel) + step) % len(us)]
            self.draw_traces()

    def make_reference(self) -> None:
        if self.data and self.sel:
            self.ref = self.sel
            self.draw_corr()
            self.update_info()

    # --- drawing -------------------------------------------------------------------------------------

    def draw_traces(self) -> None:
        d = self.data
        vb = self.traces.getPlotItem()
        for it in list(vb.items):
            if not isinstance(it, pg.InfiniteLine):
                vb.removeItem(it)
        self.legend.clear()
        if d is None:
            return
        for k, u in enumerate(d.units):
            if u not in d.traces:
                continue
            t, y, _ = d.traces[u]
            x = t - self.arrivals[u]
            scale = np.percentile(np.abs(y), 99.5) or 1.0
            base = 0.0 if self.overlay.isChecked() else -2.0 * k
            col = UNIT_COLOURS[k % len(UNIT_COLOURS)]
            width = 2.5 if u == self.sel else 1.0
            name = ("▶ " if u == self.sel else "") + f"unit {u}" + (" (ref)" if u == self.ref else "")
            vb.plot(x, base + 0.9 * np.clip(y / scale, -1.2, 1.2), pen=pg.mkPen(col, width=width), name=name)
            if self.envelope.isChecked():
                env = np.abs(signal.hilbert(y)) / scale
                vb.plot(x, base + 0.9 * np.clip(env, 0, 1.2), pen=pg.mkPen(col, width=1, style=Qt.DashLine))

    def draw_corr(self) -> None:
        self.corr.clear()
        self.corr_lines: dict[str, pg.InfiniteLine] = {}
        self.corr_plots: dict[str, pg.PlotItem] = {}
        d = self.data
        if d is None:
            return
        if isinstance(d.ec, str):
            self.corr.addLabel(f"No correlations: {d.ec}")
            return
        for k, u in enumerate(d.units):
            if u == self.ref:
                continue
            pc, sgn = d.pair(self.ref, u)
            if pc is None:
                continue
            p = self.corr.addPlot(row=len(self.corr_plots), col=0)
            p.setMouseEnabled(x=True, y=False)
            p.setLabel("left", f"{self.ref}−{u}")
            p.getAxis("left").enableAutoSIPrefix(False)
            col = UNIT_COLOURS[k % len(UNIT_COLOURS)]
            x = sgn * pc.tdoa_s * 1e3
            order = np.argsort(x)
            p.plot(x[order], pc.c[order], pen=pg.mkPen(col, width=1))
            pk = pc.peaks(8)
            spots = pg.ScatterPlotItem([sgn * t * 1e3 for t, _ in pk], [h for _, h in pk], size=7,
                                       brush=pg.mkBrush("#ffffffa0"), pen=None)
            spots.sigClicked.connect(lambda _it, pts, u=u: self.set_pair_tdoa(u, pts[0].pos().x() / 1e3))
            p.addItem(spots)
            for which, colour, size in ((d.indep, "#ff5252", 17), (d.joint, "#69f0ae", 11)):  # red under green
                t = d.tdoa(which, self.ref, u)
                if math.isfinite(t):
                    p.addItem(pg.ScatterPlotItem([t * 1e3], [pc.value(sgn * t)], size=size, symbol="t",
                                                 brush=pg.mkBrush(colour), pen=None))
            line = pg.InfiniteLine(movable=True, pen=pg.mkPen("#ffee58", width=2))
            line.sigPositionChanged.connect(lambda ln, u=u: self._line_moved(u, ln))
            p.addItem(line)
            self.corr_lines[u], self.corr_plots[u] = line, p
        plots = list(self.corr_plots.values())
        if plots:
            plots[-1].setLabel("bottom", f"TDOA against unit {self.ref}", "ms")
        self.update_corr_lines()

    def update_corr_lines(self) -> None:
        self._updating = True
        try:
            for u, line in getattr(self, "corr_lines", {}).items():
                line.setValue((self.arrivals[self.ref] - self.arrivals[u]) * 1e3)
        finally:
            self._updating = False

    def _line_moved(self, u: str, line) -> None:
        if not self._updating:
            self.set_pair_tdoa(u, line.value() / 1e3)

    def set_pair_tdoa(self, u: str, tdoa: float) -> None:
        """tdoa = arrival_ref - arrival_u."""
        self.sel = u
        self.arrivals[u] = self.arrivals[self.ref] - tdoa
        self.changed()

    def fit(self, toggle: bool = False) -> None:
        """Show the class's window on the traces; F toggles the correlations between ±25 ms and all lags."""
        d = self.data
        if d is None:
            return
        if toggle:
            self.full_lags = not self.full_lags
        self.traces.setXRange(-d.cls.tdoa_pre_s - 0.05, d.cls.tdoa_post_s + 0.05, padding=0)
        self.traces.enableAutoRange(y=True)
        for u, p in getattr(self, "corr_plots", {}).items():
            c = (self.arrivals[self.ref] - self.arrivals[u]) * 1e3
            pc, _ = d.pair(self.ref, u)
            half = pc.max_lag * 1e3 if self.full_lags else CORR_HALF_MS
            p.setXRange(c - half, c + half, padding=0)

    def update_info(self) -> None:
        d = self.data
        if d is None:
            return
        pairs = [(a, b) for i, a in enumerate(d.units) for b in d.units[i + 1:]]
        self.info.setRowCount(len(pairs))
        for i, (a, b) in enumerate(pairs):
            hand = self.arrivals[a] - self.arrivals[b]
            pc, sgn = d.pair(a, b)
            vals = [f"{a}−{b}", f"{hand * 1e3:+.3f}"]
            for which in (d.joint, d.indep):
                t = d.tdoa(which, a, b)
                vals.append(f"{(t - hand) * 1e3:+.3f}" if math.isfinite(t) else "")
            vals.append(f"{pc.value(sgn * hand):.3f}" if pc is not None else "")
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j in (2, 3) and v and abs(float(v)) > 0.5:
                    it.setForeground(QColor("#ff8a80"))
                self.info.setItem(i, j, it)
        self.info.resizeColumnsToContents()
        a = self.store.get(d.ev)
        state = f"saved: {a.verdict}" if a else "not reviewed"
        if self.dirty and a:
            state += " (moved since; press a verdict key to save)"
        method = d.ec.method if not isinstance(d.ec, str) else d.ec
        self.status.setText(f"event {d.ev.id} · {d.ev.kind} · {utc(d.ev.t_first)} · {method} · {state}")

    # --- verdicts ------------------------------------------------------------------------------------

    def set_verdict(self, verdict: str) -> None:
        d = self.data
        if d is None:
            return
        if verdict != "different" and set(self.arrivals) != set(d.units):
            return
        self.store.set(d.ev, verdict, self.arrivals, self.notes.text().strip(), self.aligner.text().strip())
        self._save()
        self.dirty = False
        self.refresh_list()
        if self.advance.isChecked():
            self.step_event(1)
        else:
            self.update_info()

    def clear_verdict(self) -> None:
        if self.notes.hasFocus() or self.data is None:
            return
        self.store.remove(self.data.ev)
        self._save()
        self.refresh_list()
        self.update_info()

    def _notes_changed(self) -> None:
        d = self.data
        a = self.store.get(d.ev) if d else None
        if a is not None and a.notes != self.notes.text().strip():
            a.notes = self.notes.text().strip()
            self._save()

    def _save(self) -> None:
        try:
            self.store.save()
        except OSError as e:
            QMessageBox.warning(self, "Could not save alignments", f"{self.store.path}\n{e}")

    # --- listening -----------------------------------------------------------------------------------

    def play(self) -> None:
        d = self.data
        if d is None or self.sel not in d.traces:
            return
        if self.player.playing:
            self.player.stop()
            return
        t, _, raw = d.traces[self.sel]
        a = self.arrivals[self.sel]
        sel = (t >= a - 0.5) & (t < a + d.cls.tdoa_post_s + 0.5)
        self.player.play(prepare(raw[sel], d.fs, self.player.output_rate()))

    def closeEvent(self, e) -> None:
        self._notes_changed()
        self.player.stop()
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-align", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("events_dir", help="tdoa-events output folder (events.csv)")
    ap.add_argument("--recordings", required=True, help="deployment folder(s) the detections came from, "
                                                        "comma-separated")
    ap.add_argument("--detections", help="the detections CSV, to keep noise stretches clear of every "
                                         "detection (default: the events' own)")
    ap.add_argument("--clock", default="best")
    ap.add_argument("--default-unit", default=DEFAULT_UNIT)
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    recs = []
    for root in a.recordings.split(","):
        found = scan(root, default_unit=a.default_unit) if Path(root).is_dir() else []
        if not found:
            ap.error(f"no recordings in {root!r} (is the drive mounted?)")
        recs += found
    busy = None
    if a.detections:
        with open(a.detections, newline="") as f:
            busy = list(csv.DictReader(f))
    pg.setConfigOptions(antialias=True)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    w = AlignWindow(a.events_dir, Session(recs, clock_method=a.clock), busy)
    w.resize(1800, 1050)
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
