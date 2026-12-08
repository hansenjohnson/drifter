"""Drifter viewer: pick recordings, run detection, and review aligned spectrograms against buoy positions."""

from __future__ import annotations

import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone

import pyqtgraph as pg
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QMainWindow, QMessageBox, QProgressBar, QPushButton, QSplitter,
                               QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ..analysis.detect import TransientParams, UpcallParams
from ..analysis.io import Recording, from_paths, scan
from ..analysis.pipeline import COLUMNS, Config, process_safe, read_csv, write_csv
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
    HEADERS = ["Unit", "Kind", "Onset (UTC)", "f low", "f high", "Score", "SNR dB", "File"]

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
        if role == Qt.DisplayRole:
            return [d["unit"], d["kind"], utc(d["t_onset"], "%Y-%m-%d %H:%M:%S.%f")[:-3],
                    f'{d["f_low"]:.0f}', f'{d["f_high"]:.0f}', f'{d["score"]:.1f}', f'{d["snr_db"]:.1f}',
                    d["file"]][c]
        if role == Qt.UserRole:  # sort key
            return [d["unit"], d["kind"], d["t_onset"], d["f_low"], d["f_high"], d["score"], d["snr_db"], d["file"]][c]


class DetectionFilter(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.kind = "upcall"
        self.min_score = 0.0
        self.setSortRole(Qt.UserRole)

    def filterAcceptsRow(self, r, parent):
        d = self.sourceModel().rows[r]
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
        self.kind_up = QCheckBox("Upcalls", checked=True)
        self.kind_tr = QCheckBox("Transients", checked=True)
        self.up_thr = QDoubleSpinBox(decimals=1, minimum=0, maximum=50, value=UpcallParams.threshold)
        self.tr_thr = QDoubleSpinBox(decimals=1, minimum=0, maximum=80, value=TransientParams.threshold_db, suffix=" dB")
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
        kinds.addWidget(self.kind_up)
        kinds.addWidget(self.kind_tr)
        form.addRow("Detectors", kinds)
        form.addRow("Upcall threshold", self.up_thr)
        form.addRow("Transient threshold", self.tr_thr)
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
        self.kind_filter = QComboBox()
        for label, k in (("Upcalls", "upcall"), ("Transients", "transient"), ("All", "all")):
            self.kind_filter.addItem(label, k)
        self.kind_filter.currentIndexChanged.connect(self._filter_changed)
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
        dh.addWidget(self.det_count)
        dw.addLayout(dh)
        dw.addWidget(self.det_table)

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
                              ("Clear", None, self.clear),
                              (None, None, None),
                              ("Load detections CSV…", None, self.load_csv),
                              ("Export detections CSV…", QKeySequence.Save, self.export_csv),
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

    def add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add recordings", "", "Drifter files (*.wav *.gps *.log *.tim)")
        if paths:
            self.load(from_paths(paths), replace=False)

    def clear(self) -> None:
        self._stop_clock_worker()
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
        counts: dict[str, int] = {}
        for d in self.detections:
            if d["kind"] == "upcall":
                counts[d["file"]] = counts.get(d["file"], 0) + 1
        done = {d["file"] for d in self.detections}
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
                    f"{counts.get(r.stem, 0)} upcalls" if r.stem in done else ""]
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
        kinds = tuple(k for k, cb in (("upcall", self.kind_up), ("transient", self.kind_tr)) if cb.isChecked())
        if not kinds:
            return
        cfg = Config(kinds=kinds, upcall=UpcallParams(threshold=self.up_thr.value()),
                     transient=TransientParams(threshold_db=self.tr_thr.value()),
                     clock_method=self.clock.currentText())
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
        self.det_proxy.invalidateFilter()
        self.det_count.setText(f"{self.det_proxy.rowCount()} shown / {len(self.detections)} total")

    def load_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load detections", "", "CSV (*.csv)")
        if not path:
            return
        try:
            rows = [normalize(r) for r in read_csv(path)]
        except (KeyError, ValueError) as e:
            QMessageBox.warning(self, "Could not read detections", f"{path}\n{e!r}")
            return
        self.detections = sorted(rows, key=lambda d: d["t_onset"])
        self._set_detections(self.detections)
        self._fill_files()

    def export_csv(self) -> None:
        if not self.detections:
            QMessageBox.information(self, "No detections", "Run detection or load a CSV first.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export detections", "detections.csv", "CSV (*.csv)")
        if path:
            write_csv([{k: d[k] for k in COLUMNS} for d in self.detections], path)

    # --- navigation ---------------------------------------------------------------

    def _detection_activated(self, idx) -> None:
        d = self.det_model.rows[self.det_proxy.mapToSource(idx).row()]
        a, b = detection_times(self.session, d)
        self.spec.center_on((a + b) / 2, cursor=a)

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
        self.spec.stop_playback()
        self._stop_clock_worker()
        if self.worker:
            self.worker.stop()
            self.worker.wait(5000)
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv if argv is None else argv
    pg.setConfigOptions(imageAxisOrder="row-major", antialias=True)
    app = QApplication(argv)
    w = MainWindow()
    w.resize(1800, 1000)
    w.show()
    if len(argv) > 1 and os.path.isdir(argv[1]):
        w.load(scan(argv[1], include_gps_only=True))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
