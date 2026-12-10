"""Hand alignments of multi-drifter events: ground truth for choosing and tuning the TDOA algorithms.

A reviewer lines up each event's sound on every drifter in the alignment GUI (tdoa.gui.align) and gives a
verdict: "aligned" (the times are right), "unsure", or "different" (not the same sound on every drifter:
a matching error). What is stored is each unit's arrival time, in that unit's own clock, so a hand TDOA is
simply t_i - t_j and doesn't depend on which drifter was the reference.

Alignments live next to the events table: events.csv -> events.alignments.csv. Events are recognised by
their detections (unit, file, onset sample), not their number, so alignments survive re-running
tdoa-events with other settings, and the report can score any run's event_tdoas.csv against them:

    uv run tdoa-align report events/            # scores events/event_tdoas.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from .associate import Event, event_key, read_events  # noqa: F401 (read_events re-exported)

VERDICTS = ("aligned", "unsure", "different")
FIELDS = ["event", "kind", "unit", "file", "onset", "t_arrival_s", "verdict", "notes", "aligner", "aligned_at"]
SLIP_MS = (2.0, 15.0)  # errors in this range are counted as cycle slips (one or two fringes of a tonal call)


def alignments_path(events_csv: str | os.PathLike) -> Path:
    p = Path(events_csv)
    return p.with_name(p.stem + ".alignments.csv")


@dataclass
class Alignment:
    event: int                           # the event's number when it was aligned (informational)
    kind: str
    verdict: str
    arrivals: dict[str, float]           # unit -> arrival time (s, unit clock); empty for "different"
    members: dict[str, tuple[str, str]]  # unit -> (file, onset): identifies the event
    notes: str = ""
    aligner: str = ""
    aligned_at: str = ""

    @property
    def key(self) -> frozenset:
        return frozenset((u, f, o) for u, (f, o) in self.members.items())

    def tdoa(self, a: str, b: str) -> float:
        return self.arrivals[a] - self.arrivals[b]


@dataclass
class AlignmentStore:
    path: Path
    items: dict[frozenset, Alignment] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | os.PathLike) -> "AlignmentStore":
        store = cls(Path(path))
        if not store.path.exists():
            return store
        groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
        with open(store.path, newline="") as f:
            for r in csv.DictReader(f):
                groups[(r["event"], r["aligned_at"])].append(r)
        for rows in groups.values():
            r0 = rows[0]
            arr = {r["unit"]: float(r["t_arrival_s"]) for r in rows if r["t_arrival_s"] not in ("", "nan")}
            a = Alignment(int(r0["event"]), r0["kind"], r0["verdict"], arr,
                          {r["unit"]: (r["file"], r["onset"]) for r in rows}, r0.get("notes", ""),
                          r0.get("aligner", ""), r0["aligned_at"])
            store.items[a.key] = a
        return store

    def __len__(self) -> int:
        return len(self.items)

    def get(self, ev: Event) -> Alignment | None:
        return self.items.get(event_key(ev))

    def set(self, ev: Event, verdict: str, arrivals: dict[str, float], notes: str = "",
            aligner: str = "") -> Alignment:
        if verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}, not {verdict!r}")
        if verdict != "different" and set(arrivals) != set(ev.members):
            raise ValueError("an arrival time is needed for every unit in the event")
        a = Alignment(ev.id, ev.kind, verdict, dict(arrivals) if verdict != "different" else {},
                      {u: (str(d.get("file", "")), str(d.get("onset", ""))) for u, d in ev.members.items()},
                      notes, aligner, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.items[a.key] = a
        return a

    def remove(self, ev: Event) -> None:
        self.items.pop(event_key(ev), None)

    def save(self) -> None:
        rows = []
        for a in sorted(self.items.values(), key=lambda a: (a.aligned_at, a.event)):
            for u, (f, o) in sorted(a.members.items()):
                t = a.arrivals.get(u, math.nan)
                rows.append({"event": a.event, "kind": a.kind, "unit": u, "file": f, "onset": o,
                             "t_arrival_s": f"{t:.7f}" if math.isfinite(t) else "", "verdict": a.verdict,
                             "notes": a.notes, "aligner": a.aligner, "aligned_at": a.aligned_at})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        with os.fdopen(fd, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, self.path)


# --- scoring the algorithms against hand alignments ----------------------------------------------------

def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


def compare(store: AlignmentStore, events: list[Event], tdoa_rows: list[dict],
            columns: tuple[str, ...] = ("tdoa_s", "independent_tdoa_s")) -> list[dict]:
    """One row per aligned pair: the hand TDOA and each column's error (ms)."""
    by_id = {e.id: e for e in events}
    out = []
    for r in tdoa_rows:
        ev = by_id.get(int(r["event"]))
        a = store.get(ev) if ev else None
        if a is None or a.verdict != "aligned":
            continue
        hand = a.tdoa(r["unit_a"], r["unit_b"])
        row = {"event": ev.id, "kind": ev.kind, "n_units": ev.n_units, "pair": f"{r['unit_a']}-{r['unit_b']}",
               "hand_tdoa_s": hand, "peak": _f(r.get("peak"))}
        for c in columns:
            row[f"{c}_err_ms"] = 1e3 * (_f(r.get(c)) - hand)
        out.append(row)
    return out


