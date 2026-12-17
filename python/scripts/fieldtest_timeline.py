"""Timeline of a field test: what each drifter recorded, how each file is timed, and the other logs.

    uv run python scripts/fieldtest_timeline.py ../data/fieldtest-2026-12-17 \
        --gpx ../data/fieldtest-2026-12-17/garmin-gps-backup.gpx --gpx-label "base (Garmin)" \
        --phone ../data/fieldtest-2026-12-17/phone-recordings --out timeline.png

Prints, per unit and deployment folder, each file's GPS-time span, clock method and its stated
uncertainty, the gaps and overlaps between consecutive files, and the GPS fixes. Then the span of
the GPX track(s) and of the phone clips, and when 3+ drifters were recording on a good clock.
With --out it also draws: a bar per file (coloured by clock method) per unit, the GPX and phone
spans, and each drifter's distance from the GPX track over time.

Phone clips (.m4a and the like, read with ffprobe): iOS Voice Memos stamps creation_time at the
END of the recording, so a clip is taken to start at creation_time - duration (--phone-stamp start
if your recorder stamps the start). That is good to about a second.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from tdoa.analysis import io
from tdoa.analysis.gpx import read_gpx
from tdoa.analysis.session import Session, distance_m

GOOD = ("pps-audio", "alsa-ts")  # clocks good enough for TDOA (µs); the rest are 50 ms – 1 s
GAP_S = 0.05


def hms(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M:%S")


def phone_clips(folder: Path, stamp: str) -> list[tuple[str, float, float]]:
    out = []
    for f in sorted(folder.iterdir()):
        if f.suffix.lower() not in (".m4a", ".mp4", ".aac", ".wav", ".mp3", ".caf"):
            continue
        try:
            p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags=creation_time",
                                "-of", "json", str(f)], capture_output=True, text=True, check=True)
            fmt = json.loads(p.stdout)["format"]
            dur = float(fmt["duration"])
            ct = datetime.fromisoformat(fmt["tags"]["creation_time"].replace("Z", "+00:00")).timestamp()
        except (OSError, subprocess.CalledProcessError, KeyError, ValueError) as e:
            print(f"  {f.name}: can't read ({e})", file=sys.stderr)
            continue
        t0 = ct - dur if stamp == "end" else ct
        out.append((f.name, t0, t0 + dur))
    return sorted(out, key=lambda c: c[1])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("root", help="folder holding the drifters' recordings (searched recursively)")
    ap.add_argument("--gpx", action="append", default=[], help="a GPX track to include (repeatable)")
    ap.add_argument("--gpx-label", action="append", default=[], help="label for each --gpx, in order")
    ap.add_argument("--phone", help="folder of phone recordings")
    ap.add_argument("--phone-stamp", choices=("end", "start"), default="end",
                    help="what the clips' creation_time marks (default: end, as iOS Voice Memos)")
    ap.add_argument("--clock", default="best", help="clock method (default best)")
    ap.add_argument("--out", help="write a timeline figure (PNG/PDF/SVG)")
    a = ap.parse_args(argv)

    recs = io.scan(a.root)
    if not recs:
        print(f"no recordings under {a.root}", file=sys.stderr)
        return 1
    s = Session(recs, clock_method=a.clock)
    print(f"{len(recs)} recordings, units {', '.join(s.units)}; timing the files (PPS channels are read once, "
          "then cached)...", file=sys.stderr)

    rows: dict[str, list] = {}   # unit -> [(rec, clock)]
    for u in s.units:
        rows[u] = []
        print(f"\n=== unit {u}")
        prev = None
        for r in s.unit_recordings(u):
            c = s.clock(r)
            g = s.gps(r)
            if r.deployment != (prev[0].deployment if prev else None):
                print(f"  -- {r.deployment}")
            note = ""
            if c is None:
                print(f"  {r.stem:34s}  no clock")
                prev = (r, None)
                continue
            if prev and prev[1] is not None and prev[0].deployment == r.deployment:
                gap = c.t0 - prev[1].t_end
                if abs(gap) > GAP_S:
                    note = f"  {'GAP' if gap > 0 else 'OVERLAP'} {gap:+.2f} s"
            name_err = r.name_time - c.t0
            if abs(name_err) > 60:
                note += f"  name off by {name_err / 3600:+.1f} h"
            print(f"  {r.stem:34s} {hms(c.t0)}–{hms(c.t_end)}  {c.method:16s} ±{c.uncertainty_s * 1e6:8.1f} µs"
                  f"  fixes {g.fix_t.size:4d} pps {g.pps_real.size:4d}{note}")
            rows[u].append((r, c))
            prev = (r, c)
        tr = s.track(u)
        if tr.t.size:
            print(f"  track: {tr.t.size} fixes {hms(tr.t[0])}–{hms(tr.t[-1])}, "
                  f"start {tr.lat[0]:.6f},{tr.lon[0]:.6f}  end {tr.lat[-1]:.6f},{tr.lon[-1]:.6f}")

    gpxs = []
    for i, p in enumerate(a.gpx):
        g = read_gpx(p)
        label = a.gpx_label[i] if i < len(a.gpx_label) else g.name
        tr = g.track()
        dt = np.diff(tr.t)
        print(f"\n=== GPX {label} ({Path(p).name}): {tr.t.size} points {hms(tr.t[0])}–{hms(tr.t[-1])}, "
              f"spacing median {np.median(dt):.0f} s, max {dt.max():.0f} s; {len(g.waypoints)} waypoints")
        for w in g.waypoints:
            print(f"  waypoint {w.name}: {w.lat:.6f},{w.lon:.6f}" + (f" at {hms(w.t)}" if np.isfinite(w.t) else ""))
        gpxs.append((label, g, tr))

    clips = phone_clips(Path(a.phone), a.phone_stamp) if a.phone else []
    if clips:
        print(f"\n=== phone clips (start = creation_time{' - duration' if a.phone_stamp == 'end' else ''})")
        for name, t0, t1 in clips:
            tt = np.arange(t0, t1, 0.25)
            on = [u for u in s.units
                  if all(any(c.t0 <= t <= c.t_end and c.method in GOOD for _, c in rows[u]) for t in tt)]
            print(f"  {name:28s} {hms(t0)}–{hms(t1)} ({t1 - t0:5.1f} s)  good clocks on units {','.join(on) or '-'}")

    # when are 3+ units recording on a good clock?
    t_all = [c.t0 for v in rows.values() for _, c in v] + [c.t_end for v in rows.values() for _, c in v]
    grid = np.arange(min(t_all), max(t_all), 1.0)
    good = {u: np.zeros(grid.size, bool) for u in rows}
    for u, v in rows.items():
        for _, c in v:
            if c.method in GOOD:
                good[u] |= (grid >= c.t0) & (grid <= c.t_end)
    n = sum(good.values())
    print("\n=== units on a good clock (pps-audio / alsa-ts)")
    edges = np.flatnonzero(np.diff(n)) + 1
    for i0, i1 in zip(np.r_[0, edges], np.r_[edges, grid.size]):
        on = [u for u in rows if good[u][i0]]
        print(f"  {hms(grid[i0])}–{hms(grid[i1 - 1])}  {n[i0]}: {','.join(on) or '-'}")

    if a.out:
        draw(a.out, s, rows, gpxs, clips)
        print(f"\nwrote {a.out}", file=sys.stderr)
    return 0


def draw(out, s: Session, rows, gpxs, clips) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    colors = {"pps-audio": "#1b7f3b", "alsa-ts": "#4aa3df"}
    other = "#d08a2e"
    d = lambda t: datetime.fromtimestamp(t, timezone.utc).replace(tzinfo=None)
    units = list(rows)
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(13, 7.5), sharex=True, gridspec_kw={"height_ratios": [1.2, 1]})
    labels = []
    y = 0
    for u in units:
        for r, c in rows[u]:
            col = colors.get(c.method.split("+")[0], other)
            ax.barh(y, (c.t_end - c.t0) / 86400, left=mdates.date2num(d(c.t0)), height=0.6, color=col,
                    edgecolor="white", linewidth=0.6)
        tr = s.track(u)
        if tr.t.size:
            ax.plot([d(tr.t[0]), d(tr.t[-1])], [y + 0.38] * 2, color="#555", lw=1)
        labels.append(f"drifter {u}")
        y += 1
    for label, _, tr in gpxs:
        ax.barh(y, (tr.t[-1] - tr.t[0]) / 86400, left=mdates.date2num(d(tr.t[0])), height=0.3, color="#8a5cc7")
        ax.plot([d(t) for t in tr.t], [y + 0.25] * tr.t.size, "|", color="#8a5cc7", ms=4)
        labels.append(label)
        y += 1
    if clips:
        for name, t0, t1 in clips:
            ax.barh(y, (t1 - t0) / 86400, left=mdates.date2num(d(t0)), height=0.6, color="#c23b5a")
            ax.axvspan(d(t0), d(t1), color="#c23b5a", alpha=0.08, lw=0)
        labels.append("phone clips")
        y += 1
    ax.set_yticks(range(len(labels)), labels)
    ax.invert_yaxis()
    from matplotlib.patches import Patch
    ax.legend(handles=[Patch(color=colors["pps-audio"], label="pps-audio"), Patch(color=colors["alsa-ts"], label="alsa-ts"),
                       Patch(color=other, label="metadata clock (ms–s)")], loc="upper right", fontsize=8, frameon=False)
    ax.set_title("Recordings by clock method (thin grey line: GPS fixes; purple ticks: GPX points)", fontsize=10)

    if gpxs:
        label, g, tr = gpxs[0]
        for i, u in enumerate(units):
            ut = s.track(u)
            if not ut.t.size:
                continue
            tt = ut.t[::5]
            dist = [distance_m((la, lo), p) if (p := g.position(t)) else np.nan
                    for t, la, lo in zip(tt, ut.lat[::5], ut.lon[::5])]
            ax2.plot([d(t) for t in tt], dist, lw=1.2, label=f"drifter {u}")
        ax2.set_ylabel(f"distance from {label} (m)")
        ax2.set_yscale("symlog", linthresh=10)
        ax2.legend(fontsize=8, frameon=False, ncol=len(units))
        ax2.grid(alpha=0.3)
        for name, t0, t1 in clips:
            ax2.axvspan(d(t0), d(t1), color="#c23b5a", alpha=0.08, lw=0)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax2.set_xlabel("UTC")
    fig.tight_layout()
    fig.savefig(out, dpi=130)


if __name__ == "__main__":
    sys.exit(main())
