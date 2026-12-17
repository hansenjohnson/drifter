"""Stacked, time-aligned spectrograms (one row per buoy) on a shared GPS-time axis.

Find a sound on the other drifters: Ctrl-drag a box around it on one row (or plain drag with Select on). The
box's time span and band become a template that tdoa.analysis.search looks for on every other row; each match
is drawn as a dashed box at its delay (green good, yellow fair, red poor), over a faint band showing the
stretch that was searched. Double-click a box to play that drifter around it; Esc clears."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QDateTime, QRectF, Qt, QTimeZone, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDoubleSpinBox,
                               QGraphicsRectItem, QHBoxLayout, QLabel, QMenu, QPushButton, QStyle, QToolButton,
                               QVBoxLayout, QWidget)
from scipy import signal

from ..analysis import classes, search
from ..analysis.session import Session
from .mapview import unit_color
from .player import Player, prepare

KIND_PENS = {c.name: pg.mkPen(c.color, width=1 if c.name == "transient" else 1.5) for c in classes.REGISTRY.values()}
HIDDEN_BY_DEFAULT = {"transient"}  # thousands per file: shown on request
MAX_SPAN_S = 900.0
MAX_FRAMES = 3000
FOLLOW_SPAN_S = 600.0  # how far ahead to queue audio when following playback across windows
GRADE_COLOURS = {"good": "#76ff03", "fair": "#ffea00", "poor": "#ff5252"}
SELECTION_COLOUR = "#ffffff"
PLAY_PAD_S = 0.5       # double-clicking a search box plays this much either side of it


def whitened_spectrogram(x: np.ndarray, fs: float, fmax: float, span_s: float):
    """Decimate to ~2.5*fmax, then a median-whitened dB spectrogram. Returns (f, t, S)."""
    q = max(1, int(fs // (2.5 * fmax)))
    y = signal.resample_poly(x, 1, q) if q > 1 else x
    fs_d = fs / q
    nper = int(2 ** np.clip(np.round(np.log2(fs_d / (fmax / 64))), 6, 14))
    hop = max(nper // 8, int(np.ceil(y.size / MAX_FRAMES)))
    if y.size < nper:
        return None
    f, t, S = signal.spectrogram(y, fs_d, window="hann", nperseg=nper, noverlap=max(0, nper - hop),
                                 detrend=False, mode="psd")
    keep = f <= fmax
    S = 10 * np.log10(S[keep] + 1e-20)
    return f[keep], t, S - np.median(S, axis=1, keepdims=True)


class SelectViewBox(pg.ViewBox):
    """Ctrl-drag (or any left-drag while select_mode() is true) draws a box and reports it, instead of panning."""

    def __init__(self, on_box, select_mode, **kw):
        super().__init__(**kw)
        self.on_box, self.select_mode = on_box, select_mode
        self._band: QGraphicsRectItem | None = None

    def mouseDragEvent(self, ev, axis=None):
        if ev.button() != Qt.LeftButton or not (self.select_mode() or ev.modifiers() & Qt.ControlModifier):
            return super().mouseDragEvent(ev, axis)
        ev.accept()
        r = QRectF(self.mapSceneToView(ev.buttonDownScenePos()), self.mapSceneToView(ev.scenePos())).normalized()
        if self._band is None:
            self._band = QGraphicsRectItem()
            self._band.setPen(pg.mkPen(SELECTION_COLOUR, width=1, style=Qt.DashLine))
            self.addItem(self._band, ignoreBounds=True)
        self._band.setRect(r)
        if ev.isFinish():
            self.removeItem(self._band)
            self._band = None
            self.on_box(r)


def utc_qdt(t: float) -> QDateTime:
    return QDateTime.fromMSecsSinceEpoch(int(round(t * 1000)), QTimeZone.utc())


class SpecView(QWidget):
    cursorMoved = Signal(float)
    windowChanged = Signal(float, float)
    playheadMoved = Signal(float)
    searchChanged = Signal(object)  # the new search.SearchResult, or None when cleared

    def __init__(self, parent=None):
        super().__init__(parent)
        self.session: Session | None = None
        self.detections: list[dict] = []
        self.plots: dict[str, pg.PlotItem] = {}
        self.images: dict[str, pg.ImageItem] = {}
        self.cursors: dict[str, pg.InfiniteLine] = {}
        self.playheads: dict[str, pg.InfiniteLine] = {}
        self.boxes: list[tuple[pg.PlotItem, QGraphicsRectItem]] = []
        self.search_result: search.SearchResult | None = None
        self.search_items: list[tuple[pg.PlotItem, object]] = []
        self.search_boxes: dict[str, tuple[float, float]] = {}  # unit -> displayed (t0, t1) of its box
        self.offset_boxes: dict[str, QDoubleSpinBox] = {}
        self.cursor_t = 0.0
        self._loaded = (0.0, 0.0)
        self._busy = False

        # --- controls
        self.start_edit = QDateTimeEdit(displayFormat="yyyy-MM-dd HH:mm:ss.zzz")
        self.start_edit.setTimeZone(QTimeZone.utc())
        self.start_edit.editingFinished.connect(self._start_edited)
        self.length = QDoubleSpinBox(decimals=1, minimum=0.5, maximum=MAX_SPAN_S, value=30.0, suffix=" s")
        self.length.editingFinished.connect(lambda: self.set_window(self.view_start(), self.view_start() + self.length.value()))
        prev_b = QPushButton(self.style().standardIcon(QStyle.SP_MediaSeekBackward), "")
        next_b = QPushButton(self.style().standardIcon(QStyle.SP_MediaSeekForward), "")
        prev_b.setToolTip("Back half a window (Left arrow)")
        next_b.setToolTip("Forward half a window (Right arrow)")
        prev_b.clicked.connect(lambda: self.step(-0.5))
        next_b.clicked.connect(lambda: self.step(0.5))
        self.fmax = QComboBox()
        for v in (250, 500, 1000, 2000, 5000, 10000, 22050):
            self.fmax.addItem(f"{v} Hz", v)
        self.fmax.setCurrentIndex(1)
        self.fmax.currentIndexChanged.connect(self.reload)
        self.vmax = QDoubleSpinBox(decimals=0, minimum=5, maximum=60, value=25, suffix=" dB")
        self.vmax.setToolTip("Colour scale: dB above each frequency's median")
        self.vmax.valueChanged.connect(self._levels)
        self.show_kinds = QToolButton(text="Boxes", popupMode=QToolButton.InstantPopup)
        self.show_kinds.setToolTip("Which kinds of detection to outline on the spectrograms")
        menu = QMenu(self.show_kinds)
        self.kind_actions = {}
        for c in classes.REGISTRY.values():
            a = menu.addAction(c.label)
            a.setCheckable(True)
            a.setChecked(c.name not in HIDDEN_BY_DEFAULT)
            a.toggled.connect(self._draw_boxes)
            self.kind_actions[c.name] = a
        self.show_kinds.setMenu(menu)
        self.status = QLabel()

        # --- find a sound on the other drifters
        self.select_b = QToolButton(text="Select", checkable=True)
        self.select_b.setToolTip("Drag a box around a sound on one drifter to find it on the others.\n"
                                 "Ctrl-drag does the same without this button. Esc clears.")
        self.find_method = QComboBox()
        for m, tip in (("whiten", "band-pass, and divide by each drifter's noise spectrum (steady tones drop out)"),
                       ("band", "band-pass only"),
                       ("envelope", "correlate the band's envelopes: coarse, but tolerant of phase changes"),
                       ("onset", "first arrival of the strongest impulse in the band, no correlation: for knocks,\n"
                                 "struck pipes and gunshots (peak and chance are dB over the noise)")):
            self.find_method.addItem(m, m)
            self.find_method.setItemData(self.find_method.count() - 1, tip, Qt.ToolTipRole)
        self.find_method.setToolTip("How each drifter's audio is filtered before correlating")
        self.find_method.currentIndexChanged.connect(self._rerun_search)
        self.sound_speed = QDoubleSpinBox(decimals=0, minimum=search.SOUND_SPEED_RANGE[0],
                                          maximum=search.SOUND_SPEED_RANGE[1], value=search.SOUND_SPEED,
                                          singleStep=1, suffix=" m/s")
        self.sound_speed.setToolTip("Speed of sound in the water: measured on site if you have it")
        self.sound_speed_tol = QDoubleSpinBox(decimals=0, minimum=0, maximum=200, value=search.SOUND_SPEED_TOL,
                                              singleStep=1, prefix="± ", suffix=" m/s")
        self.sound_speed_tol.setToolTip("How far off the sound speed may be. The slowest plausible speed sets how\n"
                                        "far apart in time the drifters can hear one sound, so how wide the search\n"
                                        "is. A few m/s when measured on site; the default covers 1440-1560 m/s.")
        self._rerun_timer = QTimer(singleShot=True, interval=400)
        self._rerun_timer.timeout.connect(self._rerun_search)
        for w in (self.sound_speed, self.sound_speed_tol):
            w.valueChanged.connect(self._rerun_timer.start)
        clear_b = QPushButton("Clear")
        clear_b.setToolTip("Remove the selection and its matches (Esc)")
        clear_b.clicked.connect(self.clear_search)
        QShortcut(QKeySequence(Qt.Key_Escape), self, self.clear_search)
        self.search_info = QLabel(wordWrap=True)
        self.search_info.setTextInteractionFlags(Qt.TextSelectableByMouse)

        # --- playback
        self.player = Player(self)
        self.player.finished.connect(self._play_finished)
        self.play_unit = QComboBox()
        self.play_unit.setToolTip("Track to play (or click a spectrogram row)")
        self.play_unit.currentIndexChanged.connect(self._mark_play_unit)
        self.play_b = QPushButton(self.style().standardIcon(QStyle.SP_MediaPlay), "Play")
        self.play_b.setToolTip("Play from the cursor (Space)")
        self.play_b.clicked.connect(self.toggle_play)
        self.speed = QComboBox()
        for v in (0.25, 0.5, 1, 2, 4, 8):
            self.speed.addItem(f"{v}×", v)
        self.speed.setCurrentIndex(2)
        self.speed.setToolTip("Tape-style speed: also shifts pitch. 2-4× lifts 50-250 Hz upcalls into a range "
                              "small speakers reproduce well")
        self.band_limit = QCheckBox("Limit to max freq", checked=True)
        self.band_limit.setToolTip("Low-pass the audio at the spectrogram's max frequency")
        self.gain = QDoubleSpinBox(decimals=0, minimum=-30, maximum=40, value=0, suffix=" dB")
        self.gain.setToolTip("Gain after normalising to the window's loud (99.9th percentile) level")
        self.follow = QCheckBox("Follow", checked=False)
        self.follow.setToolTip("Keep playing past the window edge and page the spectrograms along")
        self.out_dev = QComboBox()
        for d in Player.devices():
            self.out_dev.addItem(d.description(), d)
            if d.id() == self.player.device.id():
                self.out_dev.setCurrentIndex(self.out_dev.count() - 1)
        self.out_dev.currentIndexChanged.connect(lambda i: self.player.set_device(self.out_dev.itemData(i)))
        self.play_timer = QTimer(interval=30)
        self.play_timer.timeout.connect(self._tick)
        self._play_t0 = 0.0
        self._play_speed = 1.0

        bar = QHBoxLayout()
        for w in (QLabel("Start (UTC)"), self.start_edit, prev_b, next_b, QLabel("Length"), self.length,
                  QLabel("Max freq"), self.fmax, QLabel("Contrast"), self.vmax, self.show_kinds):
            bar.addWidget(w)
        bar.addStretch()
        listen = QHBoxLayout()
        for w in (QLabel("Listen:"), self.play_unit, self.play_b, QLabel("Speed"), self.speed, self.band_limit,
                  QLabel("Gain"), self.gain, self.follow, QLabel("Output"), self.out_dev):
            listen.addWidget(w)
        listen.addStretch()
        find = QHBoxLayout()
        for w in (QLabel("Find:"), self.select_b, self.find_method, QLabel("Sound speed"), self.sound_speed,
                  self.sound_speed_tol, clear_b):
            find.addWidget(w)
        find.addStretch()
        self.offset_bar = QHBoxLayout()
        self.offset_bar.addWidget(QLabel("Display offsets:"))
        self.offset_bar.addStretch()

        self.glw = pg.GraphicsLayoutWidget()
        self.glw.setBackground("#101010")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(bar)
        lay.addLayout(listen)
        lay.addLayout(find)
        lay.addLayout(self.offset_bar)
        lay.addWidget(self.glw, 1)
        lay.addWidget(self.search_info)
        lay.addWidget(self.status)

        self.timer = QTimer(singleShot=True, interval=200)
        self.timer.timeout.connect(self.reload)
        self.cmap = pg.colormap.get("magma")

    # --- setup ------------------------------------------------------------------

    def set_session(self, session: Session) -> None:
        self.stop_playback()
        self.session = session
        self.glw.clear()
        self.plots.clear()
        self.images.clear()
        self.cursors.clear()
        self.playheads.clear()
        self.play_unit.clear()
        self.boxes.clear()
        self.search_items.clear()
        self.search_boxes.clear()
        self.search_result = None
        self.search_info.clear()
        while self.offset_bar.count() > 2:
            w = self.offset_bar.takeAt(1).widget()
            if w:
                w.deleteLater()
        self.offset_boxes.clear()

        first = None
        units = session.units
        for i, u in enumerate(units):
            axis = pg.DateAxisItem(orientation="bottom", utcOffset=0)
            vb = SelectViewBox(lambda r, u=u: self._box_drawn(u, r), self.select_b.isChecked)
            p = self.glw.addPlot(row=i, col=0, axisItems={"bottom": axis}, viewBox=vb)
            p.setLabel("left", f"U{u}", units="Hz", color=unit_color(i).name())
            p.unit_color = unit_color(i).name()
            p.setMouseEnabled(x=True, y=False)
            p.showAxis("bottom", i == len(units) - 1)
            p.getAxis("left").setWidth(60)
            img = pg.ImageItem(axisOrder="row-major")
            img.setColorMap(self.cmap)
            p.addItem(img)
            line = pg.InfiniteLine(angle=90, movable=True, pen=pg.mkPen("w", width=1, style=Qt.DashLine))
            line.sigDragged.connect(lambda ln: self.set_cursor(ln.value()))
            p.addItem(line)
            head = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen("#76ff03", width=2))
            head.setVisible(False)
            p.addItem(head)
            self.playheads[u] = head
            self.play_unit.addItem(f"Unit {u}", u)
            p.scene().sigMouseClicked.connect(self._clicked)
            if first is None:
                first = p
                p.sigXRangeChanged.connect(self._range_changed)
            else:
                p.setXLink(first)
            self.plots[u], self.images[u], self.cursors[u] = p, img, line

            box = QDoubleSpinBox(decimals=1, minimum=-5000, maximum=5000, singleStep=1.0, suffix=" ms")
            box.setPrefix(f"U{u} ")
            box.setValue(session.offsets.get(u, 0.0) * 1e3)
            box.setToolTip("Shift this unit's audio in time (display only)")
            box.valueChanged.connect(lambda v, u=u: self._offset_changed(u, v))
            self.offset_bar.insertWidget(self.offset_bar.count() - 1, box)
            self.offset_boxes[u] = box

    def set_detections(self, rows: list[dict]) -> None:
        self.detections = rows
        self._draw_boxes()

    # --- window / cursor --------------------------------------------------------

    def view_range(self) -> tuple[float, float]:
        p = next(iter(self.plots.values()), None)
        return tuple(p.viewRange()[0]) if p else (0.0, 0.0)

    def view_start(self) -> float:
        return self.view_range()[0]

    def set_window(self, t0: float, t1: float) -> None:
        p = next(iter(self.plots.values()), None)
        if p is None:
            return
        p.setXRange(t0, t1, padding=0)
        self.timer.start()

    def center_on(self, t: float, cursor: float | None = None) -> None:
        w = self.length.value()
        self.set_window(t - w / 2, t + w / 2)
        self.set_cursor(t if cursor is None else cursor)

    def step(self, frac: float) -> None:
        t0, t1 = self.view_range()
        d = (t1 - t0) * frac
        self.set_window(t0 + d, t1 + d)

    def set_cursor(self, t: float) -> None:
        self.cursor_t = t
        for ln in self.cursors.values():
            if ln.value() != t:
                ln.blockSignals(True)
                ln.setValue(t)
                ln.blockSignals(False)
        self.cursorMoved.emit(t)

    def keyPressEvent(self, e) -> None:
        if e.key() == Qt.Key_Left:
            self.step(-0.5)
        elif e.key() == Qt.Key_Right:
            self.step(0.5)
        else:
            super().keyPressEvent(e)

    # --- playback ----------------------------------------------------------------

    def toggle_play(self) -> None:
        if self.player.playing or self.play_timer.isActive():
            self.stop_playback(move_cursor=True)
        else:
            self.start_playback()

    def _mark_play_unit(self) -> None:
        sel = self.play_unit.currentData()
        for u, p in self.plots.items():
            p.setLabel("left", f"▶ U{u}" if u == sel else f"U{u}", units="Hz", color=p.unit_color)

    def play_unit_named(self, unit: str) -> None:
        i = self.play_unit.findData(unit)
        if i >= 0:
            self.play_unit.setCurrentIndex(i)

    def start_playback(self, t0: float | None = None, t1: float | None = None) -> None:
        """Play the selected unit from the cursor to the end of the window, or from t0 to t1 if given."""
        unit = self.play_unit.currentData()
        if not self.session or unit is None:
            return
        if self.player.playing or self.play_timer.isActive():
            self.stop_playback()
        v0, v1 = self.view_range()
        if t0 is None:
            t0 = self.cursor_t if v0 <= self.cursor_t < v1 - 0.01 * (v1 - v0) else v0
            t1 = t0 + FOLLOW_SPAN_S if self.follow.isChecked() else v1
        elif t1 is None:
            t1 = v1
        x, fs = self.session.read_window(unit, t0, t1)
        if not fs or not np.any(x):
            self.status.setText(f"No audio for unit {unit} from the cursor to the end of the window.")
            return
        speed = float(self.speed.currentData())
        lowpass = float(self.fmax.currentData()) if self.band_limit.isChecked() else None
        y = prepare(x, fs, self.player.output_rate(), speed, lowpass, self.gain.value())
        self._play_t0, self._play_speed = t0, speed
        self.player.play(y)
        for u, head in self.playheads.items():
            head.setValue(t0)
            head.setVisible(True)
        self.play_b.setIcon(self.style().standardIcon(QStyle.SP_MediaStop))
        self.play_b.setText("Stop")
        self.play_timer.start()

    def stop_playback(self, move_cursor: bool = False) -> None:
        t = self.playhead_t()
        self.player.stop()
        self._play_finished()
        if move_cursor:
            self.set_cursor(t)  # so Space resumes from here

    def playhead_t(self) -> float:
        return self._play_t0 + self.player.position_s() * self._play_speed

    def _play_finished(self) -> None:
        self.play_timer.stop()
        for head in self.playheads.values():
            head.setVisible(False)
        self.play_b.setIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        self.play_b.setText("Play")

    def _tick(self) -> None:
        if not self.player.playing:
            return
        t = self.playhead_t()
        for head in self.playheads.values():
            head.setValue(t)
        self.playheadMoved.emit(t)
        if self.follow.isChecked():
            v0, v1 = self.view_range()
            w = v1 - v0
            if t > v1 - 0.05 * w or t < v0:
                self.set_window(t - 0.1 * w, t + 0.9 * w)

    # --- rendering ---------------------------------------------------------------

    def reload(self) -> None:
        if not self.session or not self.plots or self._busy:
            return
        t0, t1 = self.view_range()
        self.start_edit.blockSignals(True)
        self.start_edit.setDateTime(utc_qdt(t0))
        self.start_edit.blockSignals(False)
        self.length.blockSignals(True)
        self.length.setValue(min(t1 - t0, MAX_SPAN_S))
        self.length.blockSignals(False)
        self.windowChanged.emit(t0, t1)
        if t1 - t0 > MAX_SPAN_S:
            self.status.setText(f"Window is {t1 - t0:.0f} s; zoom in to {MAX_SPAN_S:.0f} s or less to draw spectrograms.")
            for img in self.images.values():
                img.clear()
            return
        self._busy = True
        try:
            fmax = float(self.fmax.currentData())
            missing = []
            for u, img in self.images.items():
                x, fs = self.session.read_window(u, t0, t1)
                res = whitened_spectrogram(x, fs, min(fmax, fs / 2), t1 - t0) if fs else None
                if res is None or not np.any(x):
                    img.clear()
                    missing.append(u)
                    continue
                f, t, S = res
                img.setImage(S, autoLevels=False, levels=(0, self.vmax.value()))
                dt = t[1] - t[0] if t.size > 1 else 0
                img.setRect(QRectF(t0 + t[0] - dt / 2, 0, t[-1] - t[0] + dt, f[-1]))
                self.plots[u].setYRange(0, f[-1], padding=0)
            self._loaded = (t0, t1)
            msg = datetime.fromtimestamp(t0, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            self.status.setText(f"{msg}, {t1 - t0:.1f} s" + (f"; no audio for unit {', '.join(missing)}" if missing else "")
                                + self._timing_text(t0, t1))
        finally:
            self._busy = False
        self._draw_boxes()
        self._draw_search()

    def _timing_text(self, t0: float, t1: float) -> str:
        """Which clock times each unit's audio in the window, and a warning if they are not comparable."""
        parts, coarse = [], []
        for u in self.plots:
            ms = self.session.methods_in_window(u, t0, t1)
            if not ms:
                continue
            parts.append(f"U{u} {'/'.join(ms)}")
            if any(m.split("+")[0] not in ("pps-audio", "alsa-ts") for m in ms):
                coarse.append(u)
        if not parts:
            return ""
        text = "  ·  timing: " + ", ".join(parts)
        if coarse and len(coarse) < len(parts):
            text += f"  ⚠ unit {', '.join(coarse)} only has metadata timing (±50 ms or worse)"
        return text

    def _levels(self) -> None:
        for img in self.images.values():
            img.setLevels((0, self.vmax.value()))

    def _draw_boxes(self) -> None:
        for p, it in self.boxes:
            p.removeItem(it)
        self.boxes.clear()
        if not self.session:
            return
        t0, t1 = self._loaded
        hidden = {k for k, a in self.kind_actions.items() if not a.isChecked()}
        for d in self.detections:
            u = d["unit"]
            if d["kind"] in hidden or u not in self.plots:
                continue
            a, b = detection_times(self.session, d)
            if b < t0 or a > t1:
                continue
            r = QGraphicsRectItem(a, d["f_low"], b - a, d["f_high"] - d["f_low"])
            r.setPen(KIND_PENS.get(d["kind"], pg.mkPen("w")))
            lab = f', labelled {d["label"]}' if d.get("label") else ""
            r.setToolTip(f'{d["kind"]} score {d["score"]:.1f}, {d["f_low"]:.0f}-{d["f_high"]:.0f} Hz{lab}')
            self.plots[u].addItem(r)
            self.boxes.append((self.plots[u], r))

    # --- events -----------------------------------------------------------------

    def _range_changed(self, *_):
        self.timer.start()

    def _start_edited(self) -> None:
        t0 = self.start_edit.dateTime().toMSecsSinceEpoch() / 1000
        self.set_window(t0, t0 + self.length.value())

    def _offset_changed(self, unit: str, ms: float) -> None:
        self.session.offsets[unit] = ms / 1e3
        self.timer.start()

    def _clicked(self, ev) -> None:
        if ev.button() != Qt.LeftButton:
            return
        for u, p in self.plots.items():
            if p.vb.sceneBoundingRect().contains(ev.scenePos()):
                t = p.vb.mapSceneToView(ev.scenePos()).x()
                self.play_unit.setCurrentIndex(self.play_unit.findData(u))
                box = self.search_boxes.get(u)
                if ev.double() and box and box[0] - PLAY_PAD_S <= t <= box[1] + PLAY_PAD_S:
                    self.set_cursor(box[0])
                    self.start_playback(box[0] - PLAY_PAD_S, box[1] + PLAY_PAD_S)
                else:
                    self.set_cursor(t)
                return

    # --- find a sound on the other drifters ---------------------------------------

    def _box_drawn(self, unit: str, r: QRectF) -> None:
        """A box drawn on a unit's row (display coordinates): search for what is in it."""
        if not self.session:
            return
        off = self.session.offsets.get(unit, 0.0)
        sel = search.Selection(unit, r.left() - off, r.right() - off, max(1.0, r.top()), r.bottom())
        if sel.duration < search.MIN_SELECTION_S or sel.f_high - sel.f_low < 2.0:
            return  # a click-and-wiggle, not a box
        self.run_search(sel)

    def run_search(self, sel: search.Selection) -> search.SearchResult | None:
        """Find the selection on every other unit, and draw the result."""
        if not self.session:
            return None
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.search_result = search.find(search.SessionSource(self.session), sel, self.search_settings())
        finally:
            QApplication.restoreOverrideCursor()
        self.search_info.setText(search_summary(self.search_result))
        self._draw_search()
        self.searchChanged.emit(self.search_result)
        return self.search_result

    def search_settings(self) -> search.Settings:
        return search.Settings(self.find_method.currentData(), self.sound_speed.value(), self.sound_speed_tol.value())

    def _rerun_search(self) -> None:
        if self.search_result is not None:
            self.run_search(self.search_result.selection)

    def clear_search(self) -> None:
        had = self.search_result is not None
        self.search_result = None
        self.search_info.clear()
        self._draw_search()
        if had:
            self.searchChanged.emit(None)

    def _draw_search(self) -> None:
        for p, it in self.search_items:
            p.removeItem(it)
        self.search_items.clear()
        self.search_boxes.clear()
        res = self.search_result
        if not self.session or res is None or res.selection.unit not in self.plots:
            return
        sel = res.selection

        def add(unit, item):
            self.plots[unit].addItem(item, ignoreBounds=True)
            self.search_items.append((self.plots[unit], item))

        def box(unit, t0, t1, colour, style, tip):
            off = self.session.offsets.get(unit, 0.0)
            r = QRectF(t0 + off, sel.f_low, t1 - t0, sel.f_high - sel.f_low)
            it = QGraphicsRectItem(r)
            it.setPen(pg.mkPen(colour, width=2, style=style))
            it.setToolTip(tip)
            add(unit, it)
            self.search_boxes[unit] = (r.left(), r.right())
            return r

        box(sel.unit, sel.t0, sel.t1, SELECTION_COLOUR, Qt.SolidLine,
            f"selection: {sel.duration * 1e3:.0f} ms, {sel.f_low:.0f}-{sel.f_high:.0f} Hz, {res.method}"
            + (f", clock {res.clock}" if res.clock else ""))
        for u, m in res.matches.items():
            if u not in self.plots:
                continue
            off = self.session.offsets.get(u, 0.0)
            if math.isfinite(m.max_lag_s):
                region = pg.LinearRegionItem((sel.t0 - m.max_lag_s + off, sel.t1 + m.max_lag_s + off), movable=False,
                                             brush=pg.mkBrush(255, 255, 255, 22), pen=pg.mkPen(None))
                region.setToolTip(f"searched ±{m.max_lag_s * 1e3:.0f} ms")
                add(u, region)
            if not m.ok:
                txt = pg.TextItem(m.status, color="#bbbbbb", anchor=(0, 0))
                txt.setPos(sel.t0 + off, sel.f_high)
                add(u, txt)
                continue
            colour = GRADE_COLOURS.get(m.grade, "#ffffff")
            r = box(u, sel.t0 + m.delay_s, sel.t1 + m.delay_s, colour, Qt.DashLine, match_tooltip(m, res.settings))
            txt = pg.TextItem(f"{m.delay_s * 1e3:+.1f} ms  {m.peak:.2f}", color=colour, anchor=(0, 0))
            txt.setPos(r.left(), r.bottom())
            add(u, txt)


