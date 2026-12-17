"""Drifter viewer: pick recordings, run detection, and review aligned spectrograms against buoy positions."""

from __future__ import annotations

import argparse
import dataclasses
import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import (QAbstractTableModel, QModelIndex, QSettings, QSortFilterProxyModel, Qt, QThread, QTimer,
                            Signal)
from PySide6.QtGui import QAction, QBrush, QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMainWindow, QMessageBox, QProgressBar, QPushButton, QSplitter,
                               QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..analysis import classes, locate, search
from ..analysis.gpx import read_gpx
from ..analysis.io import Recording, from_paths, scan
from ..analysis.labels import LabelStore, labels_path
from ..analysis.pipeline import Config, process_safe, read_csv, write_csv
from ..analysis.session import Session
from ..analysis.timing import METHODS, FileClock, file_clock
from .mapview import MapView
from .specview import SpecView, detection_times

NUMERIC = {"t_onset", "t_peak", "t_start", "t_end", "fs", "f_low", "f_high", "score", "snr_db",
           "clock_uncertainty_s", "lat", "lon"}
INTEGER = {"onset", "peak", "start", "end"}


def normalize(row: dict) -> dict:
    """Detection row with numeric fields parsed (CSV rows are all strings)."""
    out = dict(row)
    for k in NUMERIC & out.keys():
        out[k] = float(out[k])
    for k in INTEGER & out.keys():
        out[k] = int(out[k])
    return out


