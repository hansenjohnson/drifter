"""Run detectors over drifter recordings and attach GPS time and position to each detection."""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from . import classes
from .detect import Detection
from .io import Recording
from .timing import FileClock, file_clock

COLUMNS = [
    "unit", "file", "kind", "utc_onset",
    "t_onset", "t_peak", "t_start", "t_end",
    "onset", "peak", "start", "end", "fs",
    "f_low", "f_high", "score", "snr_db",
    "clock_method", "clock_uncertainty_s", "lat", "lon",
]


@dataclass
class Config:
    kinds: tuple[str, ...] = ("upcall", "transient")   # sound classes to detect (tdoa.analysis.classes)
    params: dict[str, Any] = field(default_factory=dict)  # kind -> detector params; missing = the defaults
    clock_method: str = "best"

    def __post_init__(self):
        for k in self.kinds:
            if not classes.get(k).has_detector:
                raise ValueError(f"sound class {k!r} has no detector yet; detectable: {', '.join(classes.detectors())}")

    def params_for(self, kind: str) -> Any:
        return self.params.get(kind) or classes.get(kind).default_params()


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def annotate(rec: Recording, d: Detection, clock: FileClock, fix_t: np.ndarray,
             fix_lat: np.ndarray, fix_lon: np.ndarray) -> dict:
    """Detection plus GPS times (POSIX seconds) and the buoy position at the peak."""
    t = {k: float(clock.time(getattr(d, k))) for k in ("onset", "peak", "start", "end")}
    lat = lon = float("nan")
    if fix_t.size:
        lat = float(np.interp(t["peak"], fix_t, fix_lat))
        lon = float(np.interp(t["peak"], fix_t, fix_lon))
    return {
        "unit": rec.unit, "file": rec.stem, "kind": d.kind, "utc_onset": iso(t["onset"]),
        **{f"t_{k}": f"{v:.6f}" for k, v in t.items()},
        "onset": d.onset, "peak": d.peak, "start": d.start, "end": d.end, "fs": f"{clock.fs:.4f}",
        "f_low": round(d.f_low, 1), "f_high": round(d.f_high, 1),
        "score": round(d.score, 3), "snr_db": round(d.snr_db, 2),
        "clock_method": clock.method, "clock_uncertainty_s": clock.uncertainty_s,
        "lat": f"{lat:.6f}", "lon": f"{lon:.6f}",
    }


def process(rec: Recording, cfg: Config, plot_dir: str | None = None,
            carried_offset: float | None = None) -> list[dict]:
    """Detect events in one recording; optionally write review plots to plot_dir.

    carried_offset: see timing.carried_offsets(), for files recorded before the GPS set the clock.
    """
    x, fs = rec.read()
    info, gps = rec.info(), rec.gps()
    clock = file_clock(rec, cfg.clock_method, info=info, gps=gps, carried_offset=carried_offset)
    dets: list[Detection] = []
    for kind in cfg.kinds:
        dets += classes.get(kind).detect(x, fs, cfg.params_for(kind))
    dets.sort(key=lambda d: d.onset)

    if plot_dir:
        from .plot import plot_file, plot_snippets
        out = Path(plot_dir) / f"unit{rec.unit}"
        out.mkdir(parents=True, exist_ok=True)
        plot_file(x, fs, dets, str(out / f"{rec.stem}.png"), rec.stem)
        for kind in cfg.kinds:
            if kind == "transient":
                continue  # far too many for snippet grids
            ds = [d for d in dets if d.kind == kind]
            if ds:
                fmax = max(500.0, 1.5 * classes.get(kind).band[1])
                plot_snippets(x, fs, ds, str(out / f"{rec.stem}_{kind}s.png"), rec.stem, fmax=fmax)

    return [annotate(rec, d, clock, gps.fix_t, gps.fix_lat, gps.fix_lon) for d in dets]


def process_safe(args: tuple) -> tuple[Recording, list[dict], str | None]:
    """process(*args) for worker pools: returns (recording, rows, error) instead of raising."""
    rec = args[0]
    try:
        return rec, process(*args), None
    except Exception as e:  # keep going past a single bad file
        return rec, [], repr(e)


def read_csv(path: str | os.PathLike) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(rows: list[dict], path: str | os.PathLike) -> None:
    """Detections in COLUMNS order, followed by any extra columns the rows carry (labels, queue notes, ...)."""
    extra = list(dict.fromkeys(k for r in rows for k in r if k not in COLUMNS))
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS + extra, restval="")
        w.writeheader()
        w.writerows(rows)
