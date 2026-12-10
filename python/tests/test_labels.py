import io

import pytest

from tdoa.analysis import labels
from tdoa.analysis.labels import LabelStore, labels_path


def det(onset, kind="upcall", unit="1", file="001-UNIT1-2026-04-20_171949", score=5.0, **kw):
    return {"unit": unit, "file": file, "kind": kind, "onset": onset, "fs": "44100.0", "score": score, **kw}


def test_labels_path_sits_next_to_the_csv(tmp_path):
    assert labels_path(tmp_path / "label_queue_ccb2026.csv") == tmp_path / "label_queue_ccb2026.labels.csv"


def test_set_save_reload_and_clear(tmp_path):
    p = tmp_path / "q.labels.csv"
    s = LabelStore(p)
    a, b = det(1000), det(90000, kind="transient")
    s.set(a, "upcall", "clear call", "devin")
    s.set(b, "gunshot")
    s.save()
    t = LabelStore(p)
    assert len(t) == 2
    assert t.find(a).label == "upcall" and t.find(a).label_notes == "clear call" and t.find(a).labeller == "devin"
    assert t.find(b).label == "gunshot"
    t.set(a, "noise")  # relabel replaces
    t.set(b, "")       # clearing removes
    t.save()
    u = LabelStore(p)
    assert len(u) == 1 and u.find(a).label == "noise" and u.find(b) is None


def test_labels_survive_a_rerun_that_moves_onsets(tmp_path):
    s = LabelStore(tmp_path / "q.labels.csv")
    s.set(det(100000), "upcall")
    s.set(det(200000), "noise")
    # a re-run shifts onsets by up to 50 ms (2205 samples); further than that is a different detection
    rows = [det(100000 + 2000), det(200000 - 2205), det(300000), det(100000, kind="transient"), det(100000, unit="2")]
    s.apply(rows)
    assert [r.get("label") for r in rows] == ["upcall", "noise", None, None, None]


def test_unknown_labels_are_rejected(tmp_path):
    s = LabelStore(tmp_path / "q.labels.csv")
    with pytest.raises(ValueError):
        s.set(det(1), "mermaid")
    (tmp_path / "bad.labels.csv").write_text("unit,file,kind,onset,label\n1,f,upcall,5,mermaid\n")
    with pytest.raises(ValueError, match="mermaid"):
        LabelStore(tmp_path / "bad.labels.csv")


def test_report(tmp_path):
    rows = [det(i * 100000, score=s, units_coincident=u, label=csv_label)
            for i, (s, u, csv_label) in enumerate([(3, "1", ""), (4, "1", ""), (5, "3", ""), (6, "3", ""),
                                                   (7, "3", ""), (8, "3", ""), (9, "1", "noise")])]
    rows.append(det(10 ** 7, kind="transient", score=20))
    s = LabelStore(tmp_path / "q.labels.csv")
    for r, lab in zip(rows, ["noise", "noise", "upcall", "upcall", "upcall", "unsure", None, "gunshot"]):
        if lab:
            s.set(r, lab)
    out = io.StringIO()
    labels.report(rows, s, out=out)
    text = out.getvalue()
    assert "8 labelled of 8 detections" in text  # 7 in the store, 1 from the CSV's own label column
    # upcall: 6 sure labels, 3 correct; one unsure
    assert "== upcall: n=   7  correct  50.0%  real sound  50.0%  unsure 1" in text  # 3 of 6 sure labels
    assert "labelled as: noise 3, upcall 3, unsure 1" in text
    assert "1                       n=   3  correct   0.0%" in text   # heard on one drifter: all noise
    assert "3                       n=   4  correct 100.0%" in text   # heard on three: all real
    assert "== transient: n=   1  correct   0.0%  real sound 100.0%" in text


def test_report_cli(tmp_path, capsys):
    from tdoa.analysis.pipeline import COLUMNS, write_csv
    p = tmp_path / "q.csv"
    write_csv([dict({k: "0" for k in COLUMNS}, unit="1", file="f", kind="upcall", onset="5", score="4")], p)
    s = LabelStore(labels_path(p))
    s.set({"unit": "1", "file": "f", "kind": "upcall", "onset": 5}, "upcall")
    s.save()
    assert labels.main(["report", str(p)]) == 0
    assert "1 labelled of 1 detections" in capsys.readouterr().out
