"""Command line entry point: detect calls and transients in a deployment directory."""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone

from .detect import TransientParams, UpcallParams
from .io import scan
from .pipeline import Config, process_safe, write_csv
from .timing import METHODS, carried_offsets


def _utc(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-detect", description=__doc__)
    ap.add_argument("root", help="directory containing drifter recordings (searched recursively)")
    ap.add_argument("-o", "--output", default="detections.csv")
    ap.add_argument("--units", help="comma separated unit ids to include (default: all)")
    ap.add_argument("--start", type=_utc, help="UTC, e.g. 2026-04-20T16:30 (files starting earlier are skipped)")
    ap.add_argument("--end", type=_utc, help="UTC; files starting after this are skipped")
    ap.add_argument("--kinds", default="upcall,transient", help="detectors to run (upcall, transient)")
    ap.add_argument("--upcall-threshold", type=float, default=UpcallParams.threshold)
    ap.add_argument("--transient-threshold", type=float, default=TransientParams.threshold_db)
    ap.add_argument("--clock", choices=["best", *METHODS], default="best",
                    help="how to time each file's samples; 'best' uses the most accurate available (see tdoa.analysis.timing)")
    ap.add_argument("--plots", metavar="DIR", help="write review spectrograms to DIR")
    ap.add_argument("-j", "--jobs", type=int, default=None, help="worker processes (default: CPU count)")
    a = ap.parse_args(argv)

    recs = scan(a.root)
    if a.units:
        keep = set(a.units.split(","))
        recs = [r for r in recs if r.unit in keep]
    if a.start is not None:
        recs = [r for r in recs if r.name_time + 300 >= a.start]
    if a.end is not None:
        recs = [r for r in recs if r.name_time <= a.end]
    if not recs:
        print("no recordings found", file=sys.stderr)
        return 1

    cfg = Config(
        kinds=tuple(a.kinds.split(",")),
        upcall=UpcallParams(threshold=a.upcall_threshold),
        transient=TransientParams(threshold_db=a.transient_threshold),
        clock_method=a.clock,
    )
    rows, t0 = [], time.time()
    # offsets come from neighbouring files, so compute them over the whole unit, not just the filtered files
    carried = carried_offsets(scan(a.root))
    with ProcessPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(process_safe, (r, cfg, a.plots, carried.get(r))) for r in recs]
        for i, fut in enumerate(as_completed(futs), 1):
            rec, out, err = fut.result()
            rows += out
            msg = f"error: {err}" if err else f"{len(out)} detections"
            print(f"[{i}/{len(recs)}] {rec.stem}: {msg}", file=sys.stderr)

    rows.sort(key=lambda r: float(r["t_onset"]))
    write_csv(rows, a.output)
    n_up = sum(r["kind"] == "upcall" for r in rows)
    print(f"wrote {len(rows)} detections ({n_up} upcalls) from {len(recs)} files to {a.output} "
          f"in {time.time() - t0:.0f} s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
