import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtMultimedia")
pytest.importorskip("pyqtgraph")

from PySide6.QtWidgets import QApplication  # noqa: E402

from tdoa.analysis.labels import LabelStore, labels_path  # noqa: E402
from tdoa.analysis.pipeline import COLUMNS, read_csv, write_csv  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def row(onset, kind="upcall", score=5.0):
    r = {k: "0" for k in COLUMNS}
    r.update(unit="1", file="001-UNIT1-2026-04-20_171949", kind=kind, onset=str(onset), fs="44100",
             t_onset=str(1776705589 + onset / 44100), t_start="1776705589", t_end="1776705590",
             score=str(score), queue_reason="random", label="")
    return r


def test_label_from_the_review_gui(app, tmp_path):
    from tdoa.gui.app import MainWindow
    q = tmp_path / "queue.csv"
    write_csv([row(1000), row(50000), row(70000), row(90000, kind="transient")], q)
    w = MainWindow()
    w.autoplay.setChecked(False)  # no audio device or recordings in the test
    w.load_detections(str(q))
    assert w.det_proxy.rowCount() == 3  # kind filter: upcalls
    w.det_table.sortByColumn(3, w.det_table.horizontalHeader().sortIndicatorOrder())  # by onset
    w.label_filter.setCurrentIndex(w.label_filter.findData("unlabelled"))
    w.select_detection_row(1)           # start in the middle: the 50000 one
    w.label_current("upcall")           # labels it, saves; it vanishes from "Unlabelled" and the next moves up
    assert w.current_detection()[1]["onset"] == 70000
    w.label_current("noise")
    store = LabelStore(labels_path(q))
    assert {(l.onset, l.label) for g in store.labels.values() for l in g.values()} == {(50000, "upcall"), (70000, "noise")}
    assert w.det_proxy.rowCount() == 1  # only the 1000 one is still unlabelled
    # labels come back when the CSV is loaded again, and export keeps them and the queue columns
    w2 = MainWindow()
    w2.load_detections(str(q))
    assert sorted(d.get("label") for d in w2.detections) == ["", "", "noise", "upcall"]
    out = tmp_path / "exported.csv"
    w2.export_detections(str(out))
    rows = read_csv(out)
    assert {"label", "queue_reason"} <= set(rows[0])
    assert len(LabelStore(labels_path(out))) == 2
    w.close()
    w2.close()


def test_detector_controls_come_from_the_registry(app):
    from tdoa.analysis import classes
    from tdoa.gui.app import MainWindow
    w = MainWindow()
    assert list(w.kind_boxes) == classes.detectors()
    assert [w.kind_filter.itemData(i) for i in range(w.kind_filter.count())] == [*classes.REGISTRY, "all"]
    assert set(w.spec.kind_actions) == set(classes.REGISTRY)
    w.close()


def test_notes_save_without_enter(app, tmp_path):
    """Notes typed in the box are kept when moving on by labelling, N/P, clicking another row or closing."""
    from tdoa.gui.app import MainWindow
    q = tmp_path / "queue.csv"
    write_csv([row(1000), row(50000), row(70000)], q)
    w = MainWindow()
    w.autoplay.setChecked(False)
    w.load_detections(str(q))
    w.det_table.sortByColumn(3, w.det_table.horizontalHeader().sortIndicatorOrder())

    def notes():
        return {l.onset: (l.label, l.label_notes) for g in LabelStore(labels_path(q)).labels.values() for l in g.values()}

    w.select_detection_row(0)
    w.notes.setText("faint, overlaps a knock")
    w.label_current("upcall")            # label key after typing: notes go with the label
    assert notes() == {1000: ("upcall", "faint, overlaps a knock")}
    assert w.current_detection()[1]["onset"] == 50000 and w.notes.text() == ""
    w.notes.setText("maybe humpback")
    w.step_detection(1)                  # N without Enter
    assert notes()[50000] == ("", "maybe humpback")
    w.notes.setText("check unit 3")
    w.select_detection_row(0)            # clicking another row
    assert notes()[70000] == ("", "check unit 3")
    assert w.notes.text() == "faint, overlaps a knock"  # the selected detection's own notes come back
    w.notes.setText("faint, overlaps a knock; unit 2 clearer")
    w.close()                            # closing the window
    assert notes()[1000] == ("upcall", "faint, overlaps a knock; unit 2 clearer")
