import io

import pytest

from tdoa.analysis import alignments
from tdoa.analysis.associate import Event

T0 = 1776705600.0


def ev(id_, units=("1", "2", "3"), kind="upcall", shift=0):
    return Event(id_, kind, {u: {"unit": u, "file": f"00{k}-UNIT{u}", "onset": str(1000 * id_ + k + shift),
                                 "t_onset": T0 + id_ + 0.1 * k} for k, u in enumerate(units)})


def test_store_round_trip_and_identity_by_detections(tmp_path):
    p = alignments.alignments_path(tmp_path / "events.csv")
    assert p.name == "events.alignments.csv"
    s = alignments.AlignmentStore.load(p)
    e = ev(0)
    s.set(e, "aligned", {"1": T0, "2": T0 + 0.1, "3": T0 - 0.05}, "clear call", "dm")
    s.set(ev(1), "different", {})
    s.save()
    s2 = alignments.AlignmentStore.load(p)
    assert len(s2) == 2
    renumbered = Event(7, "upcall", e.members)  # a re-run numbered the same detections differently
    a = s2.get(renumbered)
    assert a.verdict == "aligned" and a.notes == "clear call" and abs(a.tdoa("1", "2") + 0.1) < 1e-6  # absolute POSIX times: ~0.2 us resolution
    assert s2.get(ev(1)).arrivals == {}
    assert s2.get(ev(0, shift=5)) is None  # other detections: another event
    s2.remove(renumbered)
    assert s2.get(e) is None


def test_set_checks_verdict_and_units(tmp_path):
    s = alignments.AlignmentStore.load(tmp_path / "x.alignments.csv")
    with pytest.raises(ValueError):
        s.set(ev(0), "maybe", {})
    with pytest.raises(ValueError):
        s.set(ev(0), "aligned", {"1": T0})


def test_report_counts_slips():
    s = alignments.AlignmentStore(None)
    events = [ev(0), ev(1), ev(2)]
    s.set(events[0], "aligned", {"1": 0.0, "2": 0.010, "3": 0.020})
    s.set(events[1], "aligned", {"1": 0.0, "2": 0.010, "3": 0.020})
    s.set(events[2], "different", {})
    rows = []
    for e, slip in ((0, 0.0), (1, 0.0067)):
        for a, b, hand in (("1", "2", -0.010), ("1", "3", -0.020), ("2", "3", -0.010)):
            rows.append({"event": e, "unit_a": a, "unit_b": b, "tdoa_s": hand + (slip if b == "3" else 0),
                         "independent_tdoa_s": hand + slip, "peak": 0.5})
    cmp = alignments.compare(s, events, rows)
    assert len(cmp) == 6 and sum(abs(r["tdoa_s_err_ms"]) < 0.5 for r in cmp) == 4
    out = io.StringIO()
    alignments.report(s, events, rows, out=out)
    text = out.getvalue()
    assert "3 events: 2 aligned, 0 unsure, 1 different" in text
    lines = {ln.split(" within")[0].strip(): ln for ln in text.splitlines() if " within" in ln}
    assert "within 0.5 ms  66.7%  cycle slips  33.3%" in lines["chosen (tdoa_s)"]
    assert "within 0.5 ms  50.0%  cycle slips  50.0%" in lines["highest peak"]
