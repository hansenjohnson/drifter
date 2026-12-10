"""Reviewers' labels for detections, kept in a file next to the detections CSV, and a report on them.

A label says what a detection really is: one of tdoa.analysis.classes.LABELS (a sound class, "noise" or
"unsure"). label == kind means the detector was right; another class means it found a real sound but called
it the wrong thing (training data for that class's detector).

Labels live in <detections>.labels.csv (e.g. label_queue_ccb2026.labels.csv beside label_queue_ccb2026.csv),
not in the detections CSV, so re-running the detector never loses them. A label is matched to its detection by
(unit, file, kind, onset sample), or, if a re-run moved the onset slightly, to the nearest onset of the same
unit, file and kind within MATCH_TOLERANCE_S.

    uv run tdoa-labels report ../data/drone2/label_queue_ccb2026.csv

The report also uses a `label` column in the detections CSV itself (from labelling in a spreadsheet) for any
detection without a label in the labels file.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
import os
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import classes

FIELDS = ["unit", "file", "kind", "onset", "label", "label_notes", "labeller", "labelled_at"]
MATCH_TOLERANCE_S = 0.05


def labels_path(detections_csv: str | os.PathLike) -> Path:
    p = Path(detections_csv)
    return p.with_name(p.stem + ".labels.csv")


@dataclass
class Label:
    unit: str
    file: str
    kind: str
    onset: int
    label: str
    label_notes: str = ""
    labeller: str = ""
    labelled_at: str = ""


def _key(d: dict) -> tuple[str, str, str]:
    return str(d["unit"]), str(d["file"]), str(d["kind"])


class LabelStore:
    """Labels for one detections CSV. Changes are written to disk by save() (atomically)."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.labels: dict[tuple[str, str, str], dict[int, Label]] = collections.defaultdict(dict)
        if self.path.exists():
            with open(self.path, newline="") as f:
                for r in csv.DictReader(f):
                    lab = Label(**{k: r.get(k, "") for k in FIELDS if k != "onset"}, onset=int(r["onset"]))
                    if lab.label and lab.label not in classes.LABELS:
                        raise ValueError(f"{self.path}: unknown label {lab.label!r}")
                    self.labels[_key(asdict(lab))][lab.onset] = lab

    def __len__(self) -> int:
        return sum(len(v) for v in self.labels.values())

    def find(self, d: dict) -> Label | None:
        """The label for detection d: exact onset, else the nearest within MATCH_TOLERANCE_S."""
        group = self.labels.get(_key(d))
        if not group:
            return None
        onset = int(d["onset"])
        if onset in group:
            return group[onset]
        tol = MATCH_TOLERANCE_S * float(d.get("fs") or 44100)
        keys = sorted(group)
        i = bisect.bisect_left(keys, onset)
        near = [k for k in keys[max(0, i - 1):i + 1] if abs(k - onset) <= tol]
        return group[min(near, key=lambda k: abs(k - onset))] if near else None

    def set(self, d: dict, label: str, notes: str = "", labeller: str = "") -> Label | None:
        """Label detection d (replacing any label it had). An empty label and notes removes the label."""
        if label and label not in classes.LABELS:
            raise ValueError(f"unknown label {label!r}; choose from {', '.join(classes.LABELS)}")
        old = self.find(d)
        group = self.labels[_key(d)]
        if old is not None:
            del group[old.onset]
        if not label and not notes:
            return None
        lab = Label(str(d["unit"]), str(d["file"]), str(d["kind"]), int(d["onset"]), label, notes, labeller,
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        group[lab.onset] = lab
        return lab

    def apply(self, rows: list[dict]) -> None:
        """Set each row's label and label_notes from the store (rows without a stored label keep theirs)."""
        for d in rows:
            lab = self.find(d)
            if lab is not None:
                d["label"], d["label_notes"] = lab.label, lab.label_notes

    def save(self) -> None:
        rows = sorted((asdict(l) for g in self.labels.values() for l in g.values()),
                      key=lambda r: (r["unit"], r["file"], r["kind"], r["onset"]))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        with os.fdopen(fd, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        umask = os.umask(0); os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)  # mkstemp makes 0600; use normal file permissions
        os.replace(tmp, self.path)


# --- report ------------------------------------------------------------------------------------------

def labelled(detections: list[dict], store: LabelStore | None) -> list[dict]:
    """Detections with a usable label (stored label first, then the CSV's own label column)."""
    out = []
    for d in detections:
        lab = store.find(d) if store else None
        label = lab.label if lab else (d.get("label") or "").strip()
        if label:
            out.append(dict(d, label=label))
    return out


def _precision_line(rows: list[dict]) -> str:
    sure = [r for r in rows if r["label"] != classes.UNSURE]
    if not sure:
        return f"n={len(rows):4}  (all unsure)"
    ok = sum(r["label"] == r["kind"] for r in sure)
    real = sum(r["label"] != classes.NOISE for r in sure)
    return (f"n={len(rows):4}  correct {100 * ok / len(sure):5.1f}%  real sound {100 * real / len(sure):5.1f}%  "
            f"unsure {len(rows) - len(sure)}")


def report(detections: list[dict], store: LabelStore | None, out=None) -> None:
    out = out or sys.stdout
    rows = labelled(detections, store)
    p = lambda *a: print(*a, file=out)
    p(f"{len(rows)} labelled of {len(detections)} detections")
    if not rows:
        return
    p("\n'correct' = labelled as the detected kind; 'real sound' = anything but noise (unsure excluded)")
    for kind in sorted({r["kind"] for r in rows}):
        g = [r for r in rows if r["kind"] == kind]
        p(f"\n== {kind}: {_precision_line(g)}")
        counts = collections.Counter(r["label"] for r in g)
        p("   labelled as: " + ", ".join(f"{k} {v}" for k, v in counts.most_common()))
        sc = np.array([float(r["score"]) for r in g])
        if len(g) >= 6:
            edges = np.unique(np.percentile(sc, [0, 33.3, 66.7, 100]))
            p("   by score:")
            for lo, hi in zip(edges[:-1], edges[1:]):
                sel = [r for r, s in zip(g, sc) if lo <= s <= hi and (s < hi or hi == edges[-1])]
                if sel:
                    p(f"     {lo:6.1f}-{hi:6.1f}  {_precision_line(sel)}")
        for col, title in (("units_coincident", "by number of drifters that detected it"),
                           ("queue_reason", "by why it was queued")):
            vals = sorted({r.get(col) for r in g if r.get(col) not in (None, "")})
            if vals:
                p(f"   {title}:")
                for v in vals:
                    p(f"     {str(v):22}  {_precision_line([r for r in g if r.get(col) == v])}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-labels", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="precision and confusion per sound class")
    r.add_argument("detections", help="detections CSV (tdoa-detect output or a label queue)")
    r.add_argument("--labels", help="labels file (default: <detections>.labels.csv)")
    a = ap.parse_args(argv)
    from .pipeline import read_csv
    dets = read_csv(a.detections)
    lp = Path(a.labels) if a.labels else labels_path(a.detections)
    store = LabelStore(lp) if lp.exists() else None
    report(dets, store)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
