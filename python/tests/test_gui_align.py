import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtMultimedia")
pytest.importorskip("pyqtgraph")

from PySide6.QtCore import QPointF  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tdoa.analysis import alignments, cli, events, io, sim  # noqa: E402
from tdoa.analysis.session import Session  # noqa: E402

T0 = 1776705600.0


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def event_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("align")
    rx = sim.receivers_at(sim.grid(2, 2, 400), names=["1", "2", "3", "4"])
    for r, off in zip(rx, (0.0, 0.03, -0.02, 0.01)):
        r.clock_offset_s = off
    srcs = [sim.Source((50, 80, 10), T0 + 4.0, sim.CallShape("upcall"), snr_db=20),
            sim.Source((-60, -30, 10), T0 + 12.0, sim.CallShape("upcall"), snr_db=20)]
    sc = sim.simulate(rx, srcs, 20.0, 44100, t0=T0, noise=sim.WhiteNoise(0.01), seed=4)
    sc.save_drifter(d / "rec", file_s=10.0)
    assert cli.main([str(d / "rec"), "-o", str(d / "det.csv"), "-j", "1", "--kinds", "upcall"]) == 0
    events.main([str(d / "det.csv"), "--recordings", str(d / "rec"), "-o", str(d / "ev"), "--no-chance"])
    return d, sc


def test_align_events_by_hand(app, event_dir, capsys):
    from tdoa.gui.align import AlignWindow
    d, sc = event_dir
    w = AlignWindow(d / "ev", Session(io.scan(d / "rec")))
    assert len(w.shown) >= 2 and w.data is not None
    data = w.data
    first = data.ev.id
    # starts at the joint choice, which matches the simulator's apparent TDOAs here
    src = int(np.argmin([abs(data.ev.t_first - s.t_emit) for s in sc.sources]))
    truth = sc.tdoa(src, apparent=True)
    u = data.units
    hand = w.arrivals[u[0]] - w.arrivals[u[1]]
    assert abs(hand - truth[int(u[0]) - 1, int(u[1]) - 1]) < 2e-4

    before = dict(w.arrivals)
    w.sel = u[1]
    w.nudge(1, "cycle")  # one cycle right: its arrival gets earlier by ~1/150 s
    assert 1 / 300 < before[u[1]] - w.arrivals[u[1]] < 1 / 80
    w.use("joint")
    assert w.arrivals == pytest.approx(before)
    w._drag_start(QPointF(0.0, -2.0 * 2))  # the third trace
    assert w.sel == u[2]
    w._drag(0.001)
    assert abs(before[u[2]] - w.arrivals[u[2]] - 0.001) < 1e-6  # absolute POSIX times: ~0.2 us resolution
    w.set_pair_tdoa(u[2], before[w.ref] - before[u[2]])  # as if its yellow line were dragged back
    assert w.arrivals == pytest.approx(before)

    w.notes.setText("clean")
    w.set_verdict("aligned")  # saves and moves on
    assert w.data.ev.id != first
    w.set_verdict("different")
    store = alignments.AlignmentStore.load(d / "ev" / "events.alignments.csv")
    assert len(store) == 2
    a = next(a for a in store.items.values() if a.event == first)
    assert a.verdict == "aligned" and a.notes == "clean" and a.arrivals == pytest.approx(before)
    w.close()

    # reopened: reviewed events are hidden by default; showing them brings back the saved times
    w2 = AlignWindow(d / "ev", Session(io.scan(d / "rec")))
    assert first not in [e.id for e in w2.shown]
    w2.show_f.setCurrentIndex(w2.show_f.findData("all"))
    w2.show_event(next(e for e in w2.events if e.id == first))
    assert w2.arrivals == pytest.approx(before)
    w2.clear_verdict()
    assert len(alignments.AlignmentStore.load(d / "ev" / "events.alignments.csv")) == 1
    w2.close()


def test_report_command(event_dir, capsys):
    d, _ = event_dir
    store = alignments.AlignmentStore.load(d / "ev" / "events.alignments.csv")
    evs = alignments.read_events(events.read_csv(d / "ev" / "events.csv"))
    ev = next(e for e in evs if e.n_units >= 3)
    rows = [r for r in events.read_csv(d / "ev" / "event_tdoas.csv") if int(r["event"]) == ev.id]
    ref = ev.units[0]
    arr = {ref: 0.0}
    for r in rows:
        if r["unit_a"] == ref:
            arr[r["unit_b"]] = -float(r["tdoa_s"])
    store.set(ev, "aligned", arr)
    store.save()
    alignments.main(["report", str(d / "ev")])
    out = capsys.readouterr().out
    assert "within 0.5 ms 100.0%" in out