def utc(t: float, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime(fmt)


def seconds_text(s: float) -> str:
    """Short human form of a small time, e.g. '0.7 µs', '20 µs', '50 ms'."""
    if s < 10e-6:
        return f"{s * 1e6:.1f} µs"
    if s < 1e-3:
        return f"{s * 1e6:.0f} µs"
    return f"{s * 1e3:.0f} ms" if s < 1 else f"{s:.1f} s"


# Clock column colours: PPS edges in the audio, kernel timestamps, then metadata-only anchors
CLOCK_COLOURS = {"pps-audio": QColor(76, 175, 80, 110), "alsa-ts": QColor(255, 193, 7, 110)}
METADATA_COLOUR = QColor(244, 67, 54, 110)
CLOCK_HELP = {
    "pps-audio": "GPS PPS edges recorded on channel 2, interpolated between edges (~1 µs)",
    "alsa-ts": "kernel capture timestamps from the .tim sidecar, via the .gps PPS records (~10-20 µs)",
    "mtime": "metadata only: wav modification time (~50 ms)",
    "gpsd": "metadata only: gpsd device activation time (~0.2 s)",
    "name": "metadata only: file name timestamp (~1 s)",
}


def clock_colour(method: str) -> QColor:
    return CLOCK_COLOURS.get(method.split("+")[0], METADATA_COLOUR)


# Label column: the detector was right / found a different real sound / found noise / reviewer unsure
LABEL_COLOURS = {"right": QColor(76, 175, 80, 110), "other": QColor(255, 193, 7, 110),
                 "noise": QColor(244, 67, 54, 110), "unsure": QColor(158, 158, 158, 110)}


def label_colour(d: dict) -> QColor | None:
    lab = d.get("label") or ""
    if not lab:
        return None
    if lab == d["kind"]:
        return LABEL_COLOURS["right"]
    return LABEL_COLOURS.get(lab, LABEL_COLOURS["other"])


# Keys for labelling: 1-9 the sound classes in registry order, 0 noise, ? unsure
LABEL_KEYS = {**{str(i): name for i, name in enumerate(list(classes.REGISTRY)[:9], 1)},
              "0": classes.NOISE, "?": classes.UNSURE}


# --- PPS clock worker ----------------------------------------------------------

class ClockWorker(QThread):
    """Computes PPS-channel clocks (slow: reads every sample of channel 2) into the disk cache."""
    done = Signal(object, int, int)  # recording, files done, total

    def __init__(self, recs: list[Recording], carried: dict[Recording, float]):
        super().__init__()
        self.recs, self.carried = recs, carried
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        for i, rec in enumerate(self.recs, 1):
            if self._stop:
                return
            try:
                # computes and caches; the session then picks the result up from the cache
                file_clock(rec, "pps-audio", carried_offset=self.carried.get(rec))
            except (OSError, ValueError):
                pass
            self.done.emit(rec, i, len(self.recs))


# --- detection worker --------------------------------------------------------

class DetectWorker(QThread):
    progress = Signal(int, int, str, int, str)  # done, total, stem, n detections, error
    result = Signal(object, list)               # recording, rows

    def __init__(self, recs: list[Recording], cfg: Config, carried: dict[Recording, float], jobs: int | None = None):
        super().__init__()
        self.recs, self.cfg, self.carried, self.jobs = recs, cfg, carried, jobs
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        # spawn, not fork: forking a process that is running Qt threads can deadlock
        with ProcessPoolExecutor(self.jobs, mp_context=multiprocessing.get_context("spawn")) as ex:
            futs = [ex.submit(process_safe, (r, self.cfg, None, self.carried.get(r))) for r in self.recs]
            for i, fut in enumerate(as_completed(futs), 1):
                if self._stop:
                    ex.shutdown(cancel_futures=True)
                    return
                rec, rows, err = fut.result()
                self.result.emit(rec, rows)
                self.progress.emit(i, len(futs), rec.stem, len(rows), err or "")


# --- detections table --------------------------------------------------------

class DetectionModel(QAbstractTableModel):
    HEADERS = ["Unit", "Kind", "Label", "Onset (UTC)", "f low", "f high", "Score", "SNR dB", "File"]
    COL_LABEL = 2

    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, s, orient, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orient == Qt.Horizontal:
            return self.HEADERS[s]

    def data(self, idx, role=Qt.DisplayRole):
        d = self.rows[idx.row()]
        c = idx.column()
        lab = d.get("label") or ""
        if role == Qt.DisplayRole:
            return [d["unit"], d["kind"], lab, utc(d["t_onset"], "%Y-%m-%d %H:%M:%S.%f")[:-3],
                    f'{d["f_low"]:.0f}', f'{d["f_high"]:.0f}', f'{d["score"]:.1f}', f'{d["snr_db"]:.1f}',
                    d["file"]][c]
        if role == Qt.UserRole:  # sort key
            return [d["unit"], d["kind"], lab, d["t_onset"], d["f_low"], d["f_high"], d["score"], d["snr_db"],
                    d["file"]][c]
        if role == Qt.BackgroundRole and c == self.COL_LABEL:
            col = label_colour(d)
            return QBrush(col) if col else None
        if role == Qt.ToolTipRole and c == self.COL_LABEL and d.get("label_notes"):
            return d["label_notes"]

    def row_changed(self, r: int) -> None:
        self.dataChanged.emit(self.index(r, 0), self.index(r, self.columnCount() - 1))


class DetectionFilter(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.kind = "upcall"
        self.min_score = 0.0
        self.labelled = "any"  # any / unlabelled / labelled
        self.setSortRole(Qt.UserRole)

    def filterAcceptsRow(self, r, parent):
        d = self.sourceModel().rows[r]
        if self.labelled != "any" and bool(d.get("label")) != (self.labelled == "labelled"):
            return False
        return (self.kind == "all" or d["kind"] == self.kind) and d["score"] >= self.min_score


# --- main window -------------------------------------------------------------

class MainWindow(QMainWindow):
    FILE_HEADERS = ["Unit", "Folder", "#", "Start (UTC)", "Dur (s)", "Ch", "Clock", "±", "GPS", "Detections"]
    COL_CLOCK, COL_UNC = 6, 7

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Drifter TDOA viewer")
        # PPS-channel clocks are slow to compute, so load with the cached ones and fill in the rest
        # in the background (ClockWorker)
        self.session = Session(compute_pps=False)
        self.detections: list[dict] = []
        self.labels: LabelStore | None = None  # saved next to the loaded/exported detections CSV
        self.settings = QSettings("drifter", "tdoa-gui")
        self.worker: DetectWorker | None = None
        self.clock_worker: ClockWorker | None = None
        self._clock_refresh = QTimer(self, singleShot=True, interval=1500)
        self._clock_refresh.timeout.connect(self._clocks_updated)

        # files
        self.files = QTableWidget(0, len(self.FILE_HEADERS))
        self.files.setHorizontalHeaderLabels(self.FILE_HEADERS)
        self.files.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.files.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.files.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.files.verticalHeader().hide()
        self.files.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.files.itemSelectionChanged.connect(self._file_selection)
        self.files.cellDoubleClicked.connect(self._file_activated)
        open_b, add_b = QPushButton("Open folder…"), QPushButton("Add files…")
        open_b.clicked.connect(self.open_folder)
        add_b.clicked.connect(self.add_files)
        sel_unit = QComboBox()
        sel_unit.setToolTip("Select every file overlapping the current spectrogram window, or all of one unit")
        self.sel_unit = sel_unit
        sel_unit.activated.connect(self._select_shortcut)

        # detection controls
        # one check box and threshold per sound class that has a detector (tdoa.analysis.classes)
        self.kind_boxes: dict[str, tuple[QCheckBox, QDoubleSpinBox | None]] = {}
        for name in classes.detectors():
            c = classes.get(name)
            cb = QCheckBox(c.label, checked=True)
            cb.setToolTip(c.description)
            thr = None
            if c.threshold_field:
                lo, hi = c.threshold_range
                thr = QDoubleSpinBox(decimals=1, minimum=lo, maximum=hi, suffix=c.threshold_suffix,
                                     value=getattr(c.default_params(), c.threshold_field))
            self.kind_boxes[name] = (cb, thr)
        self.clock = QComboBox()
        self.clock.addItems(["best", *METHODS])
        self.clock.setToolTip("How each file's samples are timed. 'best' uses the most accurate source "
                              "available per file:\n" + "\n".join(f"  {m}: {h}" for m, h in CLOCK_HELP.items()))
        self.clock.currentTextChanged.connect(self._clock_changed)
        self.run_b = QPushButton("Run detection on selected files")
        self.run_b.clicked.connect(self.run_detection)
        self.cancel_b = QPushButton("Cancel", enabled=False)
        self.cancel_b.clicked.connect(lambda: self.worker and self.worker.stop())
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m files")
        self.progress_msg = QLabel(wordWrap=True)

        form = QFormLayout()
        kinds = QHBoxLayout()
        for cb, _ in self.kind_boxes.values():
            kinds.addWidget(cb)
        form.addRow("Detectors", kinds)
        for name, (_, thr) in self.kind_boxes.items():
            if thr is not None:
                form.addRow(f"{classes.get(name).label} threshold", thr)
        form.addRow("Clock anchor", self.clock)
        det_box = QGroupBox("Detection")
        dl = QVBoxLayout(det_box)
        dl.addLayout(form)
        rb = QHBoxLayout()
        rb.addWidget(self.run_b, 1)
        rb.addWidget(self.cancel_b)
        dl.addLayout(rb)
        dl.addWidget(self.progress)
        dl.addWidget(self.progress_msg)

        left = QWidget()
        ll = QVBoxLayout(left)
        fb = QHBoxLayout()
        fb.addWidget(open_b)
        fb.addWidget(add_b)
        ll.addLayout(fb)
        sb = QHBoxLayout()
        sb.addWidget(QLabel("Select:"))
        sb.addWidget(sel_unit, 1)
        ll.addLayout(sb)
        ll.addWidget(self.files, 1)
        ll.addWidget(det_box)

        # views
        self.map = MapView()
        self.spec = SpecView()
        self.spec.cursorMoved.connect(self.map.set_time)
        self.spec.playheadMoved.connect(self.map.set_time)
        QShortcut(QKeySequence(Qt.Key_Space), self, self.spec.toggle_play)
        self.spec.windowChanged.connect(self._window_changed)
        self.spec.searchChanged.connect(self._search_changed)
        for w, key in ((self.spec.sound_speed, "sound_speed"), (self.spec.sound_speed_tol, "sound_speed_tol")):
            w.setValue(float(self.settings.value(key, w.value())))
            w.valueChanged.connect(lambda v, key=key: self.settings.setValue(key, v))

        # detections table
        self.det_model = DetectionModel()
        self.det_proxy = DetectionFilter()
        self.det_proxy.setSourceModel(self.det_model)
        self.det_table = QTableView()
        self.det_table.setModel(self.det_proxy)
        self.det_table.setSortingEnabled(True)
        self.det_table.sortByColumn(2, Qt.AscendingOrder)
        self.det_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.det_table.verticalHeader().hide()
        self.det_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.det_table.doubleClicked.connect(self._detection_activated)
        self.det_table.activated.connect(self._detection_activated)
        self.det_table.selectionModel().currentRowChanged.connect(self._current_detection_changed)
        self.kind_filter = QComboBox()
        for c in classes.REGISTRY.values():
            self.kind_filter.addItem(c.label, c.name)
        self.kind_filter.addItem("All", "all")
        self.kind_filter.currentIndexChanged.connect(self._filter_changed)
        self.label_filter = QComboBox()
        for text, k in (("Any", "any"), ("Unlabelled", "unlabelled"), ("Labelled", "labelled")):
            self.label_filter.addItem(text, k)
        self.label_filter.currentIndexChanged.connect(self._filter_changed)
        self.min_score = QDoubleSpinBox(decimals=1, minimum=0, maximum=100, value=0)
        self.min_score.valueChanged.connect(self._filter_changed)
        self.det_count = QLabel()
        det_w = QWidget()
        dw = QVBoxLayout(det_w)
        dw.setContentsMargins(0, 0, 0, 0)
        dh = QHBoxLayout()
        dh.addWidget(QLabel("<b>Detections</b>  (double-click to view)"))
        dh.addStretch()
        dh.addWidget(QLabel("Kind"))
        dh.addWidget(self.kind_filter)
        dh.addWidget(QLabel("Min score"))
        dh.addWidget(self.min_score)
        dh.addWidget(QLabel("Labels"))
        dh.addWidget(self.label_filter)
        dh.addWidget(self.det_count)
        dw.addLayout(dh)
        dw.addWidget(self.det_table)
        dw.addLayout(self._label_bar())

        top = QSplitter(Qt.Horizontal)
        top.addWidget(self.map)
        top.addWidget(self.spec)
        top.setSizes([450, 1050])
        right = QSplitter(Qt.Vertical)
        right.addWidget(top)
        right.addWidget(det_w)
        right.setSizes([650, 250])
        main = QSplitter(Qt.Horizontal)
        main.addWidget(left)
        main.addWidget(right)
        main.setSizes([720, 1280])
        self.setCentralWidget(main)

        self._menus()
        self.statusBar().showMessage("Open a deployment folder or add .wav/.gps files to begin.")

    def _menus(self) -> None:
        m = self.menuBar().addMenu("&File")
        for text, key, fn in (("Open folder…", QKeySequence.Open, self.open_folder),
                              ("Add files…", None, self.add_files),
                              ("Add GPS track (GPX)…", None, self.add_gpx),
                              ("Clear", None, self.clear),
                              (None, None, None),
                              ("Load detections CSV…", None, self.load_csv),
                              ("Export detections CSV…", QKeySequence.Save, self.export_csv),
                              ("Save labels", None, self.save_labels),
                              (None, None, None),
                              ("Quit", QKeySequence.Quit, self.close)):
            if text is None:
                m.addSeparator()
                continue
            a = QAction(text, self)
            if key:
                a.setShortcut(key)
            a.triggered.connect(fn)
            m.addAction(a)

    # --- loading ----------------------------------------------------------------

    def open_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Open deployment folder")
        if d:
            self.load(scan(d, include_gps_only=True))
            self.load_gpx_in(d)

    def add_gpx(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add GPS tracks", "", "GPX files (*.gpx)")
        for p in paths:
            self.load_gpx(p)

    def load_gpx(self, path: str | os.PathLike, label: str | None = None) -> None:
        """Draw another GPS's track (GPX) on the map, such as the base station's."""
        try:
            g = read_gpx(path)
        except (OSError, ValueError) as e:  # ElementTree's ParseError is a ValueError
            QMessageBox.warning(self, "Can't read GPX", f"{path}: {e}")
            return
        self.map.add_overlay(g, label or Path(path).stem)
        tr = g.track()
        self.statusBar().showMessage(f"GPS track {label or Path(path).stem}: {tr.t.size} points, "
                                     f"{len(g.waypoints)} waypoints")

    def load_gpx_in(self, folder: str | os.PathLike) -> None:
        """Add the .gpx files at the top of an opened folder (not in subfolders)."""
        for p in sorted(Path(folder).glob("*.gpx")):
            self.load_gpx(p)

    def add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add recordings", "", "Drifter files (*.wav *.gps *.log *.tim)")
        if paths:
            self.load(from_paths(paths), replace=False)

    def clear(self) -> None:
        self._stop_clock_worker()
        self.map.clear_overlays()
        self.session.clear()
        self.detections = []
        self._refresh()

    def load(self, recs: list[Recording], replace: bool = True) -> None:
        if not recs:
            QMessageBox.information(self, "No recordings", "No drifter .wav or .gps files were found.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self._stop_clock_worker()
        try:
            if replace:
                self.session.clear()
                self.detections = []
            self.session.add(recs)
            for r in self.session.recordings:  # parse metadata now so browsing is responsive
                self.session.clock(r)
            self._refresh()
            self._initial_window()
        finally:
            QApplication.restoreOverrideCursor()
        self._start_clock_worker()

    # --- PPS clocks in the background --------------------------------------------

    def _search_changed(self, res: search.SearchResult | None) -> None:
        """Locate a sound found on several drifters and draw it on the map."""
        if res is None:
            self.map.clear_location()
            return
        sel = res.selection
        self.map.set_time(0.5 * (sel.t0 + sel.t1))  # drifters where they were when it was heard
        self.map.show_location(locate.locate(res, search.SessionSource(self.session)))

    def _start_clock_worker(self) -> None:
        self._stop_clock_worker()
        pending = self.session.pending()
        if not pending:
            return
        self.clock_worker = ClockWorker(pending, self.session.carried_offsets())
        self.clock_worker.done.connect(self._clock_done)
        self.clock_worker.finished.connect(self._clock_worker_finished)
        self.clock_worker.start()

    def _stop_clock_worker(self) -> None:
        if self.clock_worker:
            self.clock_worker.done.disconnect(self._clock_done)
            self.clock_worker.stop()
            self.clock_worker.wait()
            self.clock_worker = None

    def _clock_done(self, rec: Recording, i: int, n: int) -> None:
        self.session.forget_clock(rec)
        self._update_file_row(rec)
        self.statusBar().showMessage(f"Timing files from their PPS channel: {i} / {n}…")
        if not self._clock_refresh.isActive():
            self._clock_refresh.start()  # redraw the spectrograms at most every 1.5 s

    def _clock_worker_finished(self) -> None:
        self.clock_worker = None
        self._clock_refresh.stop()
        self._clocks_updated()
        n = sum(1 for r in self.session.recordings if (c := self.session.clock(r)) and c.method == "pps-audio")
        self.statusBar().showMessage(f"{len(self.session.recordings)} recordings from {len(self.session.units)} "
                                     f"units; {n} timed from their PPS channel")

    def _clocks_updated(self) -> None:
        self.spec.reload()
        self.map.set_session(self.session)

    def _refresh(self) -> None:
        self.map.set_session(self.session)
        self.spec.set_session(self.session)
        self._fill_files()
        self._set_detections(self.detections)
        self.sel_unit.clear()
        self.sel_unit.addItem("…")
        self.sel_unit.addItem("Files in spectrogram window", "window")
        for u in self.session.units:
            self.sel_unit.addItem(f"All of unit {u}", u)
        n = len(self.session.recordings)
        self.statusBar().showMessage(f"{n} recordings from {len(self.session.units)} units")

    def _initial_window(self) -> None:
        # start at the earliest file start at which the most units have audio
        clocks = [(r.unit, c) for r in self.session.recordings if (c := self.session.clock(r))]
        if not clocks:
            return
        w = self.spec.length.value()

        def n_units(t: float) -> int:
            return len({u for u, c in clocks if c.t0 <= t and c.t_end >= t + w})

        t0 = max(sorted(c.t0 for _, c in clocks), key=n_units)
        self.spec.set_window(t0, t0 + w)
        self.spec.set_cursor(t0 + w / 2)

    def _fill_files(self) -> None:
        counts: dict[str, dict[str, int]] = {}
        for d in self.detections:
            c = counts.setdefault(d["file"], {})
            c[d["kind"]] = c.get(d["kind"], 0) + 1
        order = {k: i for i, k in enumerate(classes.REGISTRY)}
        self.files.setSortingEnabled(False)
        self.files.setRowCount(len(self.session.recordings))
        for i, r in enumerate(self.session.recordings):
            c = self.session.clock(r)
            try:
                ch = str(r.info().channels) if r.has_audio else "–"
            except (OSError, ValueError):
                ch = "?"
            vals = [r.unit, r.deployment, f"{r.number:03d}", utc(c.t0 if c else r.name_time),
                    f"{c.n_frames / c.fs:.1f}" if c else "", ch, "", "",
                    "yes" if r.gps_path.exists() else "no",
                    ", ".join(f"{n} {k}" for k, n in sorted(counts.get(r.stem, {}).items(),
                                                            key=lambda kv: order.get(kv[0], 99)))]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j == 0:
                    it.setData(Qt.UserRole, r)
                self.files.setItem(i, j, it)
            self._set_clock_cells(i, r, c)
        self.files.setSortingEnabled(True)
        self.files.sortItems(0, Qt.AscendingOrder)  # stable, so folders and file numbers stay in order

    def _set_clock_cells(self, row: int, rec: Recording, c: FileClock | None) -> None:
        clock_it, unc_it = self.files.item(row, self.COL_CLOCK), self.files.item(row, self.COL_UNC)
        if c is None:
            clock_it.setText("")
            unc_it.setText("")
            return
        clock_it.setText(c.method + (" (PPS…)" if c.pending else ""))
        clock_it.setBackground(QBrush(clock_colour(c.method)))
        unc_it.setText(seconds_text(c.uncertainty_s))
        tip = [f"<b>{rec.stem}</b> ({rec.deployment})",
               f"Clock: {c.method}: {CLOCK_HELP.get(c.method.split('+')[0], '')}",
               f"Uncertainty of sample times: ±{seconds_text(c.uncertainty_s)}",
               f"ADC sample rate: {c.fs:.3f} Hz ({(c.fs / round(c.fs) - 1) * 1e6:+.2f} ppm)"]
        if c.method.startswith("pps-audio"):
            tip.append(f"Drift within file (RMS from a straight line): {seconds_text(c.residual_s)}")
        if c.method.endswith("+carried"):
            tip.append("Recorded before the GPS set the Pi's clock; offset carried from a later file")
        if c.pending:
            tip.append("<i>Computing a clock from the PPS channel in the background…</i>")
        log = self.session.log(rec)
        if log.params:
            keys = ("CODE_VERSION", "CHANNELS", "ADC_GAIN", "PPS_GAIN", "SAMPLE_RATE", "FILE_DURATION")
            tip += ["", "From the .log:"] + [f"&nbsp;&nbsp;{k}={log.params[k]}" for k in keys if k in log.params]
        if log.volts is not None:
            tip.append(f"&nbsp;&nbsp;Pi core voltage: {log.volts:.3f} V")
        if log.leap_status:
            tip.append(f"&nbsp;&nbsp;chrony leap status: {log.leap_status}")
        html = "<br>".join(tip)
        for j in range(self.files.columnCount()):
            self.files.item(row, j).setToolTip(html)

    def _update_file_row(self, rec: Recording) -> None:
        for row in range(self.files.rowCount()):
            if self.files.item(row, 0).data(Qt.UserRole) == rec:
                c = self.session.clock(rec)
                self._set_clock_cells(row, rec, c)
                if c:
                    self.files.item(row, 3).setText(utc(c.t0))
                    self.files.item(row, 4).setText(f"{c.n_frames / c.fs:.1f}")
                return

    def selected_recordings(self) -> list[Recording]:
        rows = {i.row() for i in self.files.selectedIndexes()}
        return [self.files.item(r, 0).data(Qt.UserRole) for r in sorted(rows)]

    # --- detection ----------------------------------------------------------------

    def run_detection(self) -> None:
        recs = [r for r in self.selected_recordings() if r.has_audio]
        if not recs:
            QMessageBox.information(self, "Nothing selected", "Select one or more recordings with audio first.")
            return
        kinds = tuple(k for k, (cb, _) in self.kind_boxes.items() if cb.isChecked())
        if not kinds:
            return
        params = {}
        for k in kinds:
            c, thr = classes.get(k), self.kind_boxes[k][1]
            params[k] = (dataclasses.replace(c.default_params(), **{c.threshold_field: thr.value()})
                         if thr is not None else c.default_params())
        cfg = Config(kinds=kinds, params=params, clock_method=self.clock.currentText())
        stems = {r.stem for r in recs}
        self.detections = [d for d in self.detections if d["file"] not in stems]
        self.worker = DetectWorker(recs, cfg, self.session.carried_offsets())
        self.worker.result.connect(self._detect_result)
        self.worker.progress.connect(self._detect_progress)
        self.worker.finished.connect(self._detect_finished)
        self.progress.setRange(0, len(recs))
        self.progress.setValue(0)
        self.run_b.setEnabled(False)
        self.cancel_b.setEnabled(True)
        self.errors = []
        self.worker.start()

    def _detect_result(self, rec: Recording, rows: list) -> None:
        self.detections += [normalize(r) for r in rows]

    def _detect_progress(self, i: int, n: int, stem: str, k: int, err: str) -> None:
        self.progress.setValue(i)
        if err:
            self.errors.append(f"{stem}: {err}")
        self.progress_msg.setText(f"{stem}: " + (f"error {err}" if err else f"{k} detections"))

    def _detect_finished(self) -> None:
        self.run_b.setEnabled(True)
        self.cancel_b.setEnabled(False)
        self.worker = None
        self.detections.sort(key=lambda d: d["t_onset"])
        if self.labels is not None:
            self.labels.apply(self.detections)  # labels survive re-running the detector
        self._set_detections(self.detections)
        self._fill_files()
        if self.errors:
            QMessageBox.warning(self, "Some files failed", "\n".join(self.errors[:20]))

    def _set_detections(self, rows: list[dict]) -> None:
        self.det_model.set_rows(rows)
        self.spec.set_detections(rows)
        self._filter_changed()

    def _filter_changed(self, *_) -> None:
        self.det_proxy.kind = self.kind_filter.currentData() or "upcall"
        self.det_proxy.min_score = self.min_score.value()
        self.det_proxy.labelled = self.label_filter.currentData() or "any"
        self.det_proxy.invalidateFilter()
        self._update_det_count()

    def _update_det_count(self) -> None:
        n_lab = sum(1 for d in self.detections if d.get("label"))
        self.det_count.setText(f"{self.det_proxy.rowCount()} shown / {len(self.detections)} total, {n_lab} labelled")

    def load_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load detections", "", "CSV (*.csv)")
        if path:
            self.load_detections(path)

    def load_detections(self, path: str) -> None:
        """Load a detections CSV (tdoa-detect output or a label queue) and its labels file, if any."""
        try:
            rows = [normalize(r) for r in read_csv(path)]
            store = LabelStore(labels_path(path))
        except (KeyError, ValueError) as e:
            QMessageBox.warning(self, "Could not read detections", f"{path}\n{e!r}")
            return
        store.apply(rows)
        self.labels = store
        self.detections = sorted(rows, key=lambda d: d["t_onset"])
        self._set_detections(self.detections)
        self._fill_files()
        self.label_status.setText(f"{len(store)} labels in {store.path.name}" if len(store)
                                  else f"Labels will be saved to {store.path.name}")

    def export_csv(self) -> None:
        if not self.detections:
            QMessageBox.information(self, "No detections", "Run detection or load a CSV first.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export detections", "detections.csv", "CSV (*.csv)")
        if path:
            self.export_detections(path)

    def export_detections(self, path: str) -> None:
        write_csv(self.detections, path)  # keeps extra columns (labels, queue notes)
        # labels follow the detections: from now on they are saved next to the exported CSV
        new = LabelStore(labels_path(path))
        for d in self.detections:
            if d.get("label") or d.get("label_notes"):
                new.set(d, d.get("label", ""), d.get("label_notes", ""), self.labeller.text())
        new.save()
        self.labels = new
        self.label_status.setText(f"{len(new)} labels saved to {new.path.name}")

    # --- navigation ---------------------------------------------------------------

    def _detection_activated(self, idx) -> None:
        self._show_detection(self.det_model.rows[self.det_proxy.mapToSource(idx).row()], play=False)

    def _show_detection(self, d: dict, play: bool) -> None:
        a, b = detection_times(self.session, d)
        self.spec.center_on((a + b) / 2, cursor=a)
        if play:
            self.spec.play_unit_named(d["unit"])
            self.spec.start_playback(a - 1.0, b + 1.0)

    # --- labelling ------------------------------------------------------------------

    def _label_bar(self) -> QHBoxLayout:
        keys = "  ".join(f"<b>{k}</b> {classes.get(n).label if n in classes.REGISTRY else n}"
                         for k, n in LABEL_KEYS.items())
        help_ = QLabel(f"Label: {keys}  <b>⌫</b> clear  ·  <b>N</b>/<b>P</b> next/previous")
        help_.setToolTip("Labels the selected detection and saves at once, next to the loaded detections CSV.\n"
                         "A label equal to the detected kind means the detector was right.")
        self.notes = QLineEdit(placeholderText="notes on the selected detection")
        self.notes.setToolTip("Saved when you press Enter, leave the box, label, or move to another detection")
        self.notes.returnPressed.connect(self._notes_entered)
        self.notes.editingFinished.connect(self.commit_notes)
        self._notes_for: dict | None = None  # the detection the notes box belongs to
        self.labeller = QLineEdit(self.settings.value("labeller", ""), placeholderText="your name")
        self.labeller.setMaximumWidth(110)
        self.labeller.editingFinished.connect(lambda: self.settings.setValue("labeller", self.labeller.text()))
        self.advance = QCheckBox("Advance", checked=True)
        self.advance.setToolTip("Move to the next detection after labelling one")
        self.autoplay = QCheckBox("Play", checked=True)
        self.autoplay.setToolTip("Play each detection (from 1 s before to 1 s after) when moving with N/P")
        self.label_status = QLabel()
        for key, name in LABEL_KEYS.items():
            QShortcut(QKeySequence(key), self, lambda n=name: self.label_current(n))
        for key in (Qt.Key_Backspace, Qt.Key_Delete):  # only while the table has focus
            sc = QShortcut(QKeySequence(key), self.det_table, lambda: self.label_current(""))
            sc.setContext(Qt.WidgetShortcut)
        QShortcut(QKeySequence("N"), self, lambda: self.step_detection(1))
        QShortcut(QKeySequence("P"), self, lambda: self.step_detection(-1))
        bar = QHBoxLayout()
        bar.addWidget(help_, 1)
        bar.addWidget(self.notes, 1)
        for w in (QLabel("By"), self.labeller, self.advance, self.autoplay, self.label_status):
            bar.addWidget(w)
        return bar

    def current_detection(self) -> tuple[int, dict] | None:
        idx = self.det_table.currentIndex()
        if not idx.isValid():
            return None
        r = self.det_proxy.mapToSource(idx).row()
        return r, self.det_model.rows[r]

    def _current_detection_changed(self, *_) -> None:
        self.commit_notes()  # notes typed for the previous detection
        cur = self.current_detection()
        self._notes_for = cur[1] if cur else None
        self.notes.setText(cur[1].get("label_notes", "") if cur else "")

    def commit_notes(self) -> None:
        """Save what is in the notes box to the detection it belongs to, if it changed."""
        d = self._notes_for
        text = self.notes.text().strip()
        if d is None or self.labels is None or text == (d.get("label_notes") or ""):
            return
        r = next((i for i, row in enumerate(self.det_model.rows) if row is d), None)
        if r is not None:  # None: the detections were replaced since
            self._store_label(r, d, d.get("label", ""), text)

    def _require_labels(self) -> bool:
        if self.labels is None:
            QMessageBox.information(self, "Labels need a CSV",
                                    "Labels are saved next to a detections CSV. Load one (File → Load detections "
                                    "CSV…), or export these detections first.")
            return False
        return True

    def label_current(self, label: str) -> None:
        cur = self.current_detection()
        if cur is None or not self._require_labels():
            return
        self.commit_notes()
        r, d = cur
        proxy_row = self.det_table.currentIndex().row()
        self._store_label(r, d, label, d.get("label_notes", "") if label else "")
        if label and self.advance.isChecked():
            if self.det_table.currentIndex().isValid():
                self.step_detection(1)
            else:  # the "Unlabelled" filter hid it: the next detection has moved up into its row
                self.select_detection_row(proxy_row)

    def _notes_entered(self) -> None:
        cur = self.current_detection()
        if cur is None or not self._require_labels():
            return
        r, d = cur
        self._store_label(r, d, d.get("label", ""), self.notes.text().strip())
        self.det_table.setFocus()

    def _store_label(self, r: int, d: dict, label: str, notes: str) -> None:
        self.labels.set(d, label, notes, self.labeller.text())
        d["label"], d["label_notes"] = label, notes
        self.save_labels()
        self.det_model.row_changed(r)
        self.spec.set_detections(self.detections)
        self._update_det_count()

    def save_labels(self) -> None:
        if self.labels is None:
            return
        try:
            self.labels.save()
            self.label_status.setText(f"{len(self.labels)} labels saved")
        except OSError as e:
            QMessageBox.warning(self, "Could not save labels", f"{self.labels.path}\n{e}")

    def step_detection(self, step: int) -> None:
        cur = self.det_table.currentIndex()
        self.select_detection_row((cur.row() + step) if cur.isValid() else 0)

    def select_detection_row(self, row: int) -> None:
        n = self.det_proxy.rowCount()
        if not n:
            return
        idx = self.det_proxy.index(min(max(row, 0), n - 1), 0)
        self.det_table.setCurrentIndex(idx)
        self.det_table.scrollTo(idx)
        self._show_detection(self.det_model.rows[self.det_proxy.mapToSource(idx).row()],
                             play=self.autoplay.isChecked())

    def _file_activated(self, row: int, _col: int) -> None:
        r = self.files.item(row, 0).data(Qt.UserRole)
        c = self.session.clock(r)
        if c:
            self.spec.set_window(c.t0, c.t0 + self.spec.length.value())
            self.spec.set_cursor(c.t0)

    def _file_selection(self) -> None:
        recs = self.selected_recordings()
        n = sum(r.has_audio for r in recs)
        self.run_b.setText(f"Run detection on {n} selected file{'s' if n != 1 else ''}")

    def _select_shortcut(self, i: int) -> None:
        key = self.sel_unit.itemData(i)
        if key is None:
            return
        t0, t1 = self.spec.view_range()
        self.files.clearSelection()
        mode = self.files.selectionMode()
        self.files.setSelectionMode(QAbstractItemView.MultiSelection)
        for row in range(self.files.rowCount()):
            r = self.files.item(row, 0).data(Qt.UserRole)
            c = self.session.clock(r)
            if key == "window":
                hit = c is not None and c.t0 < t1 and c.t_end > t0
            else:
                hit = r.unit == key
            if hit:
                self.files.selectRow(row)
        self.files.setSelectionMode(mode)
        self.sel_unit.setCurrentIndex(0)

    def _window_changed(self, t0: float, t1: float) -> None:
        self.map.set_highlight(t0, t1)
        if not (t0 <= self.spec.cursor_t <= t1):
            self.spec.set_cursor((t0 + t1) / 2)

    def _clock_changed(self, method: str) -> None:
        self.session.clock_method = method
        self._fill_files()
        self.spec.reload()
        self._start_clock_worker()

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key_Left, Qt.Key_Right) and not self.files.hasFocus() and not self.det_table.hasFocus():
            self.spec.keyPressEvent(e)
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e) -> None:
        self.commit_notes()
        self.spec.stop_playback()
        self._stop_clock_worker()
        if self.worker:
            self.worker.stop()
            self.worker.wait(5000)
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv if argv is None else argv
    ap = argparse.ArgumentParser(prog="tdoa-gui", description=__doc__)
    ap.add_argument("folder", nargs="?", help="recordings to open (and any .gpx at its top level)")
    ap.add_argument("--gpx", action="append", default=[], metavar="PATH[=LABEL]",
                    help="another GPS track to draw on the map, e.g. the base station's (repeatable)")
    a, qt_args = ap.parse_known_args(argv[1:])
    pg.setConfigOptions(imageAxisOrder="row-major", antialias=True)
    app = QApplication(argv[:1] + qt_args)
    w = MainWindow()
    w.resize(1800, 1000)
    w.show()
    if a.folder and os.path.isdir(a.folder):
        w.load(scan(a.folder, include_gps_only=True))
        if not a.gpx:
            w.load_gpx_in(a.folder)
    for g in a.gpx:
        path, _, label = g.partition("=")
        w.load_gpx(path, label or None)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