def match_tooltip(m: search.Match, settings: search.Settings | None = None) -> str:
    lines = [f"delay {m.delay_s * 1e3:+.2f} ms ({m.grade})",
             f"peak {m.peak:.2f}, chance {m.chance:.2f}" + (f" (beaten by {m.beaten:.0%} of {m.null_blocks} "
                                                             f"unrelated stretches)" if m.null_blocks else ""),
             f"PSR {m.psr:.2f}" + (f", next best {m.second_delay_s * 1e3:+.1f} ms"
                                   if math.isfinite(m.second_delay_s) else ""),
             f"searched ±{m.max_lag_s * 1e3:.0f} ms" + (f" ({m.distance_m:.0f} m away" if math.isfinite(m.distance_m)
                                                        else " (position unknown")
             + (f", sound at ≥ {settings.slowest_sound_speed:.0f} m/s)" if settings else ")"),
             f"{m.method}" + (" (noise from its search stretch: no clean stretch before it)"
                              if m.noise == "search stretch" else "") + f", clock {m.clock or '?'}"]
    if math.isfinite(m.independent_delay_s) and abs(m.independent_delay_s - m.delay_s) > 1e-4:
        lines.append(f"highest peak alone: {m.independent_delay_s * 1e3:+.2f} ms (moved by the joint choice)")
    if m.alternatives:
        lines.append("other peaks: " + ", ".join(f"{t * 1e3:+.1f} ms ({p:.2f})" for t, p in m.alternatives))
    return "\n".join(lines)


