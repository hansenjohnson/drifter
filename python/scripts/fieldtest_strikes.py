"""Find test strikes (a pipe struck in the water) on every drifter and write a strike list.

    uv run python scripts/fieldtest_strikes.py ../data/fieldtest-2026-12-17 \
        --gpx ../data/fieldtest-2026-12-17/garmin-gps-backup.gpx \
        --phone ../data/fieldtest-2026-12-17/phone-recordings \
        --sound-speed 1481 --out ../data/fieldtest-2026-12-17/analysis/strikes.csv

Where to look: each phone clip (start = creation_time - duration, see fieldtest_timeline.py) widened by
--pad seconds, or --window START,END (ISO UTC, repeatable). In each window every drifter's audio is
band-passed (--band, 3-10 kHz: an outboard motor fills the band below ~3 kHz) and its energy in 5 ms frames
compared with a running median over 2 s: peaks --min-db above it are candidate strikes. Peaks on different drifters within --group seconds are one strike; strikes heard on
fewer than --min-units drifters are dropped.

Each drifter's first arrival is picked on the raw samples (a causal high-pass, so nothing leaks ahead of the
onset): the first sample above max(--onset-sigma x the noise just before, --onset-frac x the peak). Clipped
drifters (|x| >= 0.99 near the peak) are flagged; their onset is still usable, their waveform is not.

The strike position is the GPX track (the dinghy's GPS) interpolated at the strike; when its nearest point is
more than --max-gap seconds away (a watch's "smart recording" left a 95 s gap on 2026-12-17), lat/lon are left
blank and `tdoa-locate calibrate` skips the row. A drifter within
--aboard metres of it at the strike and 30 s either side is taken to be aboard (riding in the dinghy), and its onset gives the emission time,
so each other drifter's onset gives a range: the "apparent speed" column is distance / travel time.

Output (one row per strike), readable by `tdoa-locate calibrate <recordings> strikes.csv`:
    unit, start, length, f_low, f_high, lat, lon   the box to search from (on the strongest unclipped
                                                   drifter that is not aboard) and the strike position
    strike, window, t_strike, gpx_gap_s, aboard    strike number, which window, the earliest onset (GPS time),
                                                   seconds from the GPX's nearest point, drifters aboard
    onset_U<n>, snr_db_U<n>, clipped_U<n>, lat_U<n>, lon_U<n>, dist_U<n>   per drifter
    resid_U<n>   onset-based delay to the box's unit minus the delay predicted from the positions (s)
    speed_U<n>   distance / (onset - emission onset), when a drifter was aboard
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy import ndimage, signal

sys.path.insert(0, str(Path(__file__).parent))
from fieldtest_timeline import phone_clips  # noqa: E402

from tdoa.analysis import io, search  # noqa: E402
from tdoa.analysis.gpx import read_gpx  # noqa: E402
from tdoa.analysis.session import Session, distance_m  # noqa: E402

FRAME_S = 0.005
FLOOR_S = 2.0  # running-median window for the noise floor


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def frame_peaks(x: np.ndarray, fs: float, band, min_db: float, min_sep: float) -> tuple[np.ndarray, np.ndarray]:
    """Times (s from window start) and heights (dB over the running median) of band-energy peaks."""
    sos = signal.butter(4, [band[0], min(band[1], 0.45 * fs)], "bandpass", fs=fs, output="sos")
    y = signal.sosfiltfilt(sos, x)
    n = int(FRAME_S * fs)
    m = y.size // n
    e = 10 * np.log10((y[:m * n].reshape(m, n) ** 2).mean(1) + 1e-20)
    floor = ndimage.median_filter(e, size=int(FLOOR_S / FRAME_S), mode="nearest")
    rel = e - floor
    k, _ = signal.find_peaks(rel, height=min_db, distance=max(1, int(min_sep / FRAME_S)))
    return (k + 0.5) * n / fs, rel[k]  # n / fs, not FRAME_S: 220 samples is 4.989 ms, and that adds up


def first_arrival(x: np.ndarray, fs: float, t_peak: float, hp: float, sigma: float, frac: float):
    """(onset in s from window start, clipped) for the strike whose energy peak is at t_peak."""
    sos = signal.butter(4, hp, "highpass", fs=fs, output="sos")
    y = signal.sosfilt(sos, x)  # causal
    i_pk = int(t_peak * fs)
    lo, hi = max(0, i_pk - int(0.06 * fs)), min(y.size, i_pk + int(0.01 * fs))
    noise = y[max(0, lo - int(0.3 * fs)):lo]
    noise_sd = 1.4826 * np.median(np.abs(noise - np.median(noise))) if noise.size > 100 else np.nan
    seg = np.abs(y[lo:hi])
    if not seg.size or not np.isfinite(noise_sd):
        return np.nan, False
    thr = max(sigma * noise_sd, frac * seg.max())
    above = np.flatnonzero(seg > thr)
    if not above.size:
        return np.nan, False
    j = above[0]
    # interpolate the crossing between the last sample below and the first above
    a = seg[j - 1] if j > 0 else 0.0
    onset = (lo + j - 1 + (thr - a) / (seg[j] - a)) / fs if j > 0 else (lo + j) / fs
    clipped = bool(np.abs(x[lo:hi + int(0.02 * fs)]).max() >= 0.99)
    return onset, clipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("root", help="folder holding the drifters' recordings")
    ap.add_argument("--gpx", required=True, help="the dinghy's GPS track (strike positions)")
    ap.add_argument("--phone", help="folder of phone recordings: one search window per clip")
    ap.add_argument("--phone-stamp", choices=("end", "start"), default="end")
    ap.add_argument("--window", action="append", default=[], help="START,END in ISO UTC (repeatable)")
    ap.add_argument("--pad", type=float, default=5.0, help="widen each phone clip by this (s, default 5)")
    ap.add_argument("--band", default="3000-10000", help="detection band, Hz (default 3000-10000)")
    ap.add_argument("--min-db", type=float, default=20.0, help="peak height over the running median (dB, default 20)")
    ap.add_argument("--group", type=float, default=0.3, help="peaks this close on different drifters are one "
                                                            "strike (s, default 0.3)")
    ap.add_argument("--min-units", type=int, default=3)
    ap.add_argument("--hp", type=float, default=3000.0, help="high-pass for onset picking (Hz, default 3000: above the motor)")
    ap.add_argument("--onset-sigma", type=float, default=8.0)
    ap.add_argument("--onset-frac", type=float, default=0.1)
    ap.add_argument("--aboard", type=float, default=10.0, help="a drifter this close to the GPX is aboard (m)")
    ap.add_argument("--max-gap", type=float, default=10.0,
                    help="leave the position blank when the GPX's nearest point is further than this (s, default 10)")
    ap.add_argument("--sound-speed", type=float, default=1481.0)
    ap.add_argument("--box", default="0.01,0.06,500,5000",
                    help="search box: lead before the onset (s), length (s), f_low, f_high (Hz)")
    ap.add_argument("--out", required=True, help="strike list CSV")
    a = ap.parse_args(argv)

    band = tuple(float(v) for v in a.band.split("-"))
    lead, length, f_lo, f_hi = (float(v) for v in a.box.split(","))
    c = a.sound_speed
    s = Session(io.scan(a.root))
    units = s.units
    gpx = read_gpx(a.gpx)
    gtr = gpx.track()

    windows = []
    if a.phone:
        windows += [(name, t0 - a.pad, t1 + a.pad) for name, t0, t1 in phone_clips(Path(a.phone), a.phone_stamp)]
    for w in a.window:
        t0, t1 = (search.parse_time(v) for v in w.split(","))
        windows.append((w, t0, t1))
    if not windows:
        ap.error("give --phone or --window")

    rows = []
    for name, w0, w1 in windows:
        audio = {u: s.read_window(u, w0, w1) for u in units}
        cand = []  # (t, unit, height)
        for u, (x, fs) in audio.items():
            if not np.any(x):
                continue
            ts, hs = frame_peaks(x, fs, band, a.min_db, 0.3)
            cand += [(float(t), u, float(h)) for t, h in zip(ts, hs)]
        cand.sort()
        groups, cur = [], []
        for cnd in cand:
            if cur and cnd[0] - cur[0][0] > a.group:
                groups.append(cur)
                cur = []
            cur.append(cnd)
        if cur:
            groups.append(cur)
        n_win = 0
        for g in groups:
            best = {}
            for t, u, h in g:  # strongest peak per unit
                if u not in best or h > best[u][1]:
                    best[u] = (t, h)
            if len(best) < a.min_units:
                continue
            on, clip, snr = {}, {}, {}
            for u, (t, h) in best.items():
                x, fs = audio[u]
                o, cl = first_arrival(x, fs, t, a.hp, a.onset_sigma, a.onset_frac)
                if np.isfinite(o):
                    on[u], clip[u], snr[u] = w0 + o, cl, h
            if len(on) < a.min_units:
                continue
            t_strike = min(on.values())
            i = int(np.searchsorted(gtr.t, t_strike))
            gap = float(min(abs(gtr.t[min(i, gtr.t.size - 1)] - t_strike), abs(gtr.t[max(i - 1, 0)] - t_strike)))
            src = gpx.position(t_strike, max_gap_s=a.max_gap)
            pos = {u: s.position(u, on[u]) for u in on}
            dist = {u: distance_m(src, p) if p and src else np.nan for u, p in pos.items()}
            # aboard: near the dinghy's GPS for a minute around the strike, not just passing close to it
            aboard = [u for u in on if dist[u] < a.aboard and all(
                (p := s.position(u, t_strike + dt)) and (g := gpx.position(t_strike + dt, max_gap_s=a.max_gap))
                and distance_m(p, g) < a.aboard for dt in (-30.0, 30.0))]
            # search box on the strongest drifter that is neither clipped nor aboard
            pick = [u for u in on if not clip[u] and u not in aboard] or [u for u in on if not clip[u]] or list(on)
            ref = max(pick, key=lambda u: snr[u])
            n_win += 1
            row = {"unit": ref, "start": iso(on[ref] - lead), "length": length, "f_low": f_lo, "f_high": f_hi,
                   "lat": f"{src[0]:.7f}" if src else "", "lon": f"{src[1]:.7f}" if src else "", "strike": len(rows) + 1, "window": name,
                   "t_strike": iso(t_strike), "gpx_gap_s": f"{gap:.1f}", "aboard": " ".join(aboard)}
            emit = np.mean([on[u] - dist[u] / c for u in aboard]) if aboard else None
            for u in units:
                ok = u in on
                row[f"onset_U{u}"] = iso(on[u]) if ok else ""
                row[f"snr_db_U{u}"] = f"{snr[u]:.0f}" if ok else ""
                row[f"clipped_U{u}"] = int(clip[u]) if ok else ""
                p = pos.get(u)
                row[f"lat_U{u}"] = f"{p[0]:.7f}" if p else ""
                row[f"lon_U{u}"] = f"{p[1]:.7f}" if p else ""
                row[f"dist_U{u}"] = f"{dist[u]:.1f}" if ok and np.isfinite(dist[u]) else ""
                r = ""
                if ok and u != ref and np.isfinite(dist[u]) and np.isfinite(dist[ref]):
                    r = f"{(on[u] - on[ref]) - (dist[u] - dist[ref]) / c:+.6f}"
                row[f"resid_U{u}"] = r
                sp = ""
                if ok and emit is not None and u not in aboard and np.isfinite(dist[u]) and on[u] > emit:
                    sp = f"{dist[u] / (on[u] - emit):.0f}"
                row[f"speed_U{u}"] = sp
            rows.append(row)
        print(f"{name}: {len(groups)} candidate groups, {n_win} strikes", file=sys.stderr)

    if not rows:
        print("no strikes found", file=sys.stderr)
        return 1
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} strikes to {a.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