def report(store: AlignmentStore, events: list[Event], tdoa_rows: list[dict], tol_ms: float = 0.5,
           out=None) -> None:
    """Print how often each TDOA column agrees with the hand alignments, per class."""
    out = out or sys.stdout
    found = [(e, store.get(e)) for e in events]
    found = [(e, a) for e, a in found if a is not None]
    p = lambda *a: print(*a, file=out)
    p(f"{len(store)} alignments, {len(found)} of them match events in this run")
    if not found:
        return
    for kind in sorted({e.kind for e, _ in found}):
        ks = [(e, a) for e, a in found if e.kind == kind]
        v = {x: sum(a.verdict == x for _, a in ks) for x in VERDICTS}
        p(f"\n== {kind}: {len(ks)} events: " + ", ".join(f"{n} {x}" for x, n in v.items()))
        by_n = defaultdict(lambda: [0, 0])
        for e, a in ks:
            by_n[e.n_units][0] += 1
            by_n[e.n_units][1] += a.verdict == "different"
        p("   not the same sound on every unit (matching errors), by units: "
          + ", ".join(f"{n}: {d}/{t}" for n, (t, d) in sorted(by_n.items())))
        rows = [r for r in compare(store, events, tdoa_rows) if r["kind"] == kind]
        if not rows:
            p("   no TDOAs for the aligned events in this run")
            continue
        p(f"   {len(rows)} pairs of aligned events; error against the hand TDOA:")
        for col in ("tdoa_s", "independent_tdoa_s"):
            err = np.abs([r[f"{col}_err_ms"] for r in rows])
            err = err[np.isfinite(err)]
            if not err.size:
                continue
            ok = err <= tol_ms
            slip = (err >= SLIP_MS[0]) & (err <= SLIP_MS[1])
            name = "chosen (tdoa_s)" if col == "tdoa_s" else "highest peak"
            p(f"     {name:18} within {tol_ms:g} ms {100 * ok.mean():5.1f}%  cycle slips "
              f"{100 * slip.mean():5.1f}%  other {100 * (~ok & ~slip).mean():5.1f}%  "
              f"median of good {np.median(err[ok]) if ok.any() else math.nan:.3f} ms")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] != "report":
        from ..gui.align import main as gui_main  # Qt only when the GUI is wanted
        raise SystemExit(gui_main(argv))
    ap = argparse.ArgumentParser(prog="tdoa-align report",
                                 description="Score a tdoa-events run against hand alignments.")
    ap.add_argument("events_dir", help="tdoa-events output folder (events.csv, event_tdoas.csv)")
    ap.add_argument("--alignments", help="alignments file (default: events.alignments.csv in events_dir)")
    ap.add_argument("--tolerance-ms", type=float, default=0.5)
    a = ap.parse_args(argv[1:])
    d = Path(a.events_dir)
    with open(d / "events.csv", newline="") as f:
        events = read_events(list(csv.DictReader(f)))
    tdoa_rows = []
    if (d / "event_tdoas.csv").exists():
        with open(d / "event_tdoas.csv", newline="") as f:
            tdoa_rows = list(csv.DictReader(f))
    store = AlignmentStore.load(a.alignments or alignments_path(d / "events.csv"))
    report(store, events, tdoa_rows, a.tolerance_ms)