def search_summary(res: search.SearchResult) -> str:
    s = res.selection
    cfg = res.settings
    head = (f"Find U{s.unit} {s.duration * 1e3:.0f} ms, {s.f_low:.0f}-{s.f_high:.0f} Hz, "
            f"{cfg.sound_speed:.0f} ± {cfg.sound_speed_tol:.0f} m/s")
    if res.status != "ok":
        return f"{head}: {res.status}"
    parts = []
    for m in res.matches.values():
        if m.ok:
            c = GRADE_COLOURS.get(m.grade, "#ffffff")
            parts.append(f"U{m.unit} <span style='color:{c}'>{m.delay_s * 1e3:+.1f} ms</span> "
                         f"(peak {m.peak:.2f} vs {m.chance:.2f}, {m.grade})")
        else:
            parts.append(f"U{m.unit} {m.status}")
    text = f"{head}: " + " · ".join(parts)
    if res.closures:
        worst = max(abs(v) for v in res.closures.values())
        text += f" · closures within {worst * 1e3:.2f} ms" + (" (joint)" if res.joint else "")
    if res.method != cfg.method:
        text += (f" · ⚠ U{s.unit} has no noise stretch to whiten the template: every drifter {res.method} "
                 f"instead of {cfg.method}")
    coarse = {m.clock for m in res.matches.values() if m.ok} | {res.clock}
    if any(c and c.split("+")[0] not in ("pps-audio", "alsa-ts") for c in coarse):
        text += " · ⚠ metadata timing: delays include clock errors"
    return text


def detection_times(session: Session, d: dict) -> tuple[float, float]:
    """Start/end GPS time of a detection under the session's current clocks and offsets."""
    rec = session.by_stem(d["file"])
    c = session.clock(rec) if rec else None
    off = session.offsets.get(d["unit"], 0.0)
    if c is None:
        return d["t_start"] + off, d["t_end"] + off
    return float(c.time(d["start"])) + off, float(c.time(d["end"])) + off
