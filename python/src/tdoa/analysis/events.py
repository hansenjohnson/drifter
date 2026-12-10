"""tdoa-events: match detections across drifters, then estimate each multi-drifter event's TDOAs.

    uv run tdoa-events detections.csv --recordings ~/Documents/2026-04-20 -o events/
    uv run tdoa-events detections.csv -o events/            # matching and chance rates only

Writes, in the output folder:
  events.csv          one row per (event, unit): which detections were matched (tdoa.analysis.associate)
  event_tdoas.csv     one row per (event, pair of units): cross-correlation TDOA, its quality, the
                      onset difference as an independent check, and the clocks behind it
  event_closures.csv  one row per (event, triplet): tdoa_ij + tdoa_jk - tdoa_ik

Each drifter's audio is cut around its own detector onset, from the class's tdoa_pre_s before it to tdoa_post_s
after it (classes.SoundClass), by GPS time (tdoa.analysis.extract), and correlated in the class's band with
its method. The correlation only searches the residual lag, within twice the class's onset slack, and adds
the onset difference back. A short sound then sits in a short window however far apart the drifters are.
--window common uses one window for every drifter instead (earliest onset - pre to latest onset + post).
The prewhitened methods get a noise-only stretch from before the window, clear of other detections; if
some unit has none, the event falls back to plain "cc". Lags are limited to d_ij / c + u_i + u_j + 10 ms.

With three or more units, each pair's peak is chosen jointly (xcorr.joint_tdoas): the TDOAs must fit one set of
arrival times, which fixes most cycle slips on narrowband calls. --peaks independent takes each pair's highest
peak instead; independent_tdoa_s always records that, for comparison.

TDOAs here are in the units' own clocks, so they include clock errors (±50 ms for mtime-timed files). The
closure doesn't: clock offsets cancel in it, so it checks the cross-correlation on poorly timed data too.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import associate, classes, extract, xcorr
from .io import DEFAULT_UNIT, scan
from .pipeline import read_csv
from .session import Session, distance_m

LAG_MARGIN_S = 0.01
MIN_COVERAGE = 0.99

TDOA_COLUMNS = ["event", "kind", "n_units", "unit_a", "unit_b", "tdoa_s", "onset_tdoa_s", "tdoa_minus_onset_s",
                "peak", "independent_tdoa_s", "peaks", "psr", "second_tdoa_s", "max_lag_s", "method", "distance_m", "window", "window_s",
                "clock_a", "clock_b", "uncertainty_a_s", "uncertainty_b_s", "crosses_file", "max_jump_s"]
CLOSURE_COLUMNS = ["event", "kind", "units", "closure_s", "min_peak", "method"]


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


def _pos(d: dict, session: Session) -> tuple[float, float] | None:
    lat, lon = _f(d.get("lat")), _f(d.get("lon"))
    if math.isfinite(lat) and math.isfinite(lon):
        return lat, lon
    return session.position(str(d["unit"]), _f(d.get("t_peak", d["t_onset"])))


@dataclass
class EventCorrelations:
    """Everything behind one event's TDOAs: the segments, their exact start times and each pair's correlation."""
    segments: dict[str, np.ndarray]
    starts: dict[str, float]          # GPS (unit-clock) time of each segment's first sample
    fs: float
    method: str
    window: str
    length: float
    infos: dict[str, extract.SegmentInfo]
    corrs: dict[tuple[str, str], xcorr.PairCorrelation]
    pair_info: dict[tuple[str, str], tuple[float, float, float]]  # distance, uncertainty a, uncertainty b


def event_correlations(session: Session, ev: associate.Event, busy: dict[str, list[tuple[float, float]]],
                       sound_speed: float = associate.SOUND_SPEED, max_spacing_m: float = associate.MAX_SPACING_M,
                       method: str | None = None, noise_factor: float = 2.0, min_noise_s: float = 1.0,
                       window: str = "aligned") -> EventCorrelations | str:
    """Cut each unit's audio for an event and correlate every pair. Returns EventCorrelations, or a string
    saying why the event can't be correlated ("no audio for unit 3", ...).

    window: "aligned" (each unit's segment around its own onset) or "common" (one window for all)."""
    cls = classes.get(ev.kind)
    onsets = {u: ev.t(u) for u in ev.units}
    if window == "aligned":
        starts = {u: t - cls.tdoa_pre_s for u, t in onsets.items()}
        length = cls.tdoa_pre_s + cls.tdoa_post_s
        search = 2 * cls.match_slack_s
    elif window == "common":
        t0 = min(onsets.values()) - cls.tdoa_pre_s
        length = max(onsets.values()) + cls.tdoa_post_s - t0
        starts = {u: t0 for u in onsets}
        search = None
    else:
        raise ValueError(f"window must be 'aligned' or 'common', not {window!r}")
    segs, infos, fs_all = {}, {}, set()
    for u in ev.units:
        x, fs, info = extract.segment(session, u, starts[u], starts[u] + length, snap_to_samples=True)
        if not x.size or info.coverage < MIN_COVERAGE:
            return f"no audio for unit {u}" if not x.size else f"gap in unit {u}'s audio"
        segs[u], infos[u] = x, info
        starts[u] = info.t0  # on the unit's sample grid
        fs_all.add(fs)
    if len(fs_all) != 1:
        return "units have different sample rates"
    fs = fs_all.pop()
    method = method or cls.tdoa_method
    noise = None
    if method in xcorr.NEEDS_NOISE:
        n_len = max(noise_factor * length, min_noise_s)
        noise = {}
        for u in ev.units:
            n = extract.noise(session, u, min(starts.values()), n_len, avoid=busy.get(u, []))
            if n is None:
                noise = None
                break
            noise[u] = n[0]
        if noise is None:
            method = "cc"
    pos = {u: _pos(ev.members[u], session) for u in ev.units}
    corrs, lags = {}, {}
    for a, b in itertools.combinations(ev.units, 2):
        da, db = ev.members[a], ev.members[b]
        d = distance_m(pos[a], pos[b]) if pos[a] and pos[b] else max_spacing_m
        ua = _f(da.get("clock_uncertainty_s"))
        ub = _f(db.get("clock_uncertainty_s"))
        ua, ub = (ua if math.isfinite(ua) else 0.05), (ub if math.isfinite(ub) else 0.05)
        max_lag = d / sound_speed + ua + ub + LAG_MARGIN_S
        nk = {"noise_a": noise[a], "noise_b": noise[b]} if noise else {}
        corrs[(a, b)] = xcorr.pair_correlation(segs[a], segs[b], fs, max_lag, cls.band, method,
                                               offset=starts[a] - starts[b], search=search, **nk)
        lags[(a, b)] = (d, ua, ub)
    return EventCorrelations(segs, starts, fs, method, window, length, infos, corrs, lags)


def event_tdoa(session: Session, ev: associate.Event, busy: dict[str, list[tuple[float, float]]],
               sound_speed: float = associate.SOUND_SPEED, max_spacing_m: float = associate.MAX_SPACING_M,
               method: str | None = None, noise_factor: float = 2.0, min_noise_s: float = 1.0,
               window: str = "aligned", peaks: str = "joint") -> tuple[list[dict], list[dict], str]:
    """TDOAs and closures for one multi-unit event. Returns (pair rows, closure rows, status).

    window: see event_correlations; peaks: "joint" (xcorr.joint_tdoas) or "independent" (each pair's highest).
    status is "ok", or why the event was skipped ("no audio for unit 3", ...)."""
    ec = event_correlations(session, ev, busy, sound_speed, max_spacing_m, method, noise_factor, min_noise_s,
                            window)
    if isinstance(ec, str):
        return [], [], ec
    onsets = {u: ev.t(u) for u in ev.units}
    method, length, infos, rows = ec.method, ec.length, ec.infos, []
    indep = {p: c.estimate() for p, c in ec.corrs.items()}
    est = xcorr.joint_tdoas(ec.corrs)[0] if peaks == "joint" else indep
    for (a, b), e in est.items():
        d, ua, ub = ec.pair_info[(a, b)]
        onset_tdoa = onsets[a] - onsets[b]
        rows.append({
            "event": ev.id, "kind": ev.kind, "n_units": ev.n_units, "unit_a": a, "unit_b": b,
            "tdoa_s": f"{e.tdoa:.7f}", "onset_tdoa_s": f"{onset_tdoa:.6f}",
            "tdoa_minus_onset_s": f"{e.tdoa - onset_tdoa:.6f}", "peak": f"{e.peak:.4f}",
            "independent_tdoa_s": f"{indep[(a, b)].tdoa:.7f}", "peaks": peaks if ev.n_units > 2 else "independent",
            "psr": f"{e.psr:.3f}", "second_tdoa_s": f"{e.second_tdoa:.7f}", "max_lag_s": f"{e.max_lag:.4f}",
            "method": method, "distance_m": f"{d:.1f}", "window": window, "window_s": f"{length:.3f}",
            "clock_a": ";".join(infos[a].methods), "clock_b": ";".join(infos[b].methods),
            "uncertainty_a_s": ua, "uncertainty_b_s": ub,
            "crosses_file": int(infos[a].crosses_boundary or infos[b].crosses_boundary),
            "max_jump_s": f"{max(infos[a].max_jump_s, infos[b].max_jump_s):.6f}",
        })
    clos = [{"event": ev.id, "kind": ev.kind, "units": "-".join(k), "closure_s": f"{v:.7f}",
             "min_peak": f"{min(est[(k[0], k[1])].peak, est[(k[1], k[2])].peak, est[(k[0], k[2])].peak):.4f}",
             "method": method}
            for k, v in xcorr.closure(est).items()]
    return rows, clos, "ok"


def _write(path: Path, rows: list[dict], columns: list[str]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def print_matching(events: list[associate.Event], chance: dict | None) -> None:
    co = associate.coincidence(events)
    print("matching: share of detections heard on another unit too"
          + (" (chance: the same with each unit's times shifted by 60-90 s)" if chance else ""))
    print(f"  {'kind':10} {'day':10} {'detections':>10} {'matched':>8}" + (f" {'chance':>7}" if chance else ""))
    for (kind, day), (n, m) in sorted(co.items()):
        line = f"  {kind:10} {day:10} {n:10d} {100 * m / n:7.1f}%"
        if chance:
            line += f" {100 * chance.get((kind, day), 0.0):6.1f}%"
        print(line)
    by = Counter((e.kind, e.n_units) for e in events)
    for kind in sorted({k for k, _ in by}):
        print(f"  {kind}: events by number of units: "
              + ", ".join(f"{n}: {by[(kind, n)]}" for n in sorted(n for k, n in by if k == kind)))


def print_tdoas(tdoas: list[dict], closures: list[dict], status: Counter) -> None:
    print("TDOA: " + ", ".join(f"{v} {k}" for k, v in status.most_common()))
    for kind in sorted({r["kind"] for r in tdoas}):
        t = [r for r in tdoas if r["kind"] == kind]
        c = np.abs([_f(r["closure_s"]) for r in closures if r["kind"] == kind]) * 1e3
        pk = np.array([_f(r["peak"]) for r in t])
        dev = np.abs([_f(r["tdoa_minus_onset_s"]) for r in t]) * 1e3
        meth = Counter(r["method"] for r in t)
        changed = sum(abs(_f(r["tdoa_s"]) - _f(r["independent_tdoa_s"])) > 1e-4 for r in t)
        print(f"  {kind}: {len(t)} pairs ({', '.join(f'{m} {n}' for m, n in meth.most_common())}); "
              f"peak median {np.median(pk):.2f}; |xcorr - onset TDOA| median {np.median(dev):.1f} ms; "
              f"{changed} pairs moved off their highest peak by joint selection")
        if c.size:
            print(f"    {c.size} triplets: |closure| median {np.median(c):.2f} ms; "
                  f"< 1 ms {100 * np.mean(c < 1):.0f}%, < 5 ms {100 * np.mean(c < 5):.0f}%, "
                  f"> 20 ms {100 * np.mean(c > 20):.0f}%")
            cp = np.array([_f(r["min_peak"]) for r in closures if r["kind"] == kind])
            for lo, hi in ((0, 0.2), (0.2, 0.4), (0.4, 1.01)):
                sel = (cp >= lo) & (cp < hi)
                if sel.any():
                    print(f"      min peak {lo:.1f}-{min(hi, 1):.1f}: n={sel.sum():4d}  |closure| median "
                          f"{np.median(c[sel]):7.2f} ms, < 1 ms {100 * np.mean(c[sel] < 1):3.0f}%")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="tdoa-events", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("detections", help="tdoa-detect CSV (any number of units)")
    ap.add_argument("-o", "--out", required=True, help="output folder")
    ap.add_argument("--recordings", help="deployment folder(s) the detections came from, comma-separated; "
                                         "without it only the matching runs")
    ap.add_argument("--kinds", help="sound classes to match, comma-separated (default: all in the CSV)")
    ap.add_argument("--sound-speed", type=float, default=associate.SOUND_SPEED)
    ap.add_argument("--max-spacing", type=float, default=associate.MAX_SPACING_M,
                    help="drifter spacing (m) assumed when a position is missing")
    ap.add_argument("--method", choices=xcorr.METHODS, help="xcorr method for every class (default: each class's)")
    ap.add_argument("--window", choices=("aligned", "common"), default="aligned",
                    help="cut each unit's audio around its own onset (default), or one window for all units")
    ap.add_argument("--peaks", choices=("joint", "independent"), default="joint",
                    help="choose correlation peaks jointly across pairs (default), or each pair's highest")
    ap.add_argument("--no-chance", action="store_true", help="skip the chance estimate")
    ap.add_argument("--clock", default="best", help="clock method (see tdoa-detect --clock)")
    ap.add_argument("--default-unit", default=DEFAULT_UNIT)
    a = ap.parse_args(argv)

    all_rows = read_csv(a.detections)
    rows = all_rows
    kinds = a.kinds.split(",") if a.kinds else sorted({r["kind"] for r in rows if not classes.get(r["kind"]).train})
    rows = [r for r in rows if r["kind"] in kinds]
    session = None
    if a.recordings:
        recs = []
        for root in a.recordings.split(","):
            found = scan(root, default_unit=a.default_unit) if Path(root).is_dir() else []
            if not found:
                ap.error(f"no recordings in {root!r} (is the drive mounted?)")
            recs += found
        session = Session(recs, clock_method=a.clock)
    kw = dict(sound_speed=a.sound_speed, max_spacing_m=a.max_spacing, session=session)
    events = associate.match(rows, kinds, **kw)
    chance = None if a.no_chance else associate.chance(rows, kinds, **kw)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    _write(out / "events.csv", associate.event_rows(events), associate.EVENT_COLUMNS)
    print_matching(events, chance)
    if session is None:
        print(f"wrote {out / 'events.csv'}")
        return

    busy = defaultdict(list)
    for u in session.units:
        busy[u] = extract.busy_intervals(all_rows, u, pad_s=0.05)  # any kind
    tdoas, closures, status = [], [], Counter()
    multi = [e for e in events if e.n_units > 1]
    for k, ev in enumerate(multi):
        t, c, st = event_tdoa(session, ev, busy, a.sound_speed, a.max_spacing, a.method, window=a.window,
                              peaks=a.peaks)
        tdoas += t
        closures += c
        status[st] += 1
        if (k + 1) % 200 == 0:
            print(f"  ... {k + 1}/{len(multi)} events", flush=True)
    _write(out / "event_tdoas.csv", tdoas, TDOA_COLUMNS)
    _write(out / "event_closures.csv", closures, CLOSURE_COLUMNS)
    print_tdoas(tdoas, closures, status)
    print(f"wrote {out / 'events.csv'}, {out / 'event_tdoas.csv'} and {out / 'event_closures.csv'}")


if __name__ == "__main__":
    main()
