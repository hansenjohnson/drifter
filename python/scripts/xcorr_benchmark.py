#!/usr/bin/env python3
"""Compare the TDOA estimators in tdoa.analysis.xcorr on simulated scenes (tdoa.analysis.sim).

For each combination of call kind, propagation (direct; + surface echo; + surface and bottom echoes) and SNR,
runs --trials random scenes: three drifters in a triangle, a source anywhere within --radius at 5-20 m
depth. Each pair's TDOA is estimated with every method from a window placed as a detector would place it
(the earliest arrival, give or take --onset-jitter), and compared with the true TDOA. The whiten and ml
methods also get each drifter's noise from the --noise-s seconds before that window.

Positions and clocks are exact here, so the errors are the estimators' own. --snr is the in-band SNR at
the nearest drifter; the other two are farther and quieter.

--window aligned (the default) correlates each sound the way tdoa-events does: each drifter's audio is cut
around its own detector onset (jittered by --onset-jitter) with its sound class's window (tdoa.analysis.classes:
tdoa_pre_s before to tdoa_post_s after) and band, and the residual lag is searched within twice the class's
onset slack. --window common uses one class window for all drifters (earliest onset - pre to latest onset +
post). --window fixed is the old window: 0.5 s before the first onset to the call's length plus the lag
limit plus 0.5 s after it, in the call's own band.
--peaks independent,joint compares taking each pair's highest correlation peak with choosing the peaks jointly
(xcorr.joint_tdoas); rows are labelled method/joint. --drifters 4 uses a 2 x 2 square instead of the triangle.
--classes picks call shapes by sound class (e.g. rw_tonal = rw_downsweep and rw_moan).

    uv run python scripts/xcorr_benchmark.py --classes upcall,gunshot,rw_tonal,sperm_click --methods cc,whiten \
        --out ../data/xcorr_benchmark_classes

    uv run python scripts/xcorr_benchmark.py --trials 40 --out ../data/xcorr_benchmark
    uv run python scripts/xcorr_benchmark.py --noise-dir ~/Documents/"Drifter field tests"/2026-04-20 \\
        --detections ../data/detections.csv --noise-level -60 --out ../data/xcorr_benchmark_field

Writes trials.csv (one row per pair, method and trial) and summary.csv, and prints the summary.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import math
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from tdoa.analysis import classes, sim, xcorr

FS = 44100
SHAPE_CLASS = {  # simulator call shape -> the sound class it stands in for
    "upcall": "upcall", "gunshot": "gunshot", "fin": "fin", "humpback": "humpback",
    "rw_downsweep": "rw_tonal", "rw_moan": "rw_tonal", "sperm_click": "sperm_click", "click_train": "sperm_click",
}
PROPS = {
    "direct": dict(),
    "surface": dict(surface=True),
    "surf+bottom": dict(surface=True, water_depth=30.0),
}


def trial(job: dict) -> list[dict]:
    rng = np.random.default_rng(job["seed"])
    layout = sim.triangle(job["spacing"]) if job["drifters"] == 3 else sim.grid(2, 2, job["spacing"])
    rx = sim.receivers_at(layout, depth=2.0)
    r, a = job["radius"] * math.sqrt(rng.random()), 2 * math.pi * rng.random()
    src_pos = (r * math.cos(a), r * math.sin(a), float(rng.uniform(5, 20)))
    shape = sim.CallShape(job["kind"])
    t_emit = 2.0 + job["noise_s"]
    src = sim.Source(src_pos, t_emit, shape, snr_db=job["snr"])
    max_lag = xcorr.max_lag_s(rx[0].pos, rx[1].pos, sim.testcalls.SOUND_SPEED, job["margin"])
    duration = t_emit + (job["radius"] + job["spacing"]) / 1400 + shape.duration + max_lag + 2.0
    if job["noise_dir"]:
        noise = sim.FieldNoise.from_dir(job["noise_dir"], job["detections"], level_db=job["noise_level"],
                                        level_band=shape.band, exclude_units=job["exclude_units"])
    else:
        noise = sim.WhiteNoise(0.01)
    sc = sim.simulate(rx, [src], duration, FS, noise=noise, propagation=sim.Propagation(**PROPS[job["prop"]]),
                      seed=job["seed"])
    cls = classes.get(SHAPE_CLASS[job["kind"]])
    jitter = job["onset_jitter"]
    if jitter is None:  # detector onsets: sub-ms for impulses, tens of ms for tonal calls that fade in
        jitter = 0.002 if cls.match_slack_s <= 0.05 else 0.05
    onsets = {r.name: sc.arrival(r.name).toa + rng.normal(0, jitter) for r in rx}
    search = None
    if job["window"] == "aligned":
        starts = {u: t - cls.tdoa_pre_s for u, t in onsets.items()}
        length, band, search = cls.tdoa_pre_s + cls.tdoa_post_s, cls.band, 2 * cls.match_slack_s
    elif job["window"] == "common":
        t0 = min(onsets.values()) - cls.tdoa_pre_s
        starts = dict.fromkeys(onsets, t0)
        length, band = max(onsets.values()) + cls.tdoa_post_s - t0, cls.band
    else:
        t0 = min(onsets.values()) - 0.5
        starts = dict.fromkeys(onsets, t0)
        length, band = shape.duration + max_lag + 1.0, shape.band
    starts = {u: sc.t0 + round((t - sc.t0) * FS) / FS for u, t in starts.items()}  # on the sample grid
    t0 = min(starts.values())  # the noise stretch ends here
    segs = {r.name: xcorr.segment(sc.audio[r.name], FS, sc.t0, starts[r.name], starts[r.name] + length) for r in rx}
    noise = {r.name: xcorr.segment(sc.audio[r.name], FS, sc.t0, t0 - job["noise_s"], t0) for r in rx}
    truth = sc.tdoa()
    names = [r.name for r in rx]
    rows = []
    for method in job["methods"]:
        corrs = {}
        for ii, i in enumerate(names):
            for j in names[ii + 1:]:
                ml = xcorr.max_lag_s(sc.reported_pos[i], sc.reported_pos[j], sim.testcalls.SOUND_SPEED, job["margin"])
                corrs[(i, j)] = xcorr.pair_correlation(segs[i], segs[j], FS, ml, band, method,
                                                       offset=starts[i] - starts[j], search=search,
                                                       noise_a=noise[i], noise_b=noise[j])
        for sel in job["peaks"]:
            est = ({p: c.estimate() for p, c in corrs.items()} if sel == "independent"
                   else xcorr.joint_tdoas(corrs)[0])
            clos = max(abs(v) for v in xcorr.closure(est).values())
            label = method if sel == "independent" else f"{method}/joint"
            for (i, j), e in est.items():
                t = truth[names.index(i), names.index(j)]
                rows.append({"kind": job["kind"], "class": cls.name, "window_s": length, "prop": job["prop"],
                             "snr": job["snr"], "seed": job["seed"], "method": label, "pair": f"{i}-{j}",
                             "true_ms": 1e3 * t, "est_ms": 1e3 * e.tdoa, "err_ms": 1e3 * (e.tdoa - t),
                             "peak": e.peak, "psr": e.psr, "closure_ms": 1e3 * clos})
    return rows


def summarize(rows: list[dict], outlier_ms: float) -> list[dict]:
    out = []
    key = lambda r: (r["kind"], r["prop"], r["snr"], r["method"])
    for k, g in itertools.groupby(sorted(rows, key=key), key=key):
        g = list(g)
        err = np.abs([r["err_ms"] for r in g])
        good = err <= outlier_ms
        out.append({"kind": k[0], "prop": k[1], "snr": k[2], "method": k[3], "n": len(g),
                    "median_ms": float(np.median(err)),
                    "p90_good_ms": float(np.percentile(err[good], 90)) if good.any() else math.nan,
                    "outliers_pct": 100 * float(1 - good.mean()),
                    "peak_good": float(np.median([r["peak"] for r, ok in zip(g, good) if ok])) if good.any() else math.nan,
                    "peak_bad": float(np.median([r["peak"] for r, ok in zip(g, good) if not ok])) if (~good).any() else math.nan})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trials", type=int, default=30)
    ap.add_argument("--kinds", default="upcall,gunshot", help="call shapes: " + ", ".join(SHAPE_CLASS))
    ap.add_argument("--classes", help="sound classes instead of --kinds: every shape standing in for them")
    ap.add_argument("--window", choices=("aligned", "common", "fixed"), default="aligned")
    ap.add_argument("--props", default=",".join(PROPS))
    ap.add_argument("--snrs", default="20,10,5,0,-5")
    ap.add_argument("--spacing", type=float, default=500.0)
    ap.add_argument("--radius", type=float, default=600.0)
    ap.add_argument("--margin", type=float, default=0.01, help="added to the lag limit (s)")
    ap.add_argument("--onset-jitter", type=float,
                    help="detector onset error, 1 sigma (s); default 2 ms for impulsive classes, 50 ms for tonal")
    ap.add_argument("--outlier-ms", type=float, default=5.0, help="errors above this count as outliers")
    ap.add_argument("--noise-dir")
    ap.add_argument("--detections")
    ap.add_argument("--noise-level", type=float, default=-60.0)
    ap.add_argument("--exclude-units", default="1",
                    help="units whose recordings aren't used as noise (2026-04-20: unit 1's hydrophone was "
                         "probably not working); '' for none")
    ap.add_argument("--noise-s", type=float, default=6.0, help="noise-only stretch before the call (s)")
    ap.add_argument("--methods", default=",".join(xcorr.METHODS))
    ap.add_argument("--peaks", default="independent", help="independent, joint, or both comma-separated")
    ap.add_argument("--drifters", type=int, choices=(3, 4), default=3)
    ap.add_argument("-j", "--jobs", type=int)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    kinds = ([k for k, c in SHAPE_CLASS.items() if c in a.classes.split(",")] if a.classes
             else a.kinds.split(","))
    if not kinds:
        ap.error(f"no call shapes for --classes {a.classes}; known: {', '.join(sorted(set(SHAPE_CLASS.values())))}")
    jobs = [dict(kind=k, window=a.window, peaks=a.peaks.split(","), drifters=a.drifters, prop=p, snr=float(s), seed=n, spacing=a.spacing, radius=a.radius, margin=a.margin,
                 onset_jitter=a.onset_jitter, noise_dir=a.noise_dir, detections=a.detections,
                 noise_level=a.noise_level, noise_s=a.noise_s, methods=a.methods.split(","),
                 exclude_units=tuple(u for u in a.exclude_units.split(",") if u))
            for k in kinds for p in a.props.split(",") for s in a.snrs.split(",")
            for n in range(a.trials)]
    rows = []
    with ProcessPoolExecutor(a.jobs) as ex:
        for r in ex.map(trial, jobs, chunksize=4):
            rows += r
    summary = summarize(rows, a.outlier_ms)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (("trials.csv", rows), ("summary.csv", summary)):
        with open(out / name, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(data[0]))
            w.writeheader()
            w.writerows(data)

    print(f"window: {a.window}")
    for k in kinds:
        w = [r["window_s"] for r in rows if r["kind"] == k]
        print(f"  {k}: class {SHAPE_CLASS[k]}, window median {np.median(w):.2f} s")
    print(f"|error| in ms over {a.trials} scenes x {3 if a.drifters == 3 else 6} pairs; outliers: |error| > {a.outlier_ms} ms; "
          f"p90 is over the rest; peak = median normalized peak of good / outlier estimates")
    print(f"{'kind':12} {'prop':11} {'snr':>4} {'method':12} {'median':>7} {'p90':>7} {'outl%':>6} {'pk good':>7} {'pk bad':>7}")
    for s in summary:
        print(f"{s['kind']:12} {s['prop']:11} {s['snr']:4.0f} {s['method']:12} {s['median_ms']:7.3f} "
              f"{s['p90_good_ms']:7.3f} {s['outliers_pct']:6.1f} {s['peak_good']:7.2f} {s['peak_bad']:7.2f}")
    print(f"wrote {out / 'trials.csv'} and {out / 'summary.csv'}")


if __name__ == "__main__":
    main()
