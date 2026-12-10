import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtMultimedia")
pytest.importorskip("pyqtgraph")

from PySide6.QtCore import QRectF  # noqa: E402
from PySide6.QtWidgets import QApplication, QGraphicsRectItem  # noqa: E402

from tdoa.analysis import io, sim  # noqa: E402
from tdoa.analysis.session import Session  # noqa: E402

T0 = 1776705600.0


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_box_on_one_row_finds_the_sound_on_the_others(app, tmp_path):
    from tdoa.gui.specview import SpecView
    rx = sim.receivers_at(sim.triangle(400), names=["1", "2", "3"])
    sc = sim.simulate(rx, [sim.Source((50, 80, 10), T0 + 6.0, sim.CallShape("upcall"), snr_db=10)], 12.0, 44100,
                      t0=T0, noise=sim.WhiteNoise(0.01), seed=2)
    sc.save_drifter(tmp_path / "rec")
    s = Session(io.scan(tmp_path / "rec"))
    s.offsets["3"] = 0.5  # a display offset: boxes follow it, the search ignores it
    v = SpecView()
    v.set_session(s)
    v.set_window(T0 + 4, T0 + 10)
    v.reload()
    a = sc.arrival("1").toa_unit
    v._box_drawn("1", QRectF(a - 0.05, 50, 1.1, 250))  # what a drag on unit 1's row reports
    res = v.search_result
    truth = sc.tdoa(0, apparent=True)
    assert res is not None and res.status == "ok"
    for u in ("2", "3"):
        assert res.matches[u].delay_s == pytest.approx(truth[int(u) - 1, 0], abs=3e-4)
    # selection + a box per match, each drawn where the sound is on screen
    l3, r3 = v.search_boxes["3"]
    assert l3 == pytest.approx(a - 0.05 + res.matches["3"].delay_s + 0.5)
    rects = [it for _, it in v.search_items if isinstance(it, QGraphicsRectItem)]
    assert len(rects) == 3
    assert "U2" in v.search_info.text() and "U3" in v.search_info.text()
    # survives a reload, follows the method, then clears
    v.reload()
    assert len([it for _, it in v.search_items if isinstance(it, QGraphicsRectItem)]) == 3
    v.find_method.setCurrentIndex(v.find_method.findData("band"))
    assert v.search_result is not res and v.search_result.method == "band"
    v.clear_search()
    assert v.search_items == [] and v.search_result is None
    # a click is not a box
    v._box_drawn("1", QRectF(a, 100, 0.001, 0.5))
    assert v.search_result is None
