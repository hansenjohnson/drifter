"""Command line entry point: detect calls and transients in a deployment directory."""

from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone

from . import classes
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
    ap.add_argument("--default-unit", default="0",
                    help="unit id for older file names without UNIT<id> (e.g. GSL 2025); default 0")
    ap.add_argument("--start", type=_utc, help="UTC, e.g. 2026-04-20T16:30 (files starting earlier are skipped)")
    ap.add_argument("--end", type=_utc, help="UTC; files starting after this are skipped")
    ap.add_argument("--kinds", default="upcall,transient",
                    help=f"sound classes to detect, comma separated ({', '.join(classes.detectors())})")
    ap.add_argument("--param", action="append", default=[], metavar="KIND.FIELD=VALUE",
                    help="override a detector parameter, e.g. upcall.threshold=6 or transient.fmin=200; repeatable")
    ap.add_argument("--upcall-threshold", type=float, help="same as --param upcall.threshold=...")
    ap.add_argument("--transient-threshold", type=float, help="same as --param transient.threshold_db=...")
    ap.add_argument("--clock", choices=["best", *METHODS], default="best",
                    help="how to time each file's samples; 'best' uses the most accurate available (see tdoa.analysis.timing)")
    ap.add_argument("--plots", metavar="DIR", help="write review spectrograms to DIR")
    ap.add_argument("-j", "--jobs", type=int, default=None, help="worker processes (default: CPU count)")
    a = ap.parse_args(argv)

    recs = scan(a.root, default_unit=a.default_unit)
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

    specs = list(a.param)
    if a.upcall_threshold is not None:
        specs.append(f"upcall.threshold={a.upcall_threshold}")
    if a.transient_threshold is not None:
        specs.append(f"transient.threshold_db={a.transient_threshold}")
    try:
        params: dict = {}
        for s in specs:
            params = classes.parse_param(s, params)
        cfg = Config(kinds=tuple(k.strip() for k in a.kinds.split(",") if k.strip()), params=params,
                     clock_method=a.clock)
    except (KeyError, ValueError) as e:
        ap.error(str(e.args[0]) if e.args else str(e))
    rows, t0 = [], time.time()
    # offsets come from neighbouring files, so compute them over the whole unit, not just the filtered files
    carried = carried_offsets(scan(a.root, default_unit=a.default_unit))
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
